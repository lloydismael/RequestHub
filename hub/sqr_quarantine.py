"""Test-only SQR workbook intake and explicit, single-use overwrite."""

import hashlib
from uuid import uuid4

from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, connection, transaction
from django.http import HttpResponseNotFound, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from accounts.models import User

from .mixins import user_has_role
from .models import QuarantinedUpload, SqrProjectPerformance, SqrSubmission, SqrSubmissionChange, SqrSubmissionHistory
from .quarantine import Purpose, State, Verdict
from .quarantine_storage import IntakeUnavailable, UploadRejected, accept_upload
from .quarantine_worker import Worker
from .services.sqr_import import SqrWorkbookImport
from .services.sqr_workbook import InvalidWorkbook, parse_workbook
from .views.quarantine import _CHECKING, _Status, _lookup

_TABLES = (SqrSubmission, SqrSubmissionHistory, SqrSubmissionChange, SqrProjectPerformance)
_TARGET = 'sqr:replace'


def _allowed(actor):
    if not user_has_role(actor, {User.Roles.ADMIN}) or not actor.is_active or actor.must_change_password:
        return False
    return actor.is_superuser or not SqrSubmission.objects.filter(SqrSubmission.protected_from_deletion()).exists()


def _revision():
    # QuerySet.update() may not touch updated_at. Include all values, including linked history lost on deletion.
    digest = hashlib.sha256()
    for model in _TABLES:
        digest.update(model._meta.label.encode())
        for values in model.objects.order_by('pk').values_list().iterator(chunk_size=256):
            digest.update(repr(values).encode())
    return digest.hexdigest()


def _can_submit(actor, purpose, target, revision):
    return purpose == Purpose.SQR_IMPORT and target == _TARGET and _allowed(actor)


def _register(receipt):
    actor = User.objects.select_for_update().filter(pk=receipt.owner_id).first()
    if not actor or not _allowed(actor):
        raise PermissionDenied
    if receipt.target_revision.partition(':')[2] != _revision():
        raise IntakeUnavailable


def _error(message, status):
    return JsonResponse({'ok': False, 'errors': [message]}, status=status)


@never_cache
@require_http_methods(['PUT'])
@csrf_protect
def sqr_import_request(request):
    try:
        if not _allowed(request.user):
            raise PermissionDenied
        receipt = accept_upload(
            request, field_name='import_file', purpose=Purpose.SQR_IMPORT, file_only_put=True,
            target_id=_TARGET, target_revision=f'{uuid4().hex}:{_revision()}',
            authorize=_can_submit, on_register=_register,
        )
    except UploadRejected:
        return _error('Submit one .xlsx workbook up to 10 MiB.', 400)
    except (DatabaseError, IntakeUnavailable):
        return _error('Upload unavailable. Refresh and try again.', 503)
    return JsonResponse({'submission_id': receipt.content.submission_id, 'status': State.PENDING}, status=202)


class SqrImportWorker(Worker):
    def __init__(self, *, scanner, clock=timezone.now):
        super().__init__(scanner=scanner, authorize=self._status_authorized, clock=clock)

    @staticmethod
    def _status_authorized(actor, purpose, target, revision):
        if not _can_submit(actor, purpose, target, revision):
            return False
        # A successful import necessarily changed the table. Only its owner can still see completion.
        return revision.partition(':')[2] == _revision() or QuarantinedUpload.objects.filter(
            owner_id=actor.pk, purpose=purpose, target_id=target, target_revision=revision, state=State.CONSUMED,
        ).exists()

    def _lock(self, receipt, *, completion=False):
        if receipt.purpose != Purpose.SQR_IMPORT or receipt.target_id != _TARGET:
            return None
        work = super()._lock(receipt, completion=completion)
        return work if work and not work.output else None

    def _cleared(self, receipt):
        work = self._lock(receipt)
        if (work and work.current.state == State.CLEARED_FOR_VALIDATION
                and work.current.verdict == Verdict.COMPLETE_CLEAN):
            return work
        return None

    def resume(self, receipt):
        with transaction.atomic(durable=True):
            work = self._cleared(receipt)
            if not work or (data := work.read()) is None:
                return None
            actor = User.objects.get(pk=receipt.owner_id)

        # No database locks or progress-cache side effects during workbook parsing.
        try:
            rows = parse_workbook(data, actor)
        except InvalidWorkbook:
            with transaction.atomic(durable=True):
                work = self._cleared(receipt)
                if work and work.read() is not None:
                    self._validated(work.current, False)
            raise

        with transaction.atomic(durable=True):
            work = self._cleared(receipt)
            if not work or work.read() is None:
                return None
            # Row locks alone do not serialize concurrent replacements of an empty table.
            if connection.vendor == 'postgresql':
                tables = ', '.join(connection.ops.quote_name(model._meta.db_table) for model in _TABLES)
                with connection.cursor() as cursor:
                    cursor.execute(f'LOCK TABLE {tables} IN SHARE ROW EXCLUSIVE MODE')
            actor = User.objects.get(pk=receipt.owner_id)
            if not _allowed(actor) or receipt.target_revision.partition(':')[2] != _revision():
                work.finish(State.CANCELLED)
                return None
            self._validated(work.current, True)
            if not self._decision(work.current).consume(receipt, authorized=True):
                work.finish(State.EXPIRED)
                return None
            created = SqrWorkbookImport().replace_rows(actor, rows)
            if self.clock() >= receipt.expires_at:
                transaction.set_rollback(True)
                return None
            work.finish(State.CONSUMED)
            return {'created': created, 'updated': 0}


def sqr_status_view(worker):
    @never_cache
    @require_http_methods(['GET', 'POST'])
    @csrf_protect
    def status_view(request, submission_id):
        try:
            found = _lookup(request.user, submission_id, worker, {})
            if not found:
                return HttpResponseNotFound('Upload not available.')
            receipt, status = found
            ready = status is _CHECKING
            if request.method == 'GET':
                if ready:
                    status = _Status('Ready to import', 'The workbook will be validated before any rows change.',
                                     resume='Replace all SQRs')
                return render(request, 'hub/partials/quarantine_status.html', {
                    'status': status, 'status_url': request.path, 'confirm_overwrite': ready,
                })
            if not ready:
                return _error('This workbook is not ready for import.', 409)
            if request.POST.getlist('action') != ['resume'] or request.POST.getlist('confirm_overwrite') != ['1']:
                return _error('Confirm replacement of the current SQR table.', 400)
            result = worker.resume(receipt)
        except InvalidWorkbook:
            return _error('Workbook rejected. Check the SQR template, data and workbook limits.', 400)
        except (DatabaseError, IntakeUnavailable):
            return _error('Import unavailable. Check the upload status before retrying.', 503)
        if result is None:
            return _error('Upload or SQR data changed. Check the status before continuing.', 409)
        return JsonResponse({'ok': True, 'message': 'Import completed successfully.', 'result': result})

    return status_view

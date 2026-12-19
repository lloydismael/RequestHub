"""Private backup intake and preview only. Mounted by isolated tests, not application URLs."""

from django.core.exceptions import PermissionDenied
from django.core.files.base import ContentFile
from django.db import DatabaseError, transaction
from django.http import HttpResponseNotFound, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from hub.quarantine import Purpose, State, Verdict
from hub.quarantine_storage import IntakeUnavailable, UploadRejected, accept_upload
from hub.quarantine_worker import Worker
from hub.views.quarantine import _CHECKING, _Status, _lookup

from . import recovery
from .models import User
from .recovery_views import render_preview

_TARGET = 'recovery:preview'
# Preview compares against current data under recovery locks, not an upload-time database snapshot.
_REVISION = f'hub-backup-v{recovery.VERSION}'


def _authorized(actor, purpose, target, revision):
    return (purpose == Purpose.BACKUP_UPLOAD and target == _TARGET and revision == _REVISION
            and actor.is_authenticated and actor.is_active and actor.role == User.Roles.ADMIN
            and not actor.must_change_password)


def _register(receipt):
    actor = User.objects.select_for_update().filter(pk=receipt.owner_id).first()
    if not actor or not _authorized(actor, receipt.purpose, receipt.target_id, receipt.target_revision):
        raise PermissionDenied


def _error(message, status):
    return JsonResponse({'ok': False, 'errors': [message]}, status=status)


@transaction.non_atomic_requests
@never_cache
@require_http_methods(['PUT'])
@csrf_protect
def backup_request(request):
    """Both the validation and legacy upload entry points stage the same backup_file field."""
    try:
        receipt = accept_upload(
            request, field_name='backup_file', purpose=Purpose.BACKUP_UPLOAD, file_only_put=True,
            target_id=_TARGET, target_revision=_REVISION, authorize=_authorized, on_register=_register,
        )
    except UploadRejected:
        return _error('Submit one .json backup within the configured size limit.', 400)
    except (DatabaseError, IntakeUnavailable):
        return _error('Upload unavailable. Try again later.', 503)
    return JsonResponse({'submission_id': receipt.content.submission_id, 'status': State.PENDING}, status=202)


class BackupWorker(Worker):
    def __init__(self, *, scanner, clock=timezone.now):
        super().__init__(scanner=scanner, authorize=_authorized, clock=clock)

    def _lock(self, receipt, *, completion=False):
        if receipt.purpose != Purpose.BACKUP_UPLOAD or receipt.target_id != _TARGET:
            return None
        work = super()._lock(receipt, completion=completion)
        return work if work and not work.output else None

    def validate(self, receipt, validator):
        # Backups have no background validation or generic ready-file callback.
        return False

    def consume(self, receipt, apply):
        return False

    def _cleared(self, receipt):
        work = self._lock(receipt)
        if (work and work.current.state == State.CLEARED_FOR_VALIDATION
                and work.current.verdict == Verdict.COMPLETE_CLEAN):
            return work
        return None

    def resume(self, request, receipt):
        if request.user.pk != receipt.owner_id:
            return None
        with transaction.atomic(durable=True):
            work = self._cleared(receipt)
            if not work or (data := work.read()) is None or self.clock() >= receipt.expires_at:
                return None

        # Parse only the immutable snapshot, outside the recovery and account locks.
        try:
            payload = recovery.read_upload(ContentFile(data))
        except recovery.RecoveryError:
            payload = None

        with transaction.atomic(durable=True):
            work = self._cleared(receipt)
            if not work or work.read() is None or self.clock() >= receipt.expires_at:
                return None
            try:
                # Roll back the ordinary validator's detailed failure audit before recording a private error.
                with transaction.atomic():
                    if payload is None:
                        raise recovery.RecoveryError('Invalid backup.')
                    preview, report = recovery.create_preview(request.user, payload)
            except (ValueError, TypeError, OverflowError, RecursionError):
                self._validated(work.current, False)
                recovery.audit(request.user, 'validate', 'failed', error='Uploaded backup rejected.')
                return _error('Backup could not be validated. Submit a different backup.', 400)
            decision = self._decision(work.current)
            decision.validate(receipt, valid=True)
            if not decision.consume(receipt, authorized=True):
                transaction.set_rollback(True)
                return None
            work.finish(State.CONSUMED)
            response = render_preview(request, preview, report)
            if self.clock() >= receipt.expires_at or timezone.now() >= preview.expires_at:
                transaction.set_rollback(True)
                return None
            return response


def backup_status_view(worker):
    @transaction.non_atomic_requests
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
                    status = _Status('Ready to continue', 'Previewing does not restore records.',
                                     resume='Continue to preview')
                return render(request, 'hub/partials/quarantine_status.html', {
                    'status': status, 'status_url': request.path,
                })
            if not ready:
                return _error('This backup is not ready for preview.', 409)
            if (request.POST.getlist('action') != ['resume'] or request.FILES
                    or set(request.POST) - {'action', 'csrfmiddlewaretoken'}):
                return _error('Choose Continue to preview.', 400)
            response = worker.resume(request, receipt)
        except (DatabaseError, IntakeUnavailable):
            return _error('Preview unavailable. Check the upload status before retrying.', 503)
        if response is None:
            return _error('Upload status changed. Check again before continuing.', 409)
        return response

    return status_view

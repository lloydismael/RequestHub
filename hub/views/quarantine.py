"""Private status fragment. Not mounted in the application URL configuration."""

from dataclasses import dataclass, replace
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.http import HttpResponseNotFound
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from hub.models import QuarantinedUpload
from hub.quarantine import Purpose, State, Verdict
from hub.quarantine_storage import IntakeUnavailable


@dataclass(frozen=True)
class _Status:
    title: str
    guidance: str = ''
    refresh: bool = False
    resume: str = ''


_CHECKING = _Status('Checking file', 'Validation is still in progress.', refresh=True)
_EXPIRED = _Status('Expired', 'Submit the file again to start a new check.')
_UNAVAILABLE = _Status('Unavailable', 'Contact support for help.')
_TERMINAL = {
    State.EXPIRED: _EXPIRED,
    State.REJECTED: _Status('Rejected', 'Submit a different file.'),
    State.CANCELLED: _Status('Cancelled', 'Submit the file again if you still need it.'),
    State.REVIEW_REQUIRED: _Status('Under review', 'Contact support for help.'),
    State.CONSUMED: _Status('Completed', 'This upload has already been used.'),
}
_RESUME = {Purpose.SQR_IMPORT: 'Resume import', Purpose.BACKUP_UPLOAD: 'Continue to preview'}


def _status(original, receipt, now, handlers):
    if now >= receipt.expires_at:
        return _EXPIRED
    if original.state in _TERMINAL:
        return _TERMINAL[original.state]

    output = getattr(original, 'derived_output', None)
    if output:
        if (receipt.purpose not in (Purpose.PROFILE_PHOTO, Purpose.CHANGELOG_IMAGE)
                or original.state != State.CLEARED_FOR_VALIDATION or original.verdict != Verdict.COMPLETE_CLEAN
                or output.state == output.RECEIVING or replace(output.receipt(), content=receipt.content) != receipt):
            return _UNAVAILABLE
        if output.state in _TERMINAL:
            return _TERMINAL[output.state]
    row = output or original
    if any(item.cleanup_started_at or item.removed_at or item.cleanup_failed for item in (original, output) if item):
        return _UNAVAILABLE
    if row.state == State.PENDING and not row.verdict:
        if row.attempts >= settings.QUARANTINE_MAX_ATTEMPTS:
            return _Status('Scan paused', 'Contact support or submit a new file after this upload expires.')
        if now - row.created_at >= timedelta(minutes=settings.QUARANTINE_ALERT_MINUTES):
            return _Status('Scan delayed', 'Your file is still private. Check again later.', refresh=True)
        return _Status('Pending scan', 'Your file is not available yet.', refresh=True)
    if row.verdict != Verdict.COMPLETE_CLEAN:
        return _UNAVAILABLE
    if row.state == State.CLEARED_FOR_VALIDATION:
        return _CHECKING
    if row.state != State.READY:
        return _UNAVAILABLE
    if receipt.purpose not in _RESUME:
        return _Status('Image checks complete', 'Check back for the final update.', refresh=True)
    if not callable(handlers.get(receipt.purpose)):
        return _UNAVAILABLE
    return _Status('Ready to continue', resume=_RESUME[receipt.purpose])


@transaction.atomic
def _lookup(user, submission_id, worker, handlers):
    if not user.is_authenticated or not user.is_active:
        return None
    row = (QuarantinedUpload.objects.select_related('derived_output')
           .filter(pk=submission_id, source=None, owner_id=user.pk).exclude(state=QuarantinedUpload.RECEIVING).first())
    if not row:
        return None
    owner = get_user_model().objects.filter(pk=user.pk, is_active=True).first()
    try:
        receipt = row.receipt()
    except ValueError:
        return None
    if not owner or worker.authorize(owner, receipt.purpose, receipt.target_id, receipt.target_revision) is not True:
        return None
    try:
        status = _status(row, receipt, worker.clock(), handlers)
    except ValueError:  # An invalid linked receipt must never make its original usable.
        status = _UNAVAILABLE
    return receipt, status


def upload_status_view(*, worker, handlers):
    """Bind trusted purpose → (receipt, bytes) callbacks. Raise on failure to roll back use."""
    handlers = dict(handlers)

    @never_cache
    @require_http_methods(['GET', 'POST'])
    @csrf_protect
    def status_view(request, submission_id):
        result = _lookup(request.user, submission_id, worker, handlers)
        if result is None:
            return HttpResponseNotFound('Upload not available.')
        receipt, status = result
        url = reverse(request.resolver_match.view_name, args=[submission_id])

        def fragment(message, code=200):
            return render(request, 'hub/partials/quarantine_status.html', {'status': message, 'status_url': url},
                          status=code)

        if request.method == 'GET':
            return fragment(status)
        if request.POST.getlist('action') != ['resume']:
            return fragment(_UNAVAILABLE, 400)
        if not status.resume:
            return fragment(status, 409)
        # The earlier read is advisory. Recheck under the worker's locks, including exact bytes and target.
        handler = handlers[receipt.purpose]
        try:
            used = worker.consume(receipt, lambda data: handler(receipt, data))
        except IntakeUnavailable:
            return fragment(_Status('Temporarily unavailable', 'Check again later.', refresh=True), 503)
        if not used:
            return fragment(_Status('Upload status changed', 'Check again before continuing.', refresh=True), 409)
        return fragment(_TERMINAL[State.CONSUMED])

    return status_view

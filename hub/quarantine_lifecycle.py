"""One bounded scan pass and reconciliation of ledger-owned private files."""

import os
import stat
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Min, Q
from django.utils import timezone

from .models import QuarantinedUpload, QuarantineScanEvent
from .quarantine import Purpose, State
from .quarantine_storage import IntakeUnavailable, _private_root, _storage_id
from .quarantine_worker import _snapshot


_TERMINAL = (State.REJECTED, State.CANCELLED, State.CONSUMED, State.EXPIRED)


def _due(now):
    return QuarantinedUpload.objects.filter(
        Q(next_attempt_at=None) | Q(next_attempt_at__lte=now),
        state=State.PENDING, removed_at=None, expires_at__gt=now,
        attempts__lt=settings.QUARANTINE_MAX_ATTEMPTS,
    )


def _claim(pk, clock):
    # Commit the retry boundary before I/O. A stopped process spends one attempt,
    # but cannot leave a permanent in-progress flag or cause a tight retry loop.
    with transaction.atomic(durable=True):
        row = _due(clock()).select_for_update().filter(pk=pk).first()
        if not row:
            return None
        delays = settings.QUARANTINE_RETRY_MINUTES
        delay = delays[min(row.attempts, len(delays) - 1)]
        row.attempts += 1
        row.next_attempt_at = clock() + timedelta(minutes=delay)
        row.save(update_fields=['attempts', 'next_attempt_at'])
        return row.receipt()


def _owned_path(row, *, resuming):
    root = _private_root(Purpose(row.purpose))
    root_id, _, file_id = row.storage_identity.partition('/')
    if _storage_id(root.stat()) != root_id:
        raise IntakeUnavailable
    path = root / f'{row.pk.hex}-{row.version.hex}'
    try:
        info = path.lstat()
    except FileNotFoundError:
        # Only a never-opened reservation or a committed unlink intent can explain absence.
        if not resuming and (file_id or row.state != row.RECEIVING):
            raise IntakeUnavailable from None
        info = None
    if info is not None and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                             or _storage_id(info) != file_id or info.st_size > row.size_bytes
                             or path.resolve(strict=True) != path):
        raise IntakeUnavailable
    return path, info


def _remove_owned(row):
    path, info = _owned_path(row, resuming=True)
    root = path.parent
    if info is not None:
        if row.state != row.RECEIVING and _snapshot(row) is None:
            raise IntakeUnavailable
        if (_storage_id(root.stat()) != row.storage_identity.partition('/')[0]
                or not os.path.samestat(info, path.lstat())
                or root.resolve(strict=True) != root):
            raise IntakeUnavailable
        path.unlink()
    if os.name == 'posix':
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def _cleanup_due(now):
    return QuarantinedUpload.objects.filter(
        Q(expires_at__lte=now) | Q(state__in=_TERMINAL, removed_at=None), source=None,
    )


def _locked_group(pk, now):
    original = _cleanup_due(now).select_for_update().filter(pk=pk).first()
    if not original:
        return []
    output = QuarantinedUpload.objects.select_for_update().filter(source=original).first()
    return [original, output] if output else [original]


def _reconcile(pk, now):
    # Persist intent for the pair before any unlink. A crash after either unlink
    # can then be distinguished from storage missing before the first pass.
    with transaction.atomic(durable=True):
        rows = _locked_group(pk, now)
        if not rows:
            return 0
        original = rows[0]
        if original.expires_at <= now:
            for row in rows:
                if row.state not in (*_TERMINAL, row.RECEIVING):
                    row.state = State.EXPIRED
                    row.save(update_fields=['state'])
        if original.cleanup_started_at is None:
            try:
                for row in rows:
                    _owned_path(row, resuming=False)
            except (OSError, IntakeUnavailable, ValueError):
                original.cleanup_failed = True
                original.save(update_fields=['cleanup_failed'])
                return 0
            original.cleanup_started_at = now
            original.save(update_fields=['cleanup_started_at'])

    with transaction.atomic(durable=True):
        rows = _locked_group(pk, now)
        if not rows or rows[0].cleanup_started_at is None:
            return 0
        original = rows[0]
        try:
            for row in rows:
                if row.removed_at is None:
                    _remove_owned(row)
        except (OSError, IntakeUnavailable, ValueError):
            # Keep the whole reservation charged. A later pass can retry the pair.
            original.cleanup_failed = True
            original.save(update_fields=['cleanup_failed'])
            return 0
        removed = sum(row.removed_at is None for row in rows)
        if original.expires_at <= now:
            for row in reversed(rows):
                row.delete()
        else:
            QuarantinedUpload.objects.filter(pk__in=[row.pk for row in rows]).update(
                removed_at=now, cleanup_failed=False,
            )
        return removed


def _events_due(now):
    cutoff = now - timedelta(days=settings.QUARANTINE_EVENT_RETENTION_DAYS)
    return QuarantineScanEvent.objects.filter(recorded_at__lte=cutoff)


def _report(now):
    pending = Q(state=State.PENDING, expires_at__gt=now)
    counts = QuarantinedUpload.objects.aggregate(
        pending=Count('pk', filter=pending), oldest=Min('created_at', filter=pending),
        exhausted=Count('pk', filter=pending & Q(attempts__gte=settings.QUARANTINE_MAX_ATTEMPTS)),
        receiving=Count('pk', filter=Q(state=QuarantinedUpload.RECEIVING)),
        review=Count('pk', filter=Q(state=State.REVIEW_REQUIRED)),
        cleanup_failed=Count('pk', filter=Q(cleanup_failed=True)),
    )
    oldest = counts.pop('oldest')
    age = max(0, int((now - oldest).total_seconds())) if oldest else 0
    counts.update(oldest_pending_seconds=age, due=_due(now).count(),
                  cleanup_due=_cleanup_due(now).count(), events_due=_events_due(now).count())
    counts['alert'] = age >= settings.QUARANTINE_ALERT_MINUTES * 60 or bool(
        counts['cleanup_failed'] or counts['exhausted'] or counts['review']
    )
    return counts


def process_quarantine(*, worker=None, apply=False, clock=None):
    """Report by default. Without a configured trusted worker, never submit or infer a scan."""
    clock = clock or timezone.now
    attempted = unavailable = removed = pruned = 0
    if apply:
        if not transaction.get_autocommit():
            raise RuntimeError('Quarantine maintenance requires autocommit.')
        if worker is not None:
            candidates = _due(clock()).order_by('created_at', 'pk').values_list('pk', flat=True)
            for pk in list(candidates[:settings.QUARANTINE_MAX_FILES]):
                receipt = _claim(pk, clock)
                if receipt:
                    attempted += 1
                    try:
                        worker.scan(receipt)
                    except IntakeUnavailable:
                        unavailable += 1
        now = clock()
        for pk in list(_cleanup_due(now).values_list('pk', flat=True)):
            removed += _reconcile(pk, now)
        pruned, _ = _events_due(now).delete()
    report = _report(clock())
    report.update(applied=apply, scanner_configured=worker is not None, attempted=attempted,
                  storage_unavailable=unavailable, removed=removed, events_pruned=pruned)
    report['alert'] = report['alert'] or bool(unavailable)
    return report

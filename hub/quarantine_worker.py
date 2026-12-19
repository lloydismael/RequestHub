"""Internal, opt-in quarantine processing. No provider, scheduler or HTTP result endpoint."""

import hashlib
import os
import re
import stat
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from typing import Protocol
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from .models import QuarantinedUpload, QuarantineScanEvent
from .quarantine import ContentRef, Decision, Purpose, Receipt, ScanResult, State, Verdict
from .quarantine_storage import IntakeUnavailable, UploadRejected, _file_policy, _private_root, _stage_image, _storage_id


class Scanner(Protocol):
    """Trusted configuration only. Authenticate the provider, policy and per-call correlation."""

    provider: str
    policy: str

    def scan(self, content: ContentRef, data: bytes, correlation: UUID) -> object: ...

    def authenticate(self, response: object, correlation: UUID) -> ScanResult | None: ...


def _snapshot(row):
    """Pass bounded immutable bytes, never a path that can be reopened by the recipient."""
    receipt = row.receipt()
    _, limit = _file_policy(receipt.purpose)
    if not 0 < row.size_bytes <= limit:
        return None
    try:
        path = _private_root(receipt.purpose) / f'{row.pk.hex}-{row.version.hex}'
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != row.size_bytes
                or row.storage_identity != _storage_id(path.parent.stat()) + '/' + _storage_id(info)):
            return None
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
        with os.fdopen(os.open(path, flags), 'rb') as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                return None
            data = stream.read(row.size_bytes + 1)
    except OSError:
        raise IntakeUnavailable from None
    if len(data) != row.size_bytes or hashlib.sha256(data).hexdigest() != row.sha256:
        return None
    return data


@dataclass
class _Work:
    original: QuarantinedUpload
    output: QuarantinedUpload | None
    current: QuarantinedUpload

    def finish(self, state):
        for row in (self.original, self.output):
            if row and row.state not in (State.CONSUMED, State.EXPIRED, State.CANCELLED, State.REVIEW_REQUIRED):
                row.state = state
                row.save(update_fields=['state'])

    def read(self):
        data = _snapshot(self.current)
        if data is None:
            self.finish(State.REVIEW_REQUIRED)
        return data


class Worker:
    def __init__(self, *, scanner: Scanner, authorize, clock=timezone.now):
        self.scanner = scanner
        self.authorize = authorize
        self.clock = clock
        self.provider, self.policy = scanner.provider, scanner.policy
        for label in (self.provider, self.policy):
            if not re.fullmatch(r'[A-Za-z0-9._-]{1,48}', label):
                raise ValueError('Expected a configured scanner and policy identifier.')

    def _lock_owner(self, receipt):
        return get_user_model().objects.select_for_update().filter(pk=receipt.owner_id, is_active=True).first()

    def _lock(self, receipt: Receipt, *, completion=False):
        # Always acquire the original before its output. Re-read both after waiting.
        pk = receipt.content.submission_id
        rows = QuarantinedUpload.objects
        source = rows.filter(pk=pk).values_list('source_id', flat=True).first()
        original = rows.select_for_update().filter(pk=source or pk, source=None).first()
        if original is None or original.state == original.RECEIVING or original.cleanup_started_at is not None:
            return None
        output = rows.select_for_update().filter(source=original).first()
        current = output if source else original
        if not current or current.state == current.RECEIVING or current.receipt() != receipt:
            return None
        if original.state in (State.EXPIRED, State.CANCELLED, State.CONSUMED, State.REVIEW_REQUIRED):
            return None
        if original.state == State.REJECTED and not completion:
            return None
        if output and replace(output.receipt(), content=original.receipt().content) != original.receipt():
            return None
        work = _Work(original, output, current)
        owner = self._lock_owner(receipt)
        authorized = owner is not None and self.authorize(
            owner, receipt.purpose, receipt.target_id, receipt.target_revision,
        ) is True
        # Acquiring the owner and target locks may have crossed the deadline.
        expired = self.clock() >= receipt.expires_at
        if expired or not authorized:
            if original.state != State.REJECTED:
                work.finish(State.EXPIRED if expired else State.CANCELLED)
            return None
        return work

    @contextmanager
    def _locked(self, receipt, *, completion=False):
        with transaction.atomic(durable=True):
            yield self._lock(receipt, completion=completion)

    def _decision(self, row):
        verdict = Verdict(row.verdict) if row.verdict else None
        return Decision.restore(row.receipt(), State(row.state), verdict, clock=self.clock)

    def scan(self, receipt: Receipt) -> bool:
        """Return whether this attempt changed the decision, not whether a file is safe."""
        with self._locked(receipt) as work:
            if not work or work.current.state != State.PENDING:
                return False
            data = work.read()
            if data is None:
                return False

        # Never hold transaction locks while waiting for the scanner.
        correlation = uuid4()
        try:
            response = self.scanner.scan(receipt.content, data, correlation)
            result = self.scanner.authenticate(response, correlation)
        except TimeoutError:
            result = ScanResult(receipt.content, Verdict.TIMEOUT)
        except OSError:
            result = ScanResult(receipt.content, Verdict.UNAVAILABLE)
        if (not isinstance(result, ScanResult) or result.content != receipt.content
                or not isinstance(result.verdict, Verdict)):
            return False

        with self._locked(receipt, completion=True) as work:
            if not work or work.read() is None:
                return False
            row = work.current
            decision = self._decision(row)
            decision.record(result)
            state = decision.state
            if row.state == state and state != State.PENDING:
                return False
            QuarantineScanEvent.objects.create(
                correlation_id=correlation, submission_id=row.pk, version=row.version, provider=self.provider,
                policy=self.policy, outcome=result.verdict, recorded_at=self.clock(),
            )
            if state == State.PENDING:
                return False
            if state == State.REVIEW_REQUIRED or state == State.EXPIRED:
                work.finish(state)
                return True
            if row.source_id and state == State.CLEARED_FOR_VALIDATION:
                # The original validator produced this exact output. Never transform it again.
                decision.validate(receipt, valid=True)
                state = decision.state
            row.state, row.verdict = state, result.verdict
            row.save(update_fields=['state', 'verdict'])
            # Only the output is ready. The original must never be independently usable.
            if row.source_id and state != State.READY:
                work.original.state = state
                work.original.save(update_fields=['state'])
            return True

    def validate(self, receipt: Receipt, validator) -> bool:
        """A trusted, side-effect-free validator returns True, False or validated image bytes."""
        with self._locked(receipt) as work:
            if not work or work.output or work.original.state != State.CLEARED_FOR_VALIDATION:
                return False
            data = work.read()
            if data is None or self._decision(work.original).state != State.CLEARED_FOR_VALIDATION:
                return False

        outcome = validator(data)
        changed = isinstance(outcome, bytes) and outcome != data
        stage = _stage_image(receipt, outcome) if changed else nullcontext()
        try:
            with stage as writer, self._locked(receipt) as work:
                if not work or work.output or work.original.state != State.CLEARED_FOR_VALIDATION:
                    return False
                if work.read() is None:
                    return False
                if writer:
                    writer.register_locked(source=work.original)
                    return True
                return self._validated(work.original, outcome is True or isinstance(outcome, bytes))
        except UploadRejected:
            with self._locked(receipt) as work:
                if not work or work.output or work.original.state != State.CLEARED_FOR_VALIDATION:
                    return False
                return self._validated(work.original, False)

    def _validated(self, row, valid):
        decision = self._decision(row)
        decision.validate(row.receipt(), valid=valid)
        row.state = decision.state
        row.save(update_fields=['state'])
        return True

    def consume(self, receipt: Receipt, apply) -> bool:
        """Apply a same-database change once. No external effects inside the callback."""
        if receipt.purpose == Purpose.CHANGELOG_IMAGE:
            return False  # A comparison must consume both originals in the same transaction.
        with self._locked(receipt) as work:
            if not work or work.current.source_id:
                return False
            destination = work.output or work.original
            if destination.state != State.READY:
                return False
            if work.output and (work.original.state != State.CLEARED_FOR_VALIDATION
                                or work.original.verdict != Verdict.COMPLETE_CLEAN or work.read() is None):
                return False
            data = _snapshot(destination)
            if data is None:
                work.finish(State.REVIEW_REQUIRED)
                return False
            if not self._decision(destination).consume(destination.receipt(), authorized=True):
                work.finish(State.EXPIRED)
                return False
            work.finish(State.CONSUMED)
            apply(data)
            return True

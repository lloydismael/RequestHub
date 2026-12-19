"""Scanner-neutral rules for one upload. No file access or business operations.

These transitions operate on one in-memory decision. A worker must authenticate
and normalize results, serialize updates against durable state, and couple
consumption to the destination transaction. A receipt is not authorization.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID


class Purpose(StrEnum):
    PROFILE_PHOTO = "profile_photo"
    CHANGELOG_IMAGE = "changelog_image"
    SQR_IMPORT = "sqr_import"
    BACKUP_UPLOAD = "backup_upload"


class State(StrEnum):
    PENDING = "pending"
    CLEARED_FOR_VALIDATION = "cleared_for_validation"
    READY = "ready"
    REJECTED = "rejected"
    REVIEW_REQUIRED = "review_required"
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    CONSUMED = "consumed"


class Verdict(StrEnum):
    COMPLETE_CLEAN = "complete_clean"
    DETECTED = "detected"
    INCOMPLETE = "incomplete"
    UNAVAILABLE = "unavailable"
    TIMEOUT = "timeout"
    STALE = "stale"
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class ContentRef:
    submission_id: UUID
    version: str
    sha256: str

    def __post_init__(self):
        if not isinstance(self.submission_id, UUID) or not isinstance(self.version, str) or not self.version.strip():
            raise ValueError("A submission ID and immutable version are required.")
        if not isinstance(self.sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", self.sha256):
            raise ValueError("Expected a lowercase SHA-256 digest.")


@dataclass(frozen=True, slots=True)
class Receipt:
    content: ContentRef
    owner_id: int
    purpose: Purpose
    target_id: str
    target_revision: str
    expires_at: datetime

    def __post_init__(self):
        if not isinstance(self.content, ContentRef) or not isinstance(self.purpose, Purpose):
            raise ValueError("A versioned upload and known purpose are required.")
        if type(self.owner_id) is not int or self.owner_id <= 0:
            raise ValueError("A persisted owner ID is required.")
        if not all(isinstance(s, str) and s.strip() for s in (self.target_id, self.target_revision)):
            raise ValueError("A target and revision are required.")
        if not isinstance(self.expires_at, datetime) or self.expires_at.utcoffset() is None:
            raise ValueError("Expiry must be timezone-aware.")


@dataclass(frozen=True, slots=True)
class ScanResult:
    content: ContentRef
    verdict: Verdict


_ACTIVE = (State.PENDING, State.CLEARED_FOR_VALIDATION, State.READY)


class Decision:
    def __init__(self, receipt: Receipt, *, clock: Callable[[], datetime]):
        self._receipt = receipt
        self._clock = clock
        self._state = State.PENDING
        self._verdict: Verdict | None = None

    @classmethod
    def restore(cls, receipt: Receipt, state: State, verdict: Verdict | None, *, clock: Callable[[], datetime]):
        """Resume a locked ledger record without replaying a scan or resetting terminal states."""
        decision = cls(receipt, clock=clock)
        if state is State.PENDING and verdict is not None:
            raise ValueError('Pending work cannot have a definitive verdict.')
        if state in (State.CLEARED_FOR_VALIDATION, State.READY) and verdict is not Verdict.COMPLETE_CLEAN:
            raise ValueError('Validation and use require a clean verdict.')
        decision._state = state
        decision._verdict = verdict
        return decision

    @property
    def state(self) -> State:
        if self._state in _ACTIVE and self._clock() >= self._receipt.expires_at:
            self._state = State.EXPIRED
        return self._state

    def record(self, result: ScanResult) -> None:
        """Only definitive, matching decisions count. Conflicts never reopen use."""
        state = self.state
        if state not in _ACTIVE and state is not State.REJECTED:
            return
        if result.content != self._receipt.content:
            return
        verdict = result.verdict
        if verdict is not Verdict.COMPLETE_CLEAN and verdict is not Verdict.DETECTED:
            return
        if self._verdict is not None:
            if verdict is not self._verdict:
                self._state = State.REVIEW_REQUIRED
            return
        self._verdict = verdict
        self._state = State.REJECTED if verdict is Verdict.DETECTED else State.CLEARED_FOR_VALIDATION

    def validate(self, current: Receipt, *, valid: bool) -> None:
        """Record the outcome of separate format checks on the exact scanned input."""
        if self.state is State.CLEARED_FOR_VALIDATION and current == self._receipt:
            self._state = State.READY if valid is True else State.REJECTED

    def cancel(self) -> None:
        if self.state in _ACTIVE:
            self._state = State.CANCELLED

    def consume(self, current: Receipt, *, authorized: bool) -> bool:
        """Require a fresh binding and permission check, not a client-supplied receipt."""
        if self.state is not State.READY or current != self._receipt:
            return False
        if authorized is not True:
            self._state = State.CANCELLED
            return False
        self._state = State.CONSUMED
        return True

from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

from django.test import SimpleTestCase

from hub.quarantine import ContentRef, Decision, Purpose, Receipt, ScanResult, State, Verdict


class FakeScanner:
    def scan(self, content, verdict, data=b"synthetic upload"):
        return ScanResult(replace(content, sha256=sha256(data).hexdigest()), verdict)


class QuarantineTests(SimpleTestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 19, tzinfo=UTC)
        self.content = ContentRef(uuid4(), "v1", sha256(b"synthetic upload").hexdigest())
        self.receipt = Receipt(
            content=self.content, owner_id=7, purpose=Purpose.SQR_IMPORT,
            target_id="batch-1", target_revision="r2", expires_at=self.now + timedelta(minutes=5),
        )
        self.scanner = FakeScanner()
        self.clean = self.scanner.scan(self.content, Verdict.COMPLETE_CLEAN)
        self.detected = self.scanner.scan(self.content, Verdict.DETECTED)
        self.decision = Decision(self.receipt, clock=lambda: self.now)

    def test_scan_and_validation_cannot_consume_a_receipt(self):
        for purpose in Purpose:
            with self.subTest(purpose=purpose):
                receipt = replace(self.receipt, purpose=purpose)
                decision = Decision(receipt, clock=lambda: self.now)
                decision.validate(receipt, valid=True)
                self.assertEqual(decision.state, State.PENDING)
                self.assertFalse(decision.consume(receipt, authorized=True))
                decision.record(self.clean)
                decision.record(self.clean)
                self.assertEqual(decision.state, State.CLEARED_FOR_VALIDATION)
                self.assertFalse(decision.consume(receipt, authorized=True))
                decision.validate(receipt, valid=True)
                decision.record(self.clean)
                self.assertEqual(decision.state, State.READY)
                self.assertTrue(decision.consume(receipt, authorized=True))
                decision.record(self.detected)
                decision.record(self.clean)
                decision.validate(receipt, valid=True)
                self.assertFalse(decision.consume(receipt, authorized=True))
                self.assertEqual(decision.state, State.CONSUMED)

    def test_only_a_definitive_clean_verdict_can_clear_pending_content(self):
        for verdict in (Verdict.INCOMPLETE, Verdict.UNAVAILABLE, Verdict.TIMEOUT,
                        Verdict.STALE, Verdict.SKIPPED, "complete_clean", None):
            with self.subTest(verdict=verdict):
                self.decision.record(self.scanner.scan(self.content, verdict))
                self.assertEqual(self.decision.state, State.PENDING)
        self.decision.record(self.clean)
        self.assertEqual(self.decision.state, State.CLEARED_FOR_VALIDATION)

    def test_result_must_match_submission_version_and_actual_digest(self):
        for result in (
            self.scanner.scan(replace(self.content, submission_id=uuid4()), Verdict.COMPLETE_CLEAN),
            self.scanner.scan(replace(self.content, version="v2"), Verdict.COMPLETE_CLEAN),
            self.scanner.scan(self.content, Verdict.COMPLETE_CLEAN, b"other bytes"),
        ):
            self.decision.record(result)
            self.assertEqual(self.decision.state, State.PENDING)

    def test_detection_and_invalid_format_cannot_be_released(self):
        for detection in (True, False):
            with self.subTest(detection=detection):
                decision = Decision(self.receipt, clock=lambda: self.now)
                if detection:
                    decision.record(self.detected)
                    decision.record(self.detected)
                else:
                    decision.record(self.clean)
                    decision.validate(self.receipt, valid=False)
                decision.validate(self.receipt, valid=True)
                self.assertEqual(decision.state, State.REJECTED)
                self.assertFalse(decision.consume(self.receipt, authorized=True))

    def test_conflicting_verdicts_block_even_ready_content_in_either_order(self):
        for first, second in ((self.clean, self.detected), (self.detected, self.clean)):
            decision = Decision(self.receipt, clock=lambda: self.now)
            decision.record(first)
            decision.validate(self.receipt, valid=True)
            decision.record(second)
            decision.record(self.clean)
            decision.validate(self.receipt, valid=True)
            self.assertEqual(decision.state, State.REVIEW_REQUIRED)
            self.assertFalse(decision.consume(self.receipt, authorized=True))

    def test_expiry_is_inclusive_and_late_results_cannot_revive_work(self):
        cleared = Decision(self.receipt, clock=lambda: self.now)
        cleared.record(self.clean)
        ready = Decision(self.receipt, clock=lambda: self.now)
        ready.record(self.clean)
        ready.validate(self.receipt, valid=True)
        self.now = self.receipt.expires_at
        self.decision.record(self.clean)
        cleared.validate(self.receipt, valid=True)
        self.assertFalse(ready.consume(self.receipt, authorized=True))
        self.now -= timedelta(seconds=1)
        for decision in (self.decision, cleared, ready):
            decision.record(self.clean)
            self.assertEqual(decision.state, State.EXPIRED)

    def test_validation_and_use_require_the_exact_current_binding(self):
        self.decision.record(self.clean)
        others = [replace(self.receipt, **fields) for fields in (
            {"owner_id": 8}, {"purpose": Purpose.BACKUP_UPLOAD}, {"target_id": "batch-2"},
            {"target_revision": "r3"}, {"content": replace(self.content, version="v2")},
            {"expires_at": self.now + timedelta(days=1)},
        )]
        for other in others:
            self.decision.validate(other, valid=True)
            self.assertEqual(self.decision.state, State.CLEARED_FOR_VALIDATION)
        self.decision.validate(self.receipt, valid=True)
        for other in others:
            self.assertFalse(self.decision.consume(other, authorized=True))
        self.assertTrue(self.decision.consume(self.receipt, authorized=True))

    def test_lost_permission_and_cancellation_prevent_later_use(self):
        self.decision.record(self.clean)
        self.decision.validate(self.receipt, valid=True)
        self.assertFalse(self.decision.consume(self.receipt, authorized=False))
        pending = Decision(self.receipt, clock=lambda: self.now)
        pending.cancel()
        for decision in (pending, self.decision):
            decision.record(self.clean)
            decision.validate(self.receipt, valid=True)
            self.assertFalse(decision.consume(self.receipt, authorized=True))
            self.assertEqual(decision.state, State.CANCELLED)

    def test_receipt_is_immutable_and_requires_an_unambiguous_identity_and_expiry(self):
        with self.assertRaises(FrozenInstanceError):
            self.receipt.owner_id = 8
        with self.assertRaises(FrozenInstanceError):
            self.receipt.content.version = "v2"
        for fields in ({"sha256": "not a digest"}, {"version": ""}, {"submission_id": None}):
            with self.assertRaises(ValueError):
                replace(self.content, **fields)
        for fields in ({"target_revision": ""}, {"target_id": ""}, {"purpose": "unknown"},
                       {"owner_id": None}, {"expires_at": self.now.replace(tzinfo=None)}):
            with self.assertRaises(ValueError):
                replace(self.receipt, **fields)

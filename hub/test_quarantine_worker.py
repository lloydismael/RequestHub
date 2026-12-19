from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest.mock import Mock
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections
from django.test import RequestFactory, TransactionTestCase, override_settings
from django.utils import timezone

from accounts import recovery
from accounts.models import StoredFile, User
from hub.models import QuarantinedUpload, QuarantineScanEvent
from hub.quarantine import Purpose, ScanResult, State, Verdict
from hub.quarantine_storage import IntakeUnavailable, accept_upload
from hub.quarantine_worker import Worker


class SyntheticScanner:
    provider = 'synthetic'
    policy = 'test-v1'

    def __init__(self, verdict=Verdict.COMPLETE_CLEAN, during_scan=None):
        self.verdict = verdict
        self.during_scan = during_scan
        self.scanned = []

    def scan(self, content, data, correlation):
        self.scanned.append(data)
        if self.during_scan:
            self.during_scan()
        return correlation, ScanResult(content, self.verdict)

    def authenticate(self, response, correlation):
        return response[1] if response[0] == correlation else None


class WorkerFixture(TransactionTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name).resolve()
        self.root, private, self.media = base / 'regular', base / 'recovery', base / 'media'
        for root in (self.root, private, self.media):
            root.mkdir(mode=0o700)
        self.enterContext(override_settings(
            QUARANTINE_ROOT=self.root, QUARANTINE_RECOVERY_ROOT=private, MEDIA_ROOT=self.media,
        ))
        self.owner = User.objects.create_user(username='worker-test', role=User.Roles.ADMIN)
        self.now = timezone.now()
        self.revision = '1'
        self.scanner = SyntheticScanner()
        self.worker = self.make_worker(self.scanner)
        self.data = b'\xff\xd8\xffsynthetic'
        self.output = b'\xff\xd8\xffnormalized'
        self.receipt = self.upload()
        self.path, = self.root.iterdir()

    def authorize(self, owner, purpose, target, revision):
        return owner.pk == self.owner.pk and target == 'current' and revision == self.revision

    def make_worker(self, scanner):
        return Worker(scanner=scanner, authorize=self.authorize, clock=lambda: self.now)

    def upload(self, name='input.jpg', data=None, purpose=Purpose.PROFILE_PHOTO):
        request = RequestFactory().post('/synthetic/', {'file': SimpleUploadedFile(name, data or self.data)})
        request.user = self.owner
        receipt = accept_upload(request, field_name='file', purpose=purpose, target_id='current',
                                target_revision='1', authorize=self.authorize)
        self.assertFalse(request.FILES)
        return receipt

    def row(self, receipt=None):
        return QuarantinedUpload.objects.get(pk=(receipt or self.receipt).content.submission_id)


class WorkerTests(WorkerFixture):
    def test_only_registered_matching_work_enters_scanner(self):
        row = self.row()
        for receipt in (replace(self.receipt, owner_id=self.owner.pk + 1),
                        replace(self.receipt, content=replace(self.receipt.content, version=uuid4().hex))):
            self.assertFalse(self.worker.scan(receipt))
        row.state, row.sha256 = row.RECEIVING, ''
        row.save()
        self.assertFalse(self.worker.scan(self.receipt))
        self.assertEqual(self.scanner.scanned, [])
        self.assertFalse(QuarantineScanEvent.objects.exists())

    def test_unverified_wrong_identity_and_inconclusive_results_never_release_bytes(self):
        validator, apply = Mock(), Mock()
        for field, value in [('version', 'other'), ('sha256', 'a' * 64), ('submission_id', uuid4())]:
            result = ScanResult(replace(self.receipt.content, **{field: value}), Verdict.COMPLETE_CLEAN)
            self.scanner.authenticate = lambda *args: result
            self.assertFalse(self.worker.scan(self.receipt))
        self.scanner.authenticate = lambda *args: None
        self.assertFalse(self.worker.scan(self.receipt))
        self.assertFalse(QuarantineScanEvent.objects.exists())
        del self.scanner.authenticate
        for verdict in (Verdict.INCOMPLETE, Verdict.UNAVAILABLE, Verdict.TIMEOUT, Verdict.STALE, Verdict.SKIPPED):
            self.scanner.verdict = verdict
            self.assertFalse(self.worker.scan(self.receipt))
        self.scanner.scan = Mock(side_effect=TimeoutError)
        self.assertFalse(self.worker.scan(self.receipt))
        self.assertEqual(self.row().state, State.PENDING)
        self.assertFalse(self.worker.validate(self.receipt, validator))
        self.assertFalse(self.worker.consume(self.receipt, apply))
        validator.assert_not_called()
        apply.assert_not_called()
        self.assertFalse(StoredFile.objects.exists())
        self.assertFalse(list(self.media.iterdir()))

    def test_restarted_worker_retries_all_purposes_after_outage(self):
        receipts = [
            self.receipt,
            self.upload('change.jpg', self.data, Purpose.CHANGELOG_IMAGE),
            self.upload('book.xlsx', b'PK\x03\x04x', Purpose.SQR_IMPORT),
            self.upload('private.json', b'{synthetic', Purpose.BACKUP_UPLOAD),
        ]
        self.scanner.verdict = Verdict.UNAVAILABLE
        for receipt in receipts:
            self.assertFalse(self.worker.scan(receipt))
            self.assertFalse(self.worker.validate(receipt, self.fail))
            self.assertFalse(self.worker.consume(receipt, self.fail))
        restarted = self.make_worker(SyntheticScanner())
        for receipt in receipts:
            row = self.row(receipt)
            self.assertEqual(row.state, State.PENDING)
            self.assertTrue(restarted.scan(row.receipt()))
            self.assertEqual(self.row(receipt).state, State.CLEARED_FOR_VALIDATION)
        self.assertFalse(StoredFile.objects.exists())
        self.assertFalse(list(self.media.iterdir()))

    def test_scan_only_allows_validation_and_records_minimal_private_evidence(self):
        self.assertTrue(self.worker.scan(self.receipt))
        self.assertEqual(self.row().state, State.CLEARED_FOR_VALIDATION)
        self.assertFalse(self.worker.consume(self.receipt, self.fail))
        self.assertFalse(self.worker.scan(self.receipt))
        event = QuarantineScanEvent.objects.get()
        self.assertEqual((event.submission_id, event.version), (self.row().pk, self.row().version))
        self.assertEqual((event.provider, event.policy, event.outcome, event.recorded_at),
                         ('synthetic', 'test-v1', Verdict.COMPLETE_CLEAN, self.now))
        self.assertNotIn(str(event.correlation_id), str(recovery.build_payload()))
        self.assertFalse(StoredFile.objects.exists())
        self.assertEqual(self.scanner.scanned, [self.data])
        restarted = self.make_worker(SyntheticScanner())
        self.assertTrue(restarted.validate(self.receipt, lambda data: data == self.data))
        self.assertEqual(self.row().state, State.READY)
        self.assertFalse(restarted.validate(self.receipt, self.fail))

    def test_detection_and_invalid_format_stay_rejected_across_restarts(self):
        self.scanner.verdict = Verdict.DETECTED
        self.assertTrue(self.worker.scan(self.receipt))
        self.assertFalse(self.worker.validate(self.receipt, self.fail))
        book = self.upload('book.xlsx', b'PK\x03\x04x', Purpose.SQR_IMPORT)
        restarted = self.make_worker(SyntheticScanner())
        restarted.scan(book)
        restarted.validate(book, lambda data: False)
        self.assertEqual(self.row(book).verdict, Verdict.COMPLETE_CLEAN)
        self.assertEqual(self.row().verdict, Verdict.DETECTED)
        for receipt in (book, self.receipt):
            self.assertFalse(restarted.scan(receipt))
            self.assertFalse(restarted.consume(receipt, self.fail))
            self.assertEqual(self.row(receipt).state, State.REJECTED)

    def test_target_replaced_or_permission_lost_during_scan(self):
        self.scanner.during_scan = lambda: setattr(self, 'revision', '2')
        self.worker.scan(self.receipt)
        self.assertEqual(self.row().state, State.CANCELLED)
        self.revision = '1'
        new = self.upload()
        self.scanner.during_scan = lambda: User.objects.filter(pk=self.owner.pk).update(is_active=False)
        self.worker.scan(new)
        self.assertEqual(self.row(new).state, State.CANCELLED)
        self.assertFalse(self.worker.scan(self.receipt))

    def test_expiry_during_scan_and_revocation_at_use_cannot_revive(self):
        self.scanner.during_scan = lambda: setattr(self, 'now', self.receipt.expires_at)
        self.worker.scan(self.receipt)
        self.assertEqual(self.row().state, State.EXPIRED)
        self.now = timezone.now()
        new = self.upload()
        self.scanner.during_scan = None
        self.worker.scan(new)
        self.worker.validate(new, lambda data: True)
        self.revision = '2'
        self.assertFalse(self.worker.consume(new, self.fail))
        self.assertEqual(self.row(new).state, State.CANCELLED)

    def test_same_length_replacement_is_blocked_before_scan_after_scan_and_at_use(self):
        self.path.write_bytes(b'x' * len(self.data))
        self.worker.scan(self.receipt)
        self.assertFalse(self.scanner.scanned)
        self.assertEqual(self.row().state, State.REVIEW_REQUIRED)
        for stage in ('scan', 'consume'):
            receipt = self.upload()
            path = self.root / f'{receipt.content.submission_id.hex}-{receipt.content.version}'
            def change():
                path.write_bytes(b'x' * len(self.data))
            self.scanner.during_scan = change if stage == 'scan' else None
            self.worker.scan(receipt)
            if stage == 'consume':
                self.worker.validate(receipt, lambda data: True)
                change()
                self.assertFalse(self.worker.consume(receipt, self.fail))
            self.assertEqual(self.row(receipt).state, State.REVIEW_REQUIRED)

    def overlap(self, delayed_verdict):
        started, release = Event(), Event()
        def pause():
            started.set()
            self.assertTrue(release.wait(10))
        def delayed():
            try:
                return self.make_worker(SyntheticScanner(delayed_verdict, pause)).scan(self.receipt)
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(delayed)
            try:
                self.assertTrue(started.wait(10))
                self.assertTrue(self.worker.scan(self.receipt))
            finally:
                release.set()
            return future.result(timeout=10)

    def test_overlapping_clean_results_transition_once(self):
        self.assertFalse(self.overlap(Verdict.COMPLETE_CLEAN))
        self.assertEqual(self.row().state, State.CLEARED_FOR_VALIDATION)
        self.assertEqual(QuarantineScanEvent.objects.count(), 1)

    def test_conflicting_inflight_result_blocks_release(self):
        self.assertTrue(self.overlap(Verdict.DETECTED))
        self.assertEqual(self.row().state, State.REVIEW_REQUIRED)
        self.assertEqual(QuarantineScanEvent.objects.count(), 2)
        self.assertFalse(self.worker.validate(self.receipt, self.fail))

    def test_changed_output_requires_separate_clearance_and_is_never_transformed_again(self):
        self.worker.scan(self.receipt)
        self.assertTrue(self.worker.validate(self.receipt, lambda data: self.output))
        child = QuarantinedUpload.objects.get(source=self.row()).receipt()
        self.assertEqual(child.expires_at, self.receipt.expires_at)
        self.assertFalse(self.worker.validate(self.receipt, self.fail))
        self.assertFalse(self.worker.consume(self.receipt, self.fail))
        self.assertTrue(self.worker.scan(child))
        self.assertEqual(self.scanner.scanned, [self.data, self.output])
        self.assertFalse(self.worker.validate(child, self.fail))
        self.assertFalse(self.worker.consume(child, self.fail))
        applied = []
        self.assertTrue(self.worker.consume(self.receipt, applied.append))
        self.assertFalse(self.worker.consume(self.receipt, applied.append))
        self.assertEqual(applied, [self.output])
        self.assertEqual(self.row(child).state, State.CONSUMED)

    def test_replacement_during_validation_discards_only_unregistered_output(self):
        def transform(data):
            self.revision = '2'
            return self.output

        self.worker.scan(self.receipt)
        self.assertFalse(self.worker.validate(self.receipt, transform))
        self.assertEqual(self.row().state, State.CANCELLED)
        self.assertEqual(QuarantinedUpload.objects.count(), 1)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_output_capacity_refusal_cannot_release_original_or_create_orphans(self):
        self.worker.scan(self.receipt)
        with self.settings(QUARANTINE_MAX_FILES=1), self.assertRaises(IntakeUnavailable):
            self.worker.validate(self.receipt, lambda data: self.output)
        self.assertEqual(list(self.root.iterdir()), [self.path])
        self.assertFalse(self.worker.consume(self.receipt, self.fail))

    def test_output_detection_blocks_original(self):
        self.worker.scan(self.receipt)
        self.worker.validate(self.receipt, lambda data: self.output)
        child = QuarantinedUpload.objects.get(source=self.row()).receipt()
        self.scanner.verdict = Verdict.DETECTED
        self.worker.scan(child)
        self.assertEqual(self.row().state, State.REJECTED)
        self.assertFalse(self.worker.consume(self.receipt, self.fail))

    def test_missing_output_never_falls_back_to_original_bytes(self):
        self.worker.scan(self.receipt)
        self.worker.validate(self.receipt, lambda data: self.output)
        child = QuarantinedUpload.objects.get(source=self.row())
        self.worker.scan(child.receipt())
        child.delete()
        self.assertFalse(self.worker.consume(self.receipt, self.fail))

    def test_expiry_while_waiting_for_authorization_prevents_scanning(self):
        def slow_check(*args):
            self.now = self.receipt.expires_at
            return True

        self.worker.authorize = slow_check
        self.assertFalse(self.worker.scan(self.receipt))
        self.assertEqual(self.row().state, State.EXPIRED)
        self.assertFalse(self.scanner.scanned)

    def test_invalid_image_output_cannot_be_applied_or_registered(self):
        self.worker.scan(self.receipt)
        self.worker.validate(self.receipt, lambda data: b'not an image')
        self.assertEqual(self.row().state, State.REJECTED)
        self.assertFalse(self.worker.consume(self.receipt, self.fail))
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_distinct_consumers_commit_one_change(self):
        self.worker.scan(self.receipt)
        self.worker.validate(self.receipt, lambda data: True)
        gate = Barrier(2) if connection.features.has_select_for_update else None
        applied = []

        def consume():
            try:
                if gate:
                    gate.wait(timeout=10)
                return self.make_worker(SyntheticScanner()).consume(self.receipt, applied.append)
            finally:
                connections.close_all()

        # SQLite has no SELECT FOR UPDATE. Exercise separate connections sequentially there.
        with ThreadPoolExecutor(max_workers=2 if gate else 1) as pool:
            jobs = [pool.submit(consume) for _ in range(2)]
            self.assertCountEqual([job.result(timeout=15) for job in jobs], [True, False])
        self.assertEqual(applied, [self.data])
        self.assertEqual(self.row().state, State.CONSUMED)

    def test_destination_and_consumption_commit_or_roll_back_together(self):
        receipt = self.upload('private.json', b'{synthetic', Purpose.BACKUP_UPLOAD)
        self.worker.scan(receipt)
        self.worker.validate(receipt, lambda data: True)
        def apply(data):
            self.assertEqual(data, b'{synthetic')
            User.objects.filter(pk=self.owner.pk).update(first_name='applied')
            raise RuntimeError('rollback')
        with self.assertRaises(RuntimeError):
            self.worker.consume(receipt, apply)
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.first_name, '')
        self.assertEqual(self.row(receipt).state, State.READY)
        self.assertTrue(self.worker.consume(receipt, lambda data: None))
        self.assertFalse(self.worker.consume(receipt, self.fail))

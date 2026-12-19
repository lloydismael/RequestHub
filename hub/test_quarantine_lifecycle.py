import json
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.core.management import call_command
from django.test import override_settings

from hub.models import QuarantinedUpload, QuarantineScanEvent
from hub.quarantine import Purpose, State, Verdict
from hub.quarantine_lifecycle import process_quarantine
from hub.quarantine_storage import IntakeUnavailable, _PrivateHandler, _reserve
from hub.test_quarantine_worker import SyntheticScanner, WorkerFixture


class LifecycleTests(WorkerFixture):
    def setUp(self):
        super().setUp()
        self.now = self.row().created_at

    def process(self, *, scan=True):
        return process_quarantine(worker=self.worker if scan else None, clock=lambda: self.now, apply=True)

    def test_restart_honors_backoff_and_recovers_before_expiry(self):
        self.scanner.verdict = Verdict.UNAVAILABLE
        self.process()
        self.now += timedelta(seconds=59)
        self.worker = self.make_worker(SyntheticScanner())
        self.assertEqual(self.process()['attempted'], 0)
        self.now += timedelta(seconds=1)
        self.assertEqual(self.process()['attempted'], 1)
        self.assertEqual(self.row().state, State.CLEARED_FOR_VALIDATION)
        self.assertEqual(self.process()['attempted'], 0)
        self.assertEqual(QuarantineScanEvent.objects.count(), 2)

    def test_outage_alert_and_exhaustion_remain_private_until_expiry(self):
        self.scanner.verdict = Verdict.TIMEOUT
        for index in range(28):
            report = self.process()
            self.assertEqual(report['attempted'], 1)
            if index == 0:
                self.assertFalse(report['alert'])
            if index == 4:
                self.assertEqual(report['oldest_pending_seconds'], 900)
                self.assertTrue(report['alert'])
            self.now += timedelta(minutes=min(2 ** index, 60))
        report = self.process()
        self.assertEqual((report['attempted'], report['exhausted']), (0, 1))
        self.assertEqual(self.row().state, State.PENDING)
        self.assertTrue(self.path.exists())
        self.assertFalse(self.worker.consume(self.receipt, self.fail))
        self.now = self.receipt.expires_at
        self.process()
        self.assertEqual(len(self.scanner.scanned), 28)
        self.assertFalse(self.path.exists())
        self.assertFalse(QuarantinedUpload.objects.exists())
        self.assertFalse(self.worker.scan(self.receipt))

    def test_crash_after_claim_is_bounded_and_recoverable(self):
        with patch.object(self.worker, 'scan', side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.process()
        self.assertEqual(self.row().attempts, 1)
        self.assertFalse(self.process()['attempted'])
        self.now += timedelta(minutes=1)
        self.process()
        self.assertEqual(self.row().state, State.CLEARED_FOR_VALIDATION)

    def test_delayed_completion_after_expiry_cannot_recreate_work(self):
        def expire():
            self.now = self.receipt.expires_at
            self.process(scan=False)

        self.scanner.during_scan = expire
        self.process()
        self.assertFalse(QuarantinedUpload.objects.exists())
        self.assertFalse(QuarantineScanEvent.objects.exists())
        self.assertFalse(self.path.exists())

    @override_settings(QUARANTINE_MAX_FILES=1)
    def test_rejection_frees_quota_but_preserves_status_until_deadline(self):
        self.scanner.verdict = Verdict.DETECTED
        self.process()
        self.assertFalse(self.path.exists())
        self.assertEqual(self.row().state, State.REJECTED)
        self.assertIsNotNone(self.row().removed_at)
        self.assertFalse(self.worker.scan(self.receipt))
        new = self.upload()
        self.now = self.receipt.expires_at
        self.process(scan=False)
        self.assertEqual(QuarantinedUpload.objects.get().pk, new.content.submission_id)

    def test_cancelled_recovery_and_consumed_pair_removed_from_both_roots(self):
        self.worker.scan(self.receipt)
        self.worker.validate(self.receipt, lambda data: self.output)
        self.process()
        self.worker.consume(self.receipt, lambda data: None)
        backup = self.upload('input.json', b'{synthetic', Purpose.BACKUP_UPLOAD)
        self.revision = '2'
        self.process()
        self.assertEqual(self.row(backup).state, State.CANCELLED)
        self.assertEqual(QuarantinedUpload.objects.filter(state=State.CONSUMED).count(), 2)
        self.assertFalse(list(self.root.iterdir()))
        self.assertFalse(list(Path(settings.QUARANTINE_RECOVERY_ROOT).iterdir()))
        self.now = backup.expires_at
        self.process(scan=False)
        self.assertFalse(QuarantinedUpload.objects.exists())

    def test_interrupted_pair_cleanup_retries_without_releasing_quota_early(self):
        self.worker.scan(self.receipt)
        self.worker.validate(self.receipt, lambda data: self.output)
        self.scanner.verdict = Verdict.DETECTED
        unlink = Path.unlink

        def fail_second(path, *args, **kwargs):
            if len(list(self.root.iterdir())) == 1:
                raise PermissionError('private diagnostic')
            return unlink(path, *args, **kwargs)

        with patch.object(Path, 'unlink', fail_second):
            report = self.process()
        self.assertEqual(report['cleanup_failed'], 1)
        self.assertTrue(report['alert'])
        self.assertNotIn('private diagnostic', str(report))
        self.assertTrue(self.row().cleanup_failed)
        self.assertEqual(len(list(self.root.iterdir())), 1)
        with self.settings(QUARANTINE_MAX_FILES=2), self.assertRaises(IntakeUnavailable):
            self.upload()
        self.assertEqual(self.process()['cleanup_failed'], 0)
        self.assertFalse(list(self.root.iterdir()))
        self.assertFalse(self.row().cleanup_failed)

    def test_unregistered_partial_and_empty_reservations_only_expire_at_deadline(self):
        row = _reserve(self.owner.pk, Purpose.PROFILE_PHOTO, 'a', '1', 100)
        writer = _PrivateHandler(None, 'file', row, self.root, {'.jpg'}, 100)
        writer.new_file('file', 'input.jpg', None, None)
        writer.receive_data_chunk(b'partial', 0)
        writer.stream.close()
        empty = _reserve(self.owner.pk, Purpose.PROFILE_PHOTO, 'b', '1', 100)
        self.now = row.expires_at - timedelta(seconds=1)
        self.process(scan=False)
        self.assertTrue(writer.path.exists())
        self.now = empty.expires_at
        self.process(scan=False)
        self.assertFalse(writer.path.exists())
        self.assertFalse(QuarantinedUpload.objects.exists())
        self.assertFalse(self.scanner.scanned)

    def test_replacement_even_with_matching_bytes_is_not_owned(self):
        self.path.rename(self.root / 'original')
        self.path.write_bytes(self.data)
        self.now = self.receipt.expires_at
        report = self.process()
        self.assertEqual(report['cleanup_failed'], 1)
        self.assertEqual(self.row().state, State.EXPIRED)
        self.assertEqual(self.path.read_bytes(), self.data)
        self.assertEqual(len(list(self.root.iterdir())), 2)

    def test_digest_mismatch_and_unverified_legacy_identity_preserve_bytes(self):
        other = self.upload()
        QuarantinedUpload.objects.filter(pk=other.content.submission_id).update(storage_identity='')
        self.path.write_bytes(b'z' * len(self.data))
        self.now = other.expires_at
        self.assertEqual(self.process()['cleanup_failed'], 2)
        self.assertEqual(len(list(self.root.iterdir())), 2)

    def test_no_scanner_does_not_spend_attempts_or_record_a_verdict(self):
        self.now += timedelta(minutes=15)
        report = self.process(scan=False)
        self.assertTrue(report['alert'])
        self.assertEqual((report['due'], report['attempted']), (1, 0))
        self.assertEqual(self.row().attempts, 0)
        self.assertEqual(self.row().state, State.PENDING)
        self.assertFalse(QuarantineScanEvent.objects.exists())
        self.assertTrue(self.path.exists())

    def test_missing_before_first_cleanup_requires_reconciliation_not_false_success(self):
        displaced = self.path.with_name('displaced')
        self.path.rename(displaced)
        self.now = self.receipt.expires_at
        for _ in range(2):
            self.assertEqual(self.process()['cleanup_failed'], 1)
            self.assertIsNone(self.row().removed_at)
        displaced.rename(self.path)
        self.assertEqual(self.process()['removed'], 1)
        self.assertFalse(self.path.exists())

    def test_root_replacement_does_not_count_as_completed_cleanup(self):
        self.now = self.receipt.expires_at
        prior = self.root.with_name('prior')
        self.root.rename(prior)
        self.root.mkdir(mode=0o700)
        self.assertEqual(self.process()['cleanup_failed'], 1)
        self.assertTrue((prior / self.path.name).is_file())
        self.root.rmdir()
        prior.rename(self.root)
        self.assertEqual(self.process()['cleanup_failed'], 0)
        self.assertFalse(self.path.exists())

    def test_storage_outage_does_not_prevent_other_jobs_from_recovering(self):
        second = self.upload()
        displaced = self.path.with_name('displaced')
        self.path.rename(displaced)
        report = self.process()
        self.assertEqual(report['storage_unavailable'], 1)
        self.assertEqual(self.row().state, State.PENDING)
        self.assertEqual(self.row(second).state, State.CLEARED_FOR_VALIDATION)
        displaced.rename(self.path)
        self.now += timedelta(minutes=1)
        self.process()
        self.assertEqual(self.row().state, State.CLEARED_FOR_VALIDATION)

    def test_command_defaults_to_counts_only_and_retains_thirty_days_of_events(self):
        self.scanner.verdict = Verdict.INCOMPLETE
        self.process()
        self.now += timedelta(minutes=1)
        self.process()
        self.scanner.verdict = Verdict.DETECTED
        self.worker.scan(self.receipt)
        self.now = self.row().created_at + timedelta(days=30)
        with patch('hub.quarantine_lifecycle.timezone.now', return_value=self.now):
            stdout = StringIO()
            call_command('process_quarantine', stdout=stdout)
            self.assertTrue(self.path.exists())
            self.assertEqual(QuarantineScanEvent.objects.count(), 3)
            self.assertEqual(json.loads(stdout.getvalue())['events_due'], 1)
            applied = StringIO()
            call_command('process_quarantine', '--apply', stdout=applied)
        self.assertFalse(self.path.exists())
        self.assertEqual(QuarantineScanEvent.objects.count(), 2)
        for value in (self.path.name, self.owner.username, self.receipt.content.sha256,
                      str(self.receipt.content.submission_id), 'synthetic'):
            self.assertNotIn(value, stdout.getvalue() + applied.getvalue())

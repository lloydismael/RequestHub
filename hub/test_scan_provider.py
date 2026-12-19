"""In-memory ClamAV contract only. No daemon, live socket or real samples."""

import hashlib
import struct
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase
from django.utils import timezone

from hub import scan_provider
from hub.models import QuarantineScanEvent
from hub.quarantine import ContentRef, Purpose, ScanResult, State, Verdict
from hub.quarantine_lifecycle import process_quarantine
from hub.scan_provider import ClamAVCoverage, ClamAVScanner
from hub.test_quarantine_worker import WorkerFixture


class MemoryStream:
    family = 1

    def __init__(self, reply):
        self.reply = reply
        self.written = bytearray()
        self.closed = False
        self.peer = (321, 654, 654)
        self.timeouts = []

    def getsockopt(self, level, option, size):
        return struct.pack('=iII', *self.peer)

    def settimeout(self, seconds):
        self.timeouts.append(seconds)

    def sendall(self, data):
        self.written.extend(data)

    def recv(self, size):
        count = min(size, 7)
        part, self.reply = self.reply[:count], self.reply[count:]
        return part

    def close(self):
        self.closed = True


class SimulatedDaemon:
    def __init__(self, clock):
        self.clock = clock
        self.reply = b'stream: OK\0'
        self.streams = []
        self.offline = False
        self.change = lambda evidence: evidence

    def connect(self, content, correlation, timeout):
        if self.offline:
            raise ConnectionRefusedError
        stream = MemoryStream(self.reply)
        self.streams.append(stream)
        self.evidence = ClamAVCoverage(content=content, correlation=correlation, policy='fixture-v1',
                                       definitions_valid_until=self.clock() + timedelta(hours=1),
                                       supported=True, complete=True)
        return stream

    def coverage(self, correlation, timeout):
        return self.change(self.evidence)

    def scanner(self):
        return ClamAVScanner(connect=self.connect, coverage=self.coverage, daemon_pid=321, daemon_uid=654,
                             policy='fixture-v1', max_bytes=25 * 1024 * 1024, timeout=5, clock=self.clock)


def simulate_linux(test):
    # Simulate the Linux socket API even on a Windows developer machine.
    test.enterContext(patch.object(scan_provider, '_UNIX', 1))
    test.enterContext(patch.object(scan_provider, '_PEERCRED', 17))


class ClamAVContractTests(SimpleTestCase):
    def setUp(self):
        simulate_linux(self)
        self.now = timezone.now()
        self.daemon = SimulatedDaemon(lambda: self.now)
        self.scanner = self.daemon.scanner()
        self.data = b'synthetic content'
        self.content = ContentRef(uuid4(), uuid4().hex, hashlib.sha256(self.data).hexdigest())

    def verdict(self):
        correlation = uuid4()
        response = self.scanner.scan(self.content, self.data, correlation)
        result = self.scanner.authenticate(response, correlation)
        self.assertEqual(result.content, self.content)
        return result.verdict

    def test_framing_round_trips_approved_sizes_and_refuses_overflow_before_connect(self):
        for size in (5 * 1024 * 1024, 10 * 1024 * 1024, 25 * 1024 * 1024, 25 * 1024 * 1024 + 1):
            self.data = b'x' * size
            self.content = replace(self.content, sha256=hashlib.sha256(self.data).hexdigest())
            if size > 25 * 1024 * 1024:
                self.assertEqual(self.verdict(), Verdict.SKIPPED)
                self.assertEqual(len(self.daemon.streams), 3)
                continue
            self.assertEqual(self.verdict(), Verdict.COMPLETE_CLEAN)
            stream = self.daemon.streams[-1]
            self.assertTrue(stream.closed)
            self.assertTrue(stream.written.startswith(b'zINSTREAM\0'))
            offset = len(b'zINSTREAM\0')
            digest = hashlib.sha256()
            while True:
                length, = struct.unpack_from('!I', stream.written, offset)
                offset += 4
                if not length:
                    break
                self.assertLessEqual(length, 65536)
                digest.update(stream.written[offset:offset + length])
                offset += length
            self.assertEqual(offset, len(stream.written))
            self.assertEqual(digest.hexdigest(), self.content.sha256)

    def test_wrong_bytes_never_leave_worker(self):
        self.data = b'changed'
        self.assertEqual(self.verdict(), Verdict.INCOMPLETE)
        self.assertFalse(self.daemon.streams)

    def test_peer_and_transport_checked_before_streaming(self):
        for family, peer in [(2, (321, 654, 654)), (1, (111, 654, 654)), (1, (321, 111, 654))]:
            stream = MemoryStream(b'stream: OK\0')
            stream.family, stream.peer = family, peer
            self.daemon.connect = lambda *args: stream
            with self.assertRaises(PermissionError):
                self.daemon.scanner().scan(self.content, self.data, uuid4())
            self.assertTrue(stream.closed)
            self.assertFalse(stream.written)
        with patch.object(scan_provider, '_PEERCRED', None), self.assertRaises(PermissionError):
            self.scanner.scan(self.content, self.data, uuid4())
        self.assertFalse(self.daemon.streams)

    def test_plain_ok_without_independent_complete_coverage_stays_private(self):
        for field, value in [('complete', False), ('supported', False), ('complete', 1), ('policy', 'other'),
                             ('correlation', uuid4()), ('content', replace(self.content, version='other')),
                             ('content', replace(self.content, submission_id=uuid4())),
                             ('content', replace(self.content, sha256='0' * 64))]:
            with self.subTest(field=field):
                self.daemon.change = lambda proof: replace(proof, **{field: value})
                self.assertEqual(self.verdict(), Verdict.INCOMPLETE)
        self.daemon.change = lambda proof: None
        self.assertEqual(self.verdict(), Verdict.INCOMPLETE)

    def test_expiry_checked_when_authenticating(self):
        correlation = uuid4()
        response = self.scanner.scan(self.content, self.data, correlation)
        self.now += timedelta(hours=1)
        self.assertEqual(self.scanner.authenticate(response, correlation).verdict, Verdict.STALE)

    def test_wrong_correlation_foreign_forged_and_duplicate_results_denied(self):
        correlation = uuid4()
        response = self.scanner.scan(self.content, self.data, correlation)
        self.assertIsNone(self.daemon.scanner().authenticate(response, correlation))
        self.assertIsNone(self.scanner.authenticate(response, uuid4()))
        response = self.scanner.scan(self.content, self.data, correlation)
        self.assertIsNone(self.scanner.authenticate(ScanResult(self.content, Verdict.COMPLETE_CLEAN), correlation))
        response = self.scanner.scan(self.content, self.data, correlation)
        self.assertEqual(self.scanner.authenticate(response, correlation).verdict, Verdict.COMPLETE_CLEAN)
        self.assertIsNone(self.scanner.authenticate(response, correlation))

    def test_overlapping_worker_threads_keep_separate_single_use_results(self):
        both_scanned = Barrier(2, timeout=5)
        first_scanned = Barrier(2, timeout=5)

        def run(index):
            content = replace(self.content, version=str(index))
            correlation = uuid4()
            if index == 1:
                first_scanned.wait()
            ticket = self.scanner.scan(content, self.data, correlation)
            if index == 0:
                first_scanned.wait()
            both_scanned.wait()
            return self.scanner.authenticate(ticket, correlation)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, [0, 1]))
        self.assertEqual(results, [ScanResult(replace(self.content, version=str(i)), Verdict.COMPLETE_CLEAN)
                                   for i in range(2)])

    def test_late_coverage_cannot_clear_an_otherwise_successful_exchange(self):
        elapsed = 0

        def late(proof):
            nonlocal elapsed
            elapsed = 5
            return proof

        self.daemon.change = late
        with patch.object(scan_provider, 'monotonic', lambda: elapsed), self.assertRaises(TimeoutError):
            self.verdict()
        self.assertTrue(self.daemon.streams[-1].closed)

    def test_partial_multiple_oversized_limit_and_unsupported_replies_never_clear(self):
        for reply in (b'', b'stream: OK', b'stream: OK\0unexpected', b'stream: OK\0stream: OK\0',
                      b'stream: unsupported ERROR\0', b'INSTREAM size limit exceeded. ERROR\0',
                      b'stream: Heuristics.Limits.Exceeded.MaxFileSize FOUND\0',
                      b'stream: Heuristics.Encrypted.Zip FOUND\0', b'stream: ' + b'x' * 4096 + b' FOUND\0'):
            self.daemon.reply = reply
            self.assertEqual(self.verdict(), Verdict.INCOMPLETE)
            self.assertTrue(self.daemon.streams[-1].closed)

    def test_single_deadline_even_for_slow_fragmented_reply(self):
        with patch.object(scan_provider, 'monotonic', side_effect=range(100)), self.assertRaises(TimeoutError):
            self.verdict()
        stream = self.daemon.streams[-1]
        self.assertTrue(stream.closed)
        self.assertGreater(stream.timeouts[0], stream.timeouts[-1])


class ClamAVWorkerTests(WorkerFixture):
    def setUp(self):
        super().setUp()
        simulate_linux(self)
        self.daemon = SimulatedDaemon(lambda: self.now)
        self.worker = self.make_worker(self.daemon.scanner())

    def test_outage_retry_all_purposes_and_independent_output_check(self):
        receipts = [self.receipt, self.upload('change.jpg', self.data, Purpose.CHANGELOG_IMAGE),
                    self.upload('book.xlsx', b'PK\x03\x04sample', Purpose.SQR_IMPORT),
                    self.upload('backup.json', b'{}', Purpose.BACKUP_UPLOAD)]
        self.daemon.offline = True
        report = process_quarantine(worker=self.worker, apply=True, clock=lambda: self.now)
        self.assertEqual((report['attempted'], report['pending']), (4, 4))
        self.assertEqual(QuarantineScanEvent.objects.filter(outcome=Verdict.UNAVAILABLE).count(), 4)
        self.daemon.offline = False
        self.now += timedelta(minutes=1)
        process_quarantine(worker=self.worker, apply=True, clock=lambda: self.now)
        for receipt in receipts:
            self.assertEqual(self.row(receipt).state, State.CLEARED_FOR_VALIDATION)
        self.worker.validate(self.receipt, lambda _: self.output)
        output = self.row().derived_output
        self.assertEqual(output.state, State.PENDING)
        self.worker.scan(output.receipt())
        output.refresh_from_db()
        self.assertEqual(output.state, State.READY)
        self.assertEqual(len(self.daemon.streams), 5)

    def test_detection_cleanup_and_minimal_evidence(self):
        self.daemon.reply = b'stream: Synthetic.Test.Signature FOUND\0'
        report = process_quarantine(worker=self.worker, apply=True, clock=lambda: self.now)
        self.assertEqual(report['removed'], 1)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.row().state, State.REJECTED)
        event = QuarantineScanEvent.objects.get()
        self.assertEqual((event.provider, event.policy, event.outcome), ('clamav', 'fixture-v1', Verdict.DETECTED))
        self.assertNotIn('Synthetic.Test.Signature', str(vars(event)))

    def test_incomplete_stale_and_timeout_preserve_private_work(self):
        self.daemon.change = lambda proof: replace(proof, complete=False)
        self.assertFalse(self.worker.scan(self.receipt))
        self.daemon.change = lambda proof: replace(proof, definitions_valid_until=self.now)
        self.assertFalse(self.worker.scan(self.receipt))
        with patch.object(scan_provider, 'monotonic', side_effect=range(100)):
            self.assertFalse(self.worker.scan(self.receipt))
        self.assertCountEqual(QuarantineScanEvent.objects.values_list('outcome', flat=True),
                              [Verdict.INCOMPLETE, Verdict.STALE, Verdict.TIMEOUT])
        self.assertEqual(self.row().state, State.PENDING)
        self.assertTrue(self.path.exists())

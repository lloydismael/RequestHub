import hashlib
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, transaction
from django.test import RequestFactory, TransactionTestCase, override_settings
from django.test.client import BOUNDARY, MULTIPART_CONTENT, encode_multipart

from accounts import recovery
from accounts.models import StoredFile, User
from hub.models import QuarantinedUpload
from hub.quarantine import Purpose, State
from hub.quarantine_storage import (
    IntakeUnavailable, UploadRejected, accept_comparison_pair, accept_upload,
)

BEFORE_IMAGE = b'\xff\xd8\xffbefore-image'
AFTER_IMAGE = b'\x89PNG\r\n\x1a\nafter-image'


class IntakeTests(TransactionTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name).resolve()
        self.ordinary, self.recovery, self.media = base / 'ordinary', base / 'recovery', base / 'media'
        for root in (self.ordinary, self.recovery, self.media):
            root.mkdir(mode=0o700)
        self.enterContext(override_settings(
            QUARANTINE_ROOT=self.ordinary, QUARANTINE_RECOVERY_ROOT=self.recovery, MEDIA_ROOT=self.media,
        ))
        self.user = User.objects.create_user(username='intake-admin', role=User.Roles.ADMIN)
        self.factory = RequestFactory()

    def request(self, name='input.xlsx', data=b'PK\x03\x04' + b'x' * 70000):
        request = self.factory.post('/synthetic/', {'file': SimpleUploadedFile(name, data)})
        request.user = self.user
        return request

    def accept(self, request, purpose=Purpose.SQR_IMPORT, authorized=True):
        return accept_upload(
            request, field_name='file', purpose=purpose, target_id='target', target_revision='v1',
            authorize=lambda actor, operation, target, revision: authorized and actor == self.user,
        )

    def assert_empty(self):
        self.assertFalse(QuarantinedUpload.objects.exists())
        self.assertEqual(list(self.ordinary.iterdir()) + list(self.recovery.iterdir()), [])

    def pair_request(self, parts=None):
        if parts is None:
            parts = {
                'before_image': SimpleUploadedFile('before.jpg', BEFORE_IMAGE),
                'after_image': SimpleUploadedFile('after.png', AFTER_IMAGE),
            }
        request = self.factory.generic(
            'PUT', '/synthetic/', encode_multipart(BOUNDARY, parts), content_type=MULTIPART_CONTENT,
        )
        request.user = self.user
        return request

    def accept_pair(self, request, *, authorize=None, on_register=None, target_id='entry'):
        return accept_comparison_pair(
            request, target_id=target_id, target_revision='rev1',
            authorize=authorize or (lambda *args: True),
            on_register=on_register or (lambda before, after: None),
        )

    def assert_pair_rejected(self, parts):
        with self.assertRaises(UploadRejected):
            self.accept_pair(self.pair_request(parts))
        self.assert_empty()

    def test_pending_survives_reload_without_parsing_or_media_and_export_access(self):
        data = b'PK\x03\x04' + b'x' * 70000
        request = self.request('private.xlsx', data)
        receipt = self.accept(request)
        self.assertFalse(request.FILES)
        work = QuarantinedUpload.objects.get(state=State.PENDING)
        self.assertEqual(work.receipt(), receipt)
        self.assertEqual(work.size_bytes, len(data))
        self.assertEqual(work.expires_at - work.created_at, timedelta(hours=24))
        self.assertEqual(receipt.content.sha256, hashlib.sha256(data).hexdigest())
        stored, = self.ordinary.iterdir()
        self.assertNotIn('private', stored.name)
        self.assertEqual(stored.read_bytes(), data)
        backup = self.accept(self.request('private.json', b'{not yet parsed'), Purpose.BACKUP_UPLOAD)
        private, = self.recovery.iterdir()
        self.assertEqual(private.read_bytes(), b'{not yet parsed')
        self.assertFalse(StoredFile.objects.exists())
        self.assertEqual(list(self.media.iterdir()), [])
        payload = recovery.build_payload()
        self.assertNotIn('hub.quarantinedupload', payload['models'])
        self.assertNotIn(str(backup.content.submission_id), str(payload))
        self.assertNotIn(receipt.content.sha256, str(payload))

    def test_disabled_missing_and_overlapping_roots_fail_closed(self):
        for root in ('', self.media, self.media / 'subdir', self.ordinary, self.ordinary.parent,
                     self.ordinary.parent / 'missing'):
            with self.subTest(root=root), self.settings(QUARANTINE_RECOVERY_ROOT=root):
                with self.assertRaises(IntakeUnavailable):
                    self.accept(self.request())
                self.assert_empty()

    def test_authorization_precedes_streaming_and_is_rechecked_before_registration(self):
        request = self.request()
        with self.assertRaises(PermissionDenied):
            self.accept(request, authorized=False)
        self.assertFalse(request._read_started)
        answers = iter((True, False))
        with self.assertRaises(PermissionDenied):
            accept_upload(request, field_name='file', purpose=Purpose.SQR_IMPORT, target_id='t',
                          target_revision='1', authorize=lambda *args: next(answers))
        self.assert_empty()

    def test_refuses_preparsed_requests_or_ambient_transactions(self):
        request = self.request()
        self.assertTrue(request.FILES)
        with self.assertRaises(UploadRejected):
            self.accept(request)
        with transaction.atomic(), self.assertRaises(IntakeUnavailable):
            self.accept(self.request())
        self.assert_empty()

    def test_invalid_class_signature_empty_and_unexpected_second_file_are_refused(self):
        for name, data, purpose in (
            ('image.png', b'PK\x03\x04', Purpose.SQR_IMPORT), ('book.xlsx', b'text', Purpose.SQR_IMPORT),
            ('photo.jpg', b'not jpeg', Purpose.PROFILE_PHOTO), ('before.webp', b'', Purpose.CHANGELOG_IMAGE),
            ('backup.json', b'[]', Purpose.BACKUP_UPLOAD),
        ):
            with self.subTest(name=name), self.assertRaises(UploadRejected):
                self.accept(self.request(name, data), purpose)
            self.assert_empty()
        request = self.factory.post('/synthetic/', {
            'file': [SimpleUploadedFile('a.xlsx', b'PK\x03\x04'), SimpleUploadedFile('b.xlsx', b'PK\x03\x04')],
        })
        request.user = self.user
        with self.assertRaises(UploadRejected):
            self.accept(request)
        self.assert_empty()

    @override_settings(BACKUP_MAX_BYTES=8)
    def test_limit_uses_actual_chunks_and_includes_exact_boundary(self):
        with self.assertRaises(UploadRejected):
            self.accept(self.request('b.json', b'{' + b'x' * 8), Purpose.BACKUP_UPLOAD)
        self.assert_empty()
        self.accept(self.request('b.json', b'{' + b'x' * 7), Purpose.BACKUP_UPLOAD)
        self.assertEqual(QuarantinedUpload.objects.get().size_bytes, 8)

    def test_interrupted_multipart_and_failed_disk_flush_leave_no_receipt(self):
        original = self.request()
        body = original.body.rsplit(b'\r\n--', 1)[0]
        request = self.factory.generic('POST', '/synthetic/', body, content_type=original.headers['Content-Type'])
        request.user = self.user
        with self.assertRaises(UploadRejected):
            self.accept(request)
        self.assert_empty()
        with patch('hub.quarantine_storage.os.fsync', side_effect=OSError), self.assertRaises(IntakeUnavailable):
            self.accept(self.request())
        self.assert_empty()

    def test_registration_failure_rolls_back_bytes_and_reservation(self):
        original = QuarantinedUpload.save

        def fail_pending(row, *args, **kwargs):
            original(row, *args, **kwargs)
            if row.state == State.PENDING:
                raise DatabaseError('registration failed')

        with patch.object(QuarantinedUpload, 'save', fail_pending), self.assertRaises(IntakeUnavailable):
            self.accept(self.request())
        self.assert_empty()

    @override_settings(QUARANTINE_MAX_PER_OWNER=1)
    def test_owner_quota_spans_purposes_but_not_other_owners(self):
        self.accept(self.request())
        with self.assertRaises(IntakeUnavailable):
            self.accept(self.request('photo.jpg', b'\xff\xd8\xfftest'), Purpose.PROFILE_PHOTO)
        self.user = User.objects.create_user(username='second')
        self.accept(self.request('photo.jpg', b'\xff\xd8\xfftest'), Purpose.PROFILE_PHOTO)
        self.assertEqual(QuarantinedUpload.objects.count(), 2)

    @override_settings(QUARANTINE_MAX_FILES=1)
    def test_unregistered_work_reserves_capacity_without_becoming_a_job(self):
        def authorize(*args):
            if QuarantinedUpload.objects.exists():
                row = QuarantinedUpload.objects.get()
                self.assertEqual(row.state, QuarantinedUpload.RECEIVING)
                with self.assertRaises(ValueError):
                    row.receipt()
                with self.assertRaises(IntakeUnavailable):
                    self.accept(self.request())
            return True

        accept_upload(self.request(), field_name='file', purpose=Purpose.SQR_IMPORT,
                      target_id='target', target_revision='1', authorize=authorize)
        self.assertEqual(QuarantinedUpload.objects.get().state, State.PENDING)

    def test_storage_length_must_still_match_before_issuing_a_receipt(self):
        def authorize(*args):
            for stored in self.ordinary.iterdir():
                stored.write_bytes(b'')
            return True

        with self.assertRaises(IntakeUnavailable):
            accept_upload(self.request(), field_name='file', purpose=Purpose.SQR_IMPORT,
                          target_id='target', target_revision='1', authorize=authorize)
        self.assert_empty()

    @override_settings(QUARANTINE_MAX_BYTES=10, QUARANTINE_MAX_FILES=2)
    def test_global_limits_include_both_storage_roots(self):
        self.accept(self.request('first.png', b'\x89PNG\r\n\x1a\n'), Purpose.CHANGELOG_IMAGE)
        with self.assertRaises(IntakeUnavailable):
            self.accept(self.request('b.json', b'{ }'), Purpose.BACKUP_UPLOAD)
        self.accept(self.request('b.json', b'{}'), Purpose.BACKUP_UPLOAD)
        with self.settings(QUARANTINE_MAX_BYTES=100):
            with self.assertRaises(IntakeUnavailable):
                self.accept(self.request('third.xlsx', b'PK\x03\x04'))
        self.assertEqual(QuarantinedUpload.objects.count(), 2)
        self.assertEqual(len(list(self.recovery.iterdir())), 1)

    def test_comparison_pair_registers_both_scoped_targets_in_one_transaction(self):
        results, seen = [], []

        def authorize(owner, purpose, target, revision):
            seen.append((owner, purpose, target, revision))
            return owner == self.user

        def on_register(before_receipt, after_receipt):
            self.assertFalse(transaction.get_autocommit())
            rows = {row.target_id: row for row in QuarantinedUpload.objects.all()}
            self.assertEqual(set(rows), {'entry:before', 'entry:after'})
            self.assertTrue(all(row.state == State.PENDING for row in rows.values()))
            results.append((before_receipt, after_receipt))

        request = self.pair_request({
            'after_image': SimpleUploadedFile('after.png', AFTER_IMAGE),
            'before_image': SimpleUploadedFile('before.jpg', BEFORE_IMAGE),
        })
        before_receipt, after_receipt = self.accept_pair(request, authorize=authorize, on_register=on_register)
        self.assertFalse(request.FILES)
        self.assertEqual(results, [(before_receipt, after_receipt)])
        self.assertEqual((before_receipt.target_id, after_receipt.target_id), ('entry:before', 'entry:after'))
        self.assertEqual((before_receipt.target_revision, after_receipt.target_revision), ('rev1', 'rev1'))
        self.assertEqual([value[1:] for value in seen], [
            (Purpose.CHANGELOG_IMAGE, 'entry', 'rev1'), (Purpose.CHANGELOG_IMAGE, 'entry', 'rev1'),
        ])
        rows = {row.target_id: row for row in QuarantinedUpload.objects.all()}
        self.assertEqual(rows['entry:before'].size_bytes, len(BEFORE_IMAGE))
        self.assertEqual(rows['entry:after'].size_bytes, len(AFTER_IMAGE))
        self.assertEqual(rows['entry:before'].sha256, hashlib.sha256(BEFORE_IMAGE).hexdigest())
        self.assertEqual(rows['entry:after'].sha256, hashlib.sha256(AFTER_IMAGE).hexdigest())
        self.assertEqual({path.read_bytes() for path in self.ordinary.iterdir()}, {BEFORE_IMAGE, AFTER_IMAGE})
        self.assertFalse(StoredFile.objects.exists())
        self.assertEqual(list(self.media.iterdir()), [])

    def test_comparison_pair_refuses_partial_duplicate_extra_or_invalid_requests(self):
        valid = SimpleUploadedFile('valid.jpg', BEFORE_IMAGE)
        self.assert_pair_rejected({'before_image': valid})
        self.assert_pair_rejected({'after_image': SimpleUploadedFile('after.png', AFTER_IMAGE)})
        self.assert_pair_rejected({
            'before_image': [SimpleUploadedFile('one.jpg', BEFORE_IMAGE), SimpleUploadedFile('two.jpg', BEFORE_IMAGE)],
            'after_image': SimpleUploadedFile('after.png', AFTER_IMAGE),
        })
        self.assert_pair_rejected({
            'before_image': SimpleUploadedFile('before.jpg', BEFORE_IMAGE),
            'after_image': SimpleUploadedFile('after.png', AFTER_IMAGE),
            'thumbnail': SimpleUploadedFile('thumb.jpg', BEFORE_IMAGE),
        })
        self.assert_pair_rejected({
            'before_image': SimpleUploadedFile('before.jpg', BEFORE_IMAGE),
            'after_image': SimpleUploadedFile('after.png', AFTER_IMAGE),
            'caption': 'extra field',
        })
        self.assert_pair_rejected({
            'before_image': SimpleUploadedFile('before.gif', BEFORE_IMAGE),
            'after_image': SimpleUploadedFile('after.png', AFTER_IMAGE),
        })
        self.assert_pair_rejected({
            'before_image': SimpleUploadedFile('before.jpg', b'not a jpeg'),
            'after_image': SimpleUploadedFile('after.png', AFTER_IMAGE),
        })
        for length in ('', '0', 'abc', str(2 * 5 * 1024 * 1024 + 64 * 1024 + 1)):
            request = self.pair_request()
            request.META['CONTENT_LENGTH'] = length
            with self.subTest(length=length), self.assertRaises(UploadRejected):
                self.accept_pair(request)
            self.assert_empty()
        request = self.pair_request()
        request.method = 'POST'
        with self.assertRaises(UploadRejected):
            self.accept_pair(request)
        self.assert_empty()
        request = self.pair_request()
        request.body
        self.assertTrue(request._read_started)
        with self.assertRaises(UploadRejected):
            self.accept_pair(request)
        self.assert_empty()

    @override_settings(QUARANTINE_MAX_PER_OWNER=1)
    def test_comparison_pair_second_quota_refusal_releases_first_reservation(self):
        with self.assertRaises(IntakeUnavailable):
            self.accept_pair(self.pair_request())
        self.assert_empty()

    @override_settings(QUARANTINE_MAX_BYTES=1)
    def test_comparison_pair_global_capacity_refusal_releases_both_reservations(self):
        with self.assertRaises(IntakeUnavailable):
            self.accept_pair(self.pair_request())
        self.assert_empty()

    def test_comparison_pair_rechecks_authorization_before_and_after_parsing(self):
        request = self.pair_request()
        with self.assertRaises(PermissionDenied):
            self.accept_pair(request, authorize=lambda *args: False)
        self.assertFalse(request._read_started)
        self.assert_empty()
        answers, registered = iter((True, False)), []
        callback = lambda before, after: registered.append((before, after))

        with self.assertRaises(PermissionDenied):
            self.accept_pair(self.pair_request(), authorize=lambda *args: next(answers), on_register=callback)
        self.assertEqual(registered, [])
        self.assert_empty()

    def test_comparison_pair_enforces_per_file_limit_and_total_overhead(self):
        with patch('hub.quarantine_storage._file_policy', return_value=({'.jpg'}, 32)):
            with self.assertRaises(UploadRejected):
                self.accept_pair(self.pair_request({
                    'before_image': SimpleUploadedFile('before.jpg', b'\xff\xd8\xff' + b'x' * 30),
                    'after_image': SimpleUploadedFile('after.jpg', b'\xff\xd8\xff'),
                }))
            self.assert_empty()
            request = self.pair_request({
                'before_image': SimpleUploadedFile('before.jpg', b'\xff\xd8\xff'),
                'after_image': SimpleUploadedFile('after.jpg', b'\xff\xd8\xff'),
            })
            request.META['CONTENT_LENGTH'] = str(6 + 64 * 1024 + 1)
            with self.assertRaises(UploadRejected):
                self.accept_pair(request)
            self.assert_empty()

    def test_comparison_pair_callback_failure_discards_both_files_and_reservations(self):
        def fail(before_receipt, after_receipt):
            self.assertEqual(QuarantinedUpload.objects.count(), 2)
            raise DatabaseError('link failed')

        with self.assertRaises(IntakeUnavailable):
            self.accept_pair(self.pair_request(), on_register=fail)
        self.assert_empty()

    def test_comparison_pair_unexpected_callback_error_discards_both_files(self):
        def fail(before_receipt, after_receipt):
            raise RuntimeError('boom')

        with self.assertRaises(RuntimeError):
            self.accept_pair(self.pair_request(), on_register=fail)
        self.assert_empty()

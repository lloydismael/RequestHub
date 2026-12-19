from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError
from django.test import Client, TransactionTestCase, override_settings
from django.test.client import BOUNDARY, MULTIPART_CONTENT, encode_multipart
from django.urls import include, path, reverse
from django.utils import timezone

from accounts import recovery
from accounts.models import BackupSnapshot, RecoveryEvent, RecoveryPreview, User
from accounts.recovery_quarantine import BackupWorker, backup_request, backup_status_view
from hub.models import Account, QuarantinedUpload
from hub.quarantine import State, Verdict
from hub.quarantine_lifecycle import process_quarantine
from hub.test_quarantine_worker import SyntheticScanner


class BackupQuarantineTests(TransactionTestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.private, self.backups = base / 'private', base / 'backups'
        for folder in (self.private, self.backups):
            folder.mkdir(mode=0o700)
        self.now = timezone.now()
        self.scanner = SyntheticScanner()
        self.worker = BackupWorker(scanner=self.scanner, clock=lambda: self.now)
        urls = ModuleType('isolated_backup_urls')
        urls.urlpatterns = [
            path('isolated/backup/validate/', backup_request, name='current-upload'),
            path('isolated/restore/', backup_request, name='legacy-upload'),
            path('isolated/status/<uuid:submission_id>/', backup_status_view(self.worker), name='backup-status'),
            path('', include('request_hub.urls')),
        ]
        self.enterContext(override_settings(ROOT_URLCONF=urls, QUARANTINE_ROOT=self.private,
                                            QUARANTINE_RECOVERY_ROOT=self.backups, MEDIA_ROOT=base / 'media'))
        self.actor = User.objects.create_user(username='backup-owner', role=User.Roles.ADMIN, must_change_password=False)
        self.client.force_login(self.actor)
        Account.objects.create(name='Original')
        Account.objects.update(created_at=self.now.replace(microsecond=0))
        self.payload = recovery.build_payload()
        Account.objects.update(name='Current')

    def put(self, data, route='current-upload', *, client=None, **headers):
        body = encode_multipart(BOUNDARY, {'backup_file': SimpleUploadedFile('private.json', data)})
        return (client or self.client).put(reverse(route), body, content_type=MULTIPART_CONTENT, **headers)

    def submit(self, data=None, route='current-upload'):
        response = self.put(data or recovery.canonical(self.payload), route)
        self.assertEqual(response.status_code, 202)
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(set(response.json()), {'submission_id', 'status'})
        row = QuarantinedUpload.objects.get(pk=response.json()['submission_id'])
        self.url = reverse('backup-status', args=[row.pk])
        return row

    def clear(self, data=None, route='current-upload'):
        row = self.submit(data, route)
        self.assertTrue(self.worker.scan(row.receipt()))
        return row

    def resume(self):
        return self.client.post(self.url, {'action': 'resume'})

    def restore(self, token, phrase='RESTORE'):
        return self.client.post(reverse('accounts:restore'), {
            'preview_token': token, 'confirm_restore': '1', 'confirmation_phrase': phrase,
        })

    def test_outage_restart_and_explicit_preview_then_separate_restore(self):
        with patch.object(recovery, 'read_upload', side_effect=AssertionError('premature parse')):
            row = self.submit()
            self.assertFalse(list(self.private.iterdir()))
            self.assertEqual(len(list(self.backups.iterdir())), 1)
            self.scanner.verdict = Verdict.UNAVAILABLE
            self.assertFalse(self.worker.scan(row.receipt()))
            self.now += timedelta(minutes=16)
            self.assertContains(self.client.get(self.url), 'Scan delayed')
            self.assertEqual(self.resume().status_code, 409)
            self.assertTrue(BackupWorker(scanner=SyntheticScanner()).scan(row.receipt()))
            self.assertFalse(self.worker.validate(row.receipt(), lambda data: self.fail('background parse')))
            page = self.client.get(self.url)
            self.assertContains(page, 'Continue to preview')
            self.assertNotContains(page, 'private.json')
            self.assertNotContains(page, 'preview_token')
            self.assertFalse(RecoveryPreview.objects.exists())
            self.assertFalse(RecoveryEvent.objects.exists())
        page = self.resume()
        self.assertTemplateUsed(page, 'accounts/restore_preview.html')
        self.assertIn('no-store', page['Cache-Control'])
        token = page.context['preview_token']
        self.assertEqual(RecoveryPreview.objects.get().payload, self.payload)
        self.assertEqual(self.resume().status_code, 409)
        self.assertEqual(process_quarantine(apply=True)['removed'], 1)
        self.assertFalse(list(self.backups.iterdir()))
        self.assertContains(self.client.get(self.url), 'Completed')
        self.restore(token, phrase='')
        self.assertFalse(BackupSnapshot.objects.exists())
        self.assertEqual(Account.objects.get().name, 'Current')
        self.restore(token)
        self.assertEqual(Account.objects.get().name, 'Original')
        self.assertEqual(BackupSnapshot.objects.get().payload['data'][0]['fields']['name'], 'Current')
        self.restore(token)
        self.assertEqual(BackupSnapshot.objects.count(), 1)

    def test_legacy_upload_requires_clearance_and_preview_expires_independently(self):
        data = recovery.canonical({k: self.payload[k] for k in ('app', 'created_at', 'data')} | {'backup_version': 1})
        row = self.submit(data, 'legacy-upload')
        self.assertEqual(self.resume().status_code, 409)
        self.assertTrue(self.worker.scan(row.receipt()))
        before = timezone.now()
        page = self.resume()
        self.assertContains(page, 'Legacy backup has no checksum.')
        preview = RecoveryPreview.objects.get()
        self.assertGreaterEqual(preview.expires_at, before + timedelta(minutes=15))
        self.assertLessEqual(preview.expires_at, timezone.now() + timedelta(minutes=15))
        RecoveryPreview.objects.update(expires_at=before)
        self.restore(str(preview.token))
        self.assertFalse(BackupSnapshot.objects.exists())
        self.assertEqual(Account.objects.get().name, 'Current')

    def test_both_entry_points_enforce_limit_and_header_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.actor)
        data = recovery.canonical(self.payload)
        token = str(client.get(reverse('accounts:update')).context['csrf_token'])
        for route in ('current-upload', 'legacy-upload'):
            self.assertEqual(self.put(data, route, client=client).status_code, 403)
            with self.settings(BACKUP_MAX_BYTES=len(data) - 1):
                self.assertEqual(self.put(data, route).status_code, 400)
            with self.settings(BACKUP_MAX_BYTES=len(data)):
                response = self.put(data, route, client=client, HTTP_X_CSRFTOKEN=token)
                self.assertEqual(response.status_code, 202)
        self.assertEqual(QuarantinedUpload.objects.count(), 2)
        row = QuarantinedUpload.objects.first()
        self.worker.scan(row.receipt())
        url = reverse('backup-status', args=[row.pk])
        self.assertEqual(client.post(url, {'action': 'resume'}).status_code, 403)
        self.assertFalse(RecoveryPreview.objects.exists())
        token = str(client.get(url).context['csrf_token'])
        page = client.post(url, {'action': 'resume', 'csrfmiddlewaretoken': token})
        self.assertTemplateUsed(page, 'accounts/restore_preview.html')
        self.assertContains(page, reverse('accounts:restore'))

    def test_only_owner_with_current_admin_role_may_continue(self):
        self.clear()
        self.client.force_login(User.objects.create_user(username='other', role=User.Roles.ADMIN))
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.resume().status_code, 404)
        self.client.force_login(self.actor)
        User.objects.filter(pk=self.actor.pk).update(role=User.Roles.ENGINEER)
        self.assertEqual(self.put(b'{}').status_code, 403)
        self.assertEqual(self.resume().status_code, 404)
        self.assertFalse(RecoveryPreview.objects.exists())

    def test_detection_expiry_and_invalid_actions_never_parse(self):
        with patch.object(recovery, 'read_upload', side_effect=AssertionError('not authorized to parse')):
            self.scanner.verdict = Verdict.DETECTED
            self.clear(route='legacy-upload')
            self.assertEqual(self.resume().status_code, 409)
            self.scanner.verdict = Verdict.COMPLETE_CLEAN
            row = self.clear()
            for post in ({}, {'action': ['resume', 'resume']}, {'action': 'resume', 'confirm_restore': '1'}):
                self.assertEqual(self.client.post(self.url, post).status_code, 400)
            self.now = row.expires_at
            self.assertEqual(self.resume().status_code, 409)
        self.assertFalse(RecoveryPreview.objects.exists())

    def test_invalid_json_or_payload_is_rejected_without_leaking_details(self):
        for data in (b'{"private-key":1,"private-key":2}', recovery.canonical(self.payload | {'checksum': 'bad'})):
            row = self.clear(data)
            response = self.resume()
            self.assertNotContains(response, 'private-key', status_code=400)
            row.refresh_from_db()
            self.assertEqual(row.state, State.REJECTED)
            self.assertEqual(self.resume().status_code, 409)
        self.assertEqual(RecoveryEvent.objects.filter(action='validate', outcome='failed').count(), 2)
        self.assertNotIn('private-key', str(list(RecoveryEvent.objects.values_list('details', flat=True))))
        self.assertFalse(RecoveryPreview.objects.exists())

    def test_revocation_while_parsing_prevents_preview(self):
        row = self.clear()
        read = recovery.read_upload
        def revoke(upload):
            User.objects.filter(pk=self.actor.pk).update(role=User.Roles.ENGINEER)
            return read(upload)
        with patch.object(recovery, 'read_upload', side_effect=revoke):
            self.assertEqual(self.resume().status_code, 409)
        row.refresh_from_db()
        self.assertEqual(row.state, State.CANCELLED)
        self.assertFalse(RecoveryPreview.objects.exists())

    def test_changed_bytes_during_parse_require_review(self):
        row = self.clear()
        read = recovery.read_upload
        def change(upload):
            file = next(self.backups.iterdir())
            file.write_bytes(b' ' * row.size_bytes)
            return read(upload)
        with patch.object(recovery, 'read_upload', side_effect=change):
            self.assertEqual(self.resume().status_code, 409)
        row.refresh_from_db()
        self.assertEqual(row.state, State.REVIEW_REQUIRED)
        self.assertFalse(RecoveryPreview.objects.exists())

    def test_expiry_during_preview_rolls_back_preview_and_success_event(self):
        row = self.clear()
        create = recovery.create_preview
        def expire(*args, **kwargs):
            result = create(*args, **kwargs)
            self.now = row.expires_at
            return result
        with patch.object(recovery, 'create_preview', side_effect=expire):
            self.assertEqual(self.resume().status_code, 409)
        self.assertFalse(RecoveryPreview.objects.exists())
        self.assertFalse(RecoveryEvent.objects.exists())
        self.assertContains(self.client.get(self.url), 'Expired')

    def test_preview_write_failure_rolls_back_and_can_retry(self):
        row = self.clear()
        with patch.object(recovery, 'audit', side_effect=DatabaseError('unavailable')):
            self.assertEqual(self.resume().status_code, 503)
        row.refresh_from_db()
        self.assertEqual(row.state, State.CLEARED_FOR_VALIDATION)
        self.assertFalse(RecoveryPreview.objects.exists())
        self.assertEqual(self.resume().status_code, 200)
        self.assertEqual(RecoveryPreview.objects.count(), 1)

    def test_overlapping_resumes_only_issue_one_preview(self):
        self.clear()
        read = recovery.read_upload

        def overlap(upload):
            with patch.object(recovery, 'read_upload', read):
                self.assertEqual(self.resume().status_code, 200)
            return read(upload)

        with patch.object(recovery, 'read_upload', side_effect=overlap):
            self.assertEqual(self.resume().status_code, 409)
        self.assertEqual(RecoveryPreview.objects.count(), 1)
        self.assertEqual(RecoveryEvent.objects.filter(action='validate', outcome='success').count(), 1)

    def test_expiry_at_receipt_save_cannot_issue_a_preview(self):
        row = self.clear()
        save = QuarantinedUpload.save

        def expire(instance, **kwargs):
            save(instance, **kwargs)
            if instance.state == State.CONSUMED:
                self.now = row.expires_at

        with patch.object(QuarantinedUpload, 'save', expire):
            self.assertEqual(self.resume().status_code, 409)
        self.assertFalse(RecoveryPreview.objects.exists())
        self.assertFalse(RecoveryEvent.objects.exists())

    def test_render_failure_does_not_reject_a_valid_backup(self):
        row = self.clear()
        with (
            patch('accounts.recovery_views.render', side_effect=ValueError('render failure')),
            self.assertRaisesMessage(ValueError, 'render failure'),
        ):
            self.resume()
        self.assertFalse(RecoveryPreview.objects.exists())
        row.refresh_from_db()
        self.assertEqual(row.state, State.CLEARED_FOR_VALIDATION)
        self.assertEqual(self.resume().status_code, 200)

    def test_internal_snapshot_preview_still_works_while_upload_is_pending(self):
        row = self.submit()
        snapshot = recovery.create_snapshot(self.actor)
        page = self.client.post(reverse('accounts:backup-preview', args=[snapshot.pk]))
        self.assertTemplateUsed(page, 'accounts/restore_preview.html')
        self.assertEqual(RecoveryPreview.objects.get().snapshot, snapshot)
        row.refresh_from_db()
        self.assertEqual(row.state, State.PENDING)
        self.assertNotIn('hub.quarantinedupload', snapshot.payload['models'])

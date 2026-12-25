"""Synthetic mixed-queue drill. No application routes or scanner are enabled."""

from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TransactionTestCase, override_settings
from django.test.client import BOUNDARY, MULTIPART_CONTENT, encode_multipart
from django.urls import include, path
from django.utils import timezone

from accounts import recovery
from accounts.models import BackupSnapshot, RecoveryPreview, StoredFile, User
from accounts.profile_quarantine import ProfilePhotoWorker, profile_photo_request
from accounts.recovery_quarantine import BackupWorker, backup_request, backup_status_view
from accounts.test_profile_quarantine import image_bytes
from hub.changelog_quarantine import ComparisonWorker, comparison_request
from hub.models import Account, Changelog, QuarantinedUpload, QuarantineScanEvent, SqrSubmission
from hub.quarantine import Purpose, State, Verdict
from hub.quarantine_lifecycle import process_quarantine
from hub.quarantine_storage import IntakeUnavailable
from hub.services.sqr_exports import build_sqr_export_workbook
from hub.sqr_quarantine import SqrImportWorker, sqr_import_request, sqr_status_view
from hub.test_changelog_quarantine import screenshot
from hub.test_quarantine_worker import SyntheticScanner


class DrillWorkers:
    """One lifecycle pass claims all purposes, not just the first worker's queue."""

    def __init__(self, clock, verdict):
        self.scanner = SyntheticScanner(verdict)
        self.workers = {
            purpose: worker(scanner=self.scanner, clock=clock) for purpose, worker in (
                (Purpose.PROFILE_PHOTO, ProfilePhotoWorker), (Purpose.CHANGELOG_IMAGE, ComparisonWorker),
                (Purpose.SQR_IMPORT, SqrImportWorker), (Purpose.BACKUP_UPLOAD, BackupWorker),
            )
        }

    def scan(self, receipt):
        return self.workers[receipt.purpose].scan(receipt)


class QuarantineReadinessTests(TransactionTestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.private, self.backups = base / 'private', base / 'backups'
        for folder in (self.private, self.backups):
            folder.mkdir(mode=0o700)
        self.enterContext(override_settings(QUARANTINE_ROOT=self.private, QUARANTINE_RECOVERY_ROOT=self.backups,
                                            MEDIA_ROOT=base / 'media'))
        self.owner = User.objects.create_user(username='drill', role=User.Roles.ADMIN, must_change_password=False)
        self.owner.profile_photo.save('old.png', ContentFile(image_bytes('blue')))
        self.old_photo = self.owner.profile_photo.name
        self.client.force_login(self.owner)
        Account.objects.create(name='Archived')
        Account.objects.update(created_at=timezone.now().replace(microsecond=0))
        backup = recovery.canonical(recovery.build_payload())
        Account.objects.update(name='Current')
        self.entry = Changelog.objects.create(title='Release', previous_version='1', new_version='2',
            summary='Update', before_text='Before', after_text='After', before_image='old-a.png', after_image='old-b.png')
        row = SqrSubmission.objects.create(engineer=self.owner, pm_esg_reviewer=self.owner,
            customer_name='Existing', project_title='Original', project_details='Implementation')
        row.customer_name = 'Replacement'
        workbook = build_sqr_export_workbook([row], 'sqr')[1].getvalue()
        self.bodies = {
            '/photo/': self.multipart(profile_photo=('photo.png', image_bytes())),
            '/pair/': self.multipart(before_image=('before.png', screenshot('red')),
                                     after_image=('after.png', screenshot('green'))),
            '/sqr/': self.multipart(import_file=('input.xlsx', workbook)),
            '/backup/': self.multipart(backup_file=('input.json', backup)),
        }
        self.now = timezone.now()
        self.outage = DrillWorkers(self.clock, Verdict.UNAVAILABLE)
        with (
            self.routes(self.outage),
            patch('hub.raster.inspect_image', side_effect=AssertionError('intake decode')),
            patch('hub.changelog_forms.inspect_image', side_effect=AssertionError('intake decode')),
            patch('zipfile.ZipFile.__init__', side_effect=AssertionError('intake workbook')),
            patch.object(recovery, 'read_upload', side_effect=AssertionError('intake preview')),
        ):
            photo = self.submit('/photo/')
            pair = self.submit('/pair/')
            sqr = self.submit('/sqr/')
            uploaded = self.submit('/backup/')
        self.photo = QuarantinedUpload.objects.get(pk=photo['submission_id']).receipt()
        self.pair = [QuarantinedUpload.objects.get(pk=pair[key]).receipt() for key in ('before_id', 'after_id')]
        self.sqr_url = f"/sqr/{sqr['submission_id']}/"
        self.preview_url = f"/backup/{uploaded['submission_id']}/"
        self.confirm = {'action': 'resume', 'confirm_overwrite': '1'}
        self.now = timezone.now()

    def clock(self):
        return self.now

    @staticmethod
    def multipart(**files):
        return encode_multipart(BOUNDARY, {k: SimpleUploadedFile(*v) for k, v in files.items()})

    def routes(self, dispatch=None):
        urls = ModuleType('drill_urls')
        urls.urlpatterns = []
        if dispatch:
            urls.urlpatterns = [
                path('photo/', profile_photo_request), path('pair/', comparison_request, {'pk': self.entry.pk}),
                path('sqr/', sqr_import_request), path('backup/', backup_request),
                path('sqr/<uuid:submission_id>/', sqr_status_view(dispatch.workers[Purpose.SQR_IMPORT])),
                path('backup/<uuid:submission_id>/', backup_status_view(dispatch.workers[Purpose.BACKUP_UPLOAD])),
                path('', include('request_hub.urls')),
            ]
        return override_settings(ROOT_URLCONF=urls)

    def submit(self, url, expected=202):
        response = self.client.put(url, self.bodies[url], content_type=MULTIPART_CONTENT)
        self.assertEqual(response.status_code, expected)
        if expected == 202:
            return response.json()

    def process(self, dispatch=None):
        return process_quarantine(apply=True, worker=dispatch, clock=self.clock)

    def unchanged(self):
        self.owner.refresh_from_db()
        self.entry.refresh_from_db()
        self.assertEqual(self.owner.profile_photo.name, self.old_photo)
        self.assertEqual(StoredFile.objects.count(), 1)
        self.assertEqual((self.entry.before_image.name, self.entry.after_image.name), ('old-a.png', 'old-b.png'))
        self.assertEqual(SqrSubmission.objects.get().customer_name, 'Existing')
        self.assertEqual(Account.objects.get().name, 'Current')
        self.assertFalse(RecoveryPreview.objects.exists())
        self.assertFalse(BackupSnapshot.objects.exists())

    def pause_and_reconcile(self):
        ledger = list(QuarantinedUpload.objects.order_by('pk').values())
        with self.routes():
            for url in self.bodies:
                self.submit(url, 404)
            self.assertEqual(self.client.post(self.sqr_url, self.confirm).status_code, 404)
            self.assertEqual(self.client.post(self.preview_url, {'action': 'resume'}).status_code, 404)
            report = self.process()
            self.assertEqual((report['attempted'], report['removed'], report['cleanup_failed']), (0, 0, 0))
            self.assertEqual(list(QuarantinedUpload.objects.order_by('pk').values()), ledger)
            self.assertEqual(len(list(self.private.iterdir())), 4)
            self.assertEqual(len(list(self.backups.iterdir())), 1)
            self.unchanged()

    def test_outage_pause_restart_and_authorized_completion(self):
        with (
            patch('hub.raster.inspect_image', side_effect=AssertionError('early decode')),
            patch('hub.changelog_forms.inspect_image', side_effect=AssertionError('early decode')),
            patch('zipfile.ZipFile.__init__', side_effect=AssertionError('early workbook')),
            patch.object(recovery, 'read_upload', side_effect=AssertionError('early preview')),
        ):
            report = self.process(self.outage)
            self.assertEqual((report['pending'], report['attempted']), (5, 5))
            self.assertEqual(len(self.outage.scanner.scanned), 5)
            with self.routes(self.outage):
                self.assertEqual(self.client.post(self.sqr_url, self.confirm).status_code, 409)
                self.assertEqual(self.client.post(self.preview_url, {'action': 'resume'}).status_code, 409)
                self.now += timedelta(minutes=15)
                self.assertContains(self.client.get(self.sqr_url), 'Scan delayed')
                self.assertContains(self.client.get(self.preview_url), 'Scan delayed')
            self.assertTrue(process_quarantine(clock=self.clock)['alert'])
            self.pause_and_reconcile()
            fresh = DrillWorkers(self.clock, Verdict.COMPLETE_CLEAN)
            self.assertEqual(self.process(fresh)['attempted'], 5)
            self.assertEqual(QuarantinedUpload.objects.filter(state=State.CLEARED_FOR_VALIDATION, attempts=2).count(), 5)
            self.unchanged()

        with self.routes(fresh):
            self.assertEqual(self.client.post(self.sqr_url, {'action': 'resume'}).status_code, 400)
            self.assertTemplateUsed(self.client.post(self.preview_url, {'action': 'resume'}), 'accounts/restore_preview.html')
            self.assertEqual(self.client.post(self.sqr_url, self.confirm).status_code, 200)
            self.assertEqual(self.client.post(self.sqr_url, self.confirm).status_code, 409)
            self.assertEqual(self.client.post(self.preview_url, {'action': 'resume'}).status_code, 409)
        self.assertEqual(SqrSubmission.objects.get().customer_name, 'Replacement')
        self.assertEqual(Account.objects.get().name, 'Current')
        self.assertFalse(BackupSnapshot.objects.exists())
        # Consumed files still occupy two of the five slots until verified cleanup.
        photos = fresh.workers[Purpose.PROFILE_PHOTO]
        with self.assertRaises(IntakeUnavailable):
            photos.normalize(self.photo)
        self.assertFalse(photos.publish(self.photo))
        self.assertEqual(self.process()['removed'], 2)
        self.assertEqual(RecoveryPreview.objects.count(), 1)
        self.assertTrue(photos.normalize(self.photo))
        self.assertFalse(photos.publish(self.photo))
        self.assertEqual(self.process(fresh)['attempted'], 1)
        self.assertTrue(photos.publish(self.photo))
        self.owner.refresh_from_db()
        self.assertNotEqual(self.owner.profile_photo.name, self.old_photo)
        pairs = fresh.workers[Purpose.CHANGELOG_IMAGE]
        self.assertTrue(pairs.validate(self.pair[0]))
        self.assertFalse(pairs.publish(self.pair[0]))
        self.assertTrue(pairs.validate(self.pair[1]))
        self.assertTrue(pairs.publish(self.pair[1]))
        self.entry.refresh_from_db()
        self.assertNotEqual(self.entry.before_image.name, 'old-a.png')
        self.assertNotEqual(self.entry.after_image.name, 'old-b.png')
        self.assertEqual(self.process()['removed'], 4)
        self.assertEqual(QuarantinedUpload.objects.filter(state=State.CONSUMED, removed_at__isnull=False).count(), 6)
        self.assertFalse(list(self.private.iterdir()) or list(self.backups.iterdir()))

    def test_pause_after_clearance_rechecks_authority_before_use(self):
        self.assertEqual(self.process(DrillWorkers(self.clock, Verdict.COMPLETE_CLEAN))['attempted'], 5)
        self.pause_and_reconcile()
        User.objects.filter(pk=self.owner.pk).update(is_active=False)
        fresh = DrillWorkers(self.clock, Verdict.COMPLETE_CLEAN)
        self.assertFalse(fresh.workers[Purpose.PROFILE_PHOTO].normalize(self.photo))
        self.assertFalse(fresh.workers[Purpose.CHANGELOG_IMAGE].validate(self.pair[0]))
        with self.routes(fresh):
            self.assertEqual(self.client.post(self.sqr_url, self.confirm).status_code, 404)
            self.assertEqual(self.client.post(self.preview_url, {'action': 'resume'}).status_code, 404)
        self.unchanged()

    def test_exhaustion_expiry_and_cleanup_do_not_replay_after_restart(self):
        for _ in range(28):
            self.assertEqual(self.process(self.outage)['attempted'], 5)
            self.now = QuarantinedUpload.objects.latest('next_attempt_at').next_attempt_at
        fresh = DrillWorkers(self.clock, Verdict.COMPLETE_CLEAN)
        report = self.process(fresh)
        self.assertEqual((report['attempted'], report['exhausted'], report['alert']), (0, 5, True))
        self.pause_and_reconcile()
        self.now = QuarantinedUpload.objects.latest('expires_at').expires_at
        with self.routes():
            self.assertEqual(self.process()['removed'], 5)
        self.assertFalse(QuarantinedUpload.objects.exists())
        self.assertFalse(list(self.private.iterdir()) or list(self.backups.iterdir()))
        self.assertEqual(self.process(fresh)['attempted'], 0)
        self.assertFalse(fresh.scan(self.photo))
        self.assertFalse(fresh.scanner.scanned)
        self.unchanged()
        self.assertEqual(QuarantineScanEvent.objects.count(), 140)
        self.now += timedelta(days=30)
        self.assertEqual(self.process()['events_pruned'], 140)

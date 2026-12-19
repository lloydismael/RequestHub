from datetime import timedelta
from io import BytesIO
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
from PIL import Image

from accounts.models import StoredFile, User
from hub.changelog_quarantine import ComparisonWorker, comparison_request
from hub.models import Changelog, QuarantinedUpload
from hub.quarantine import State, Verdict
from hub.quarantine_lifecycle import process_quarantine
from hub.test_quarantine_worker import SyntheticScanner
from hub.views.quarantine import upload_status_view


def screenshot(color):
    data = BytesIO()
    Image.new('RGB', (90, 60), color).save(data, format='PNG')
    return data.getvalue()


class ComparisonFixture(TransactionTestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root, recovery = base / 'private', base / 'recovery'
        for directory in (self.root, recovery):
            directory.mkdir(mode=0o700)
        self.owner = User.objects.create_user(username='editor', role=User.Roles.ADMIN)
        self.entry = Changelog.objects.create(title='Comparison', previous_version='1', new_version='2',
                                              summary='Summary', before_text='Old', after_text='New')
        self.now = timezone.now()
        self.scanner = SyntheticScanner()
        self.worker = ComparisonWorker(scanner=self.scanner, clock=lambda: self.now)
        urls = ModuleType('isolated_comparison_urls')
        urls.urlpatterns = [
            path('pair/<int:pk>/', comparison_request, name='pair'),
            path('pair/<int:pk>/<int:commit_index>/<int:pair_index>/', comparison_request, name='pair'),
            path('status/<uuid:submission_id>/', upload_status_view(worker=self.worker, handlers={}), name='status'),
            path('', include('request_hub.urls')),
        ]
        self.enterContext(override_settings(ROOT_URLCONF=urls, MEDIA_ROOT=base / 'media',
                                            QUARANTINE_ROOT=self.root, QUARANTINE_RECOVERY_ROOT=recovery))
        self.client.force_login(self.owner)

    def put(self, *, client=None, after=None, **slot):
        body = encode_multipart(BOUNDARY, {
            'after_image': SimpleUploadedFile('private.png', after or screenshot('green')),
            'before_image': SimpleUploadedFile('another.png', screenshot('blue')),
        })
        url = reverse('pair', kwargs={'pk': self.entry.pk, **slot})
        return (client or self.client).put(url, body, content_type=MULTIPART_CONTENT)

    def submit(self, **kwargs):
        response = self.put(**kwargs)
        self.assertEqual(response.status_code, 202)
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(set(response.json()), {'before_id', 'after_id', 'status'})
        self.assertEqual(response.json()['status'], 'pending')
        return tuple(QuarantinedUpload.objects.get(pk=response.json()[key]) for key in ('before_id', 'after_id'))

    def ready(self, *rows):
        for row in rows:
            self.assertTrue(self.worker.scan(row.receipt()))
            self.assertTrue(self.worker.validate(row.receipt()))


class ComparisonTests(ComparisonFixture):
    def test_non_admin_missing_csrf_or_missing_descriptions_cannot_stage(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        self.assertEqual(self.put(client=client).status_code, 403)
        other = Client()
        other.force_login(User.objects.create_user(username='other', role=User.Roles.PM_ESG))
        self.assertEqual(self.put(client=other).status_code, 403)
        self.entry.after_text = ''
        self.entry.save()
        self.assertEqual(self.put().status_code, 400)
        self.assertFalse(QuarantinedUpload.objects.exists())
        self.assertFalse(list(self.root.iterdir()))

    def test_delayed_member_keeps_old_pair_until_restart_then_swaps_once(self):
        self.entry.before_image, self.entry.after_image = 'changelogs/old-a.png', 'changelogs/old-b.png'
        self.entry.is_published = True
        self.entry.save()
        with patch('PIL.Image.open', side_effect=AssertionError('premature decoding')):
            before, after = self.submit()
            self.scanner.verdict = Verdict.TIMEOUT
            self.assertFalse(self.worker.scan(after.receipt()))
            self.assertFalse(self.worker.validate(after.receipt()))
        self.scanner.verdict = Verdict.COMPLETE_CLEAN
        self.ready(before)
        self.assertFalse(self.worker.publish(before.receipt()))
        self.assertFalse(self.worker.consume(before.receipt(), self.fail))
        self.entry.refresh_from_db()
        self.assertEqual((self.entry.before_image.name, self.entry.after_image.name),
                         ('changelogs/old-a.png', 'changelogs/old-b.png'))
        self.assertFalse(StoredFile.objects.exists())
        status = reverse('status', args=[after.pk])
        self.assertContains(self.client.get(status), 'Pending scan')
        other = Client()
        other.force_login(User.objects.create_user(username='editor2', role=User.Roles.ADMIN))
        self.assertEqual(other.get(status).status_code, 404)
        self.worker = ComparisonWorker(scanner=self.scanner)
        self.ready(after)
        self.assertTrue(self.worker.publish(after.receipt()))
        self.assertFalse(self.worker.publish(before.receipt()))
        self.entry.refresh_from_db()
        self.assertTrue(self.entry.is_published)
        for field, color in ((self.entry.before_image, 'blue'), (self.entry.after_image, 'green')):
            self.assertTrue(field.name.startswith('changelogs/'))
            self.assertEqual(bytes(StoredFile.objects.get(name=field.name).data), screenshot(color))
        self.assertEqual(QuarantinedUpload.objects.filter(state=State.CONSUMED).count(), 2)
        self.assertEqual(process_quarantine(apply=True)['removed'], 2)
        self.assertContains(self.client.get(status), 'Completed')
        self.assertEqual(other.get(status).status_code, 404)
        self.assertEqual(StoredFile.objects.count(), 2)

    def test_notifications_keep_draft_private_and_show_both_images_after_publication(self):
        reader = Client()
        reader.force_login(User.objects.create_user(username='reader', role=User.Roles.ENGINEER,
                                                   email='reader@example.test', phone_number='09123456789',
                                                   profile_completed=True, profile_photo='profile_photos/reader.jpg'))
        url = reverse('hub:notifications') + '?tab=changelogs'
        self.entry.title = 'Comparison awaiting publication'
        self.entry.save()
        rows = self.submit()
        self.ready(rows[0])
        self.assertNotContains(reader.get(url), self.entry.title)
        self.ready(rows[1])
        self.assertTrue(self.worker.publish(rows[1].receipt()))
        self.entry.refresh_from_db()
        self.assertNotContains(reader.get(url), self.entry.title)
        self.entry.is_published = True
        self.entry.save()
        feed = reader.get(url)
        self.assertContains(feed, self.entry.title)
        self.assertContains(feed, self.entry.before_image.url)
        self.assertContains(feed, self.entry.after_image.url)

    def test_detection_cancels_partner_and_releases_both_reservations(self):
        before, after = self.submit()
        self.ready(before)
        self.scanner.verdict = Verdict.DETECTED
        self.assertTrue(self.worker.scan(after.receipt()))
        self.assertFalse(self.worker.publish(before.receipt()))
        self.assertCountEqual(QuarantinedUpload.objects.values_list('state', flat=True),
                              [State.REJECTED, State.CANCELLED])
        self.assertEqual(process_quarantine(apply=True)['removed'], 2)
        self.assertFalse(StoredFile.objects.exists())

    def test_invalid_post_scan_image_stops_both_members(self):
        before, after = self.submit(after=b'\x89PNG\r\n\x1a\nnot-an-image')
        self.ready(after)
        self.assertFalse(self.worker.scan(before.receipt()))
        self.assertEqual(process_quarantine(apply=True)['removed'], 2)
        self.assertFalse(StoredFile.objects.exists())

    def test_superseding_pair_cancels_old_work_without_mixing_members(self):
        old = self.submit()
        self.ready(old[0])
        current = self.submit()
        self.assertFalse(self.worker.scan(old[1].receipt()))
        self.ready(current[1])
        self.assertFalse(self.worker.publish(current[1].receipt()))
        self.assertFalse(self.worker.publish(old[0].receipt()))
        self.assertEqual(process_quarantine(apply=True)['removed'], 2)
        self.ready(current[0])
        self.assertTrue(self.worker.publish(current[0].receipt()))
        self.entry.refresh_from_db()
        self.assertFalse(self.entry.is_published)

    def test_role_revocation_during_scan_cancels_pair(self):
        before, _ = self.submit()
        self.scanner.during_scan = lambda: User.objects.filter(pk=self.owner.pk).update(role=User.Roles.ENGINEER)
        self.assertFalse(self.worker.scan(before.receipt()))
        self.assertEqual(QuarantinedUpload.objects.filter(state=State.CANCELLED).count(), 2)
        self.assertFalse(StoredFile.objects.exists())

    def test_expired_first_member_prevents_swap(self):
        rows = self.submit()
        self.ready(*rows)
        self.now = min(row.expires_at for row in rows) + timedelta(microseconds=1)
        self.assertFalse(self.worker.publish(rows[1].receipt()))
        self.assertFalse(StoredFile.objects.exists())

    def test_changed_partner_bytes_block_both_writes(self):
        rows = self.submit()
        self.ready(*rows)
        after = rows[1]
        path = self.root / f'{after.pk.hex}-{after.version.hex}'
        data = path.read_bytes()
        path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        self.assertFalse(self.worker.publish(rows[0].receipt()))
        self.assertFalse(StoredFile.objects.exists())
        self.assertCountEqual(QuarantinedUpload.objects.values_list('state', flat=True),
                              [State.CANCELLED, State.REVIEW_REQUIRED])

    def test_release_edit_during_intake_releases_both_files(self):
        from hub.quarantine_storage import _PrivateHandler

        complete = _PrivateHandler.file_complete

        def edit(handler, size):
            complete(handler, size)
            Changelog.objects.filter(pk=self.entry.pk).update(before_text='Changed')

        with patch.object(_PrivateHandler, 'file_complete', edit):
            self.assertEqual(self.put().status_code, 503)
        self.assertFalse(QuarantinedUpload.objects.exists())
        self.assertFalse(list(self.root.iterdir()))

    def test_target_deletion_prevents_publication(self):
        rows = self.submit()
        self.ready(*rows)
        self.entry.delete()
        self.assertFalse(self.worker.publish(rows[0].receipt()))
        self.assertEqual(process_quarantine(apply=True)['removed'], 2)

    def test_callback_failure_rolls_back_both_files_and_consumption(self):
        rows = self.submit()
        self.ready(*rows)
        with patch.object(Changelog, 'save', side_effect=DatabaseError('write failed')):
            with self.assertRaises(DatabaseError):
                self.worker.publish(rows[0].receipt())
        self.assertFalse(StoredFile.objects.exists())
        self.assertEqual(QuarantinedUpload.objects.filter(state=State.READY).count(), 2)
        self.assertTrue(self.worker.publish(rows[0].receipt()))

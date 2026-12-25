from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
from unittest.mock import patch

from django.contrib import admin
from django.contrib.auth.models import Permission
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError
from django.test import Client, TransactionTestCase, override_settings
from django.test.client import BOUNDARY, MULTIPART_CONTENT, encode_multipart
from django.urls import include, path, reverse
from django.utils import timezone

from hub.models import QuarantinedUpload
from hub.quarantine import State, Verdict
from hub.quarantine_lifecycle import process_quarantine
from hub.raster import convert, inspect_image
from hub.raster_fixtures import png
from hub.test_quarantine_worker import SyntheticScanner
from hub.views.quarantine import upload_status_view

from . import test_avatar_crop
from .admin import QuarantinedUserAdmin
from .admin_site import RequestHubAdminSite
from .forms import ProfileForm, UserManagementForm
from .models import ProfilePhotoRevision, StoredFile, User
from .profile_quarantine import ProfilePhotoWorker, profile_photo_request


def image_bytes(color='green'):
    return png(900, 600, color)


class PhotoFixture(TransactionTestCase):
    photo_admin = None

    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        base = Path(tmp).resolve()
        self.root, recovery = base / 'regular', base / 'backups'
        for root in (self.root, recovery):
            root.mkdir(mode=0o700)
        self.owner = User.objects.create_user(username='photo-owner', role=User.Roles.ENGINEER,
                                              email='photo@example.test', phone_number='09123456789')
        self.now = timezone.now()
        self.scanner = SyntheticScanner()
        self.worker = ProfilePhotoWorker(scanner=self.scanner, clock=lambda: self.now, photo_admin=self.photo_admin)
        urls = ModuleType('isolated_profile_photo_urls')
        urls.urlpatterns = []
        if self.photo_admin:
            urls.urlpatterns.append(path('staff/', self.photo_admin.admin_site.urls))
        urls.urlpatterns += [
            path('photo/', profile_photo_request, name='photo'),
            path('check/<uuid:submission_id>/', upload_status_view(worker=self.worker, handlers={}), name='check'),
            path('', include('request_hub.urls')),
        ]
        self.enterContext(override_settings(ROOT_URLCONF=urls, QUARANTINE_ROOT=self.root,
                                            QUARANTINE_RECOVERY_ROOT=recovery, MEDIA_ROOT=base / 'media'))
        self.client.force_login(self.owner)
        self.url = reverse('photo')

    def old_photo(self):
        self.owner.profile_photo.save('old.png', ContentFile(image_bytes('blue')))
        self.owner.mark_profile_complete()
        return self.owner.profile_photo.name

    def put(self, data=None, *, client=None, fields=None, **headers):
        body = encode_multipart(BOUNDARY, {
            'profile_photo': SimpleUploadedFile('private.png', data or image_bytes()), **(fields or {}),
        })
        return (client or self.client).put(self.url, body, content_type=MULTIPART_CONTENT, **headers)

    def submit(self, data=None):
        response = self.put(data)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(set(response.json()), {'submission_id', 'status'})
        self.assertEqual(response.json()['status'], 'pending')
        self.assertIn('no-store', response['Cache-Control'])
        return QuarantinedUpload.objects.get(pk=response.json()['submission_id'])

    def normalize(self, row):
        self.assertTrue(self.worker.scan(row.receipt()))
        self.assertTrue(self.worker.normalize(row.receipt()))
        return row.derived_output


class ProfileQuarantineTests(PhotoFixture):
    def test_csrf_is_checked_before_intake_and_no_combined_posts_are_accepted(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        self.assertEqual(self.put(client=client).status_code, 403)
        self.assertEqual(client.delete(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url).status_code, 405)
        self.assertEqual(self.put(fields={'first_name': 'not allowed'}).status_code, 400)
        self.assertEqual(self.put(client=Client()).status_code, 403)
        self.assertFalse(QuarantinedUpload.objects.exists())
        self.assertFalse(list(self.root.iterdir()))
        page = client.get(reverse('accounts:update'))
        self.assertEqual(self.put(client=client, HTTP_X_CSRFTOKEN=str(page.context['csrf_token'])).status_code, 202)

    def test_outage_replacement_and_scanned_output_only(self):
        old = self.old_photo()
        old_url = self.owner.profile_photo_url
        with patch('hub.raster.inspect_image', side_effect=AssertionError('premature decode')):
            first = self.submit(image_bytes('red'))
            self.scanner.verdict = Verdict.UNAVAILABLE
            self.assertFalse(self.worker.scan(first.receipt()))
            self.assertFalse(self.worker.normalize(first.receipt()))
            row = self.submit()
            self.assertFalse(self.worker.scan(first.receipt()))
            self.scanner.verdict = Verdict.COMPLETE_CLEAN
            self.assertTrue(self.worker.scan(row.receipt()))
        first.refresh_from_db()
        self.assertEqual(first.state, State.CANCELLED)
        self.assertTrue(self.worker.normalize(row.receipt()))
        output = row.derived_output
        self.assertFalse(self.worker.publish(row.receipt()))
        self.assertContains(self.client.get(reverse('check', args=[row.pk])), 'Pending scan')
        self.owner.refresh_from_db()
        self.assertFalse(self.owner.must_complete_profile())
        self.assertEqual(self.owner.profile_photo.name, old)
        self.assertEqual(StoredFile.objects.count(), 1)
        self.assertEqual(self.client.get(old_url).status_code, 200)
        self.assertTrue(self.worker.scan(output.receipt()))
        self.assertFalse(self.worker.publish(output.receipt()))
        self.assertTrue(self.worker.publish(row.receipt()))
        self.assertFalse(self.worker.publish(row.receipt()))
        self.owner.refresh_from_db()
        self.assertNotEqual(self.owner.profile_photo.name, old)
        media = StoredFile.objects.get()
        self.assertEqual(media.content_type, 'image/jpeg')
        self.assertNotIn('private', media.original_name)
        self.assertEqual(bytes(media.data), self.scanner.scanned[-1])
        result = inspect_image(bytes(media.data))
        self.assertEqual((result.format, result.size), ('JPEG', (512, 512)))
        colorspace = convert(result.data, 'JPEG:-', '-format', '%[colorspace]', 'info:-')
        self.assertIn(colorspace, (b'sRGB', b'RGB'))
        self.assertContains(self.client.get(reverse('check', args=[row.pk])), 'Completed')
        process_quarantine(apply=True, clock=lambda: self.now)
        self.assertFalse(list(self.root.iterdir()))
        self.assertEqual(self.client.get(self.owner.profile_photo_url).content, bytes(media.data))

    def test_placeholder_and_completion_wait_for_clearance(self):
        row = self.submit()
        output = self.normalize(row)
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.profile_photo_url, '')
        self.assertFalse(self.owner.profile_completed)
        self.assertTrue(self.owner.must_complete_profile())
        self.assertFalse(StoredFile.objects.exists())
        self.worker.scan(output.receipt())
        self.assertTrue(self.worker.publish(row.receipt()))
        self.owner.refresh_from_db()
        self.assertFalse(self.owner.must_complete_profile())

    def test_bad_image_and_pixel_limit_preserve_previous_photo(self):
        old = self.old_photo()
        large = test_avatar_crop.ProfilePhotoNormalizationTests().upload_with_dimensions(4001, 4000).read()
        for data in [b'\x89PNG\r\n\x1a\ninvalid', large]:
            row = self.submit(data)
            self.worker.scan(row.receipt())
            self.worker.normalize(row.receipt())
            row.refresh_from_db()
            self.assertEqual(row.state, State.REJECTED)
            self.assertFalse(self.worker.publish(row.receipt()))
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.profile_photo.name, old)
        self.assertEqual(StoredFile.objects.count(), 1)

    def test_detected_output_never_replaces_photo(self):
        old = self.old_photo()
        row = self.submit()
        output = self.normalize(row)
        self.scanner.verdict = Verdict.DETECTED
        self.worker.scan(output.receipt())
        self.assertFalse(self.worker.publish(row.receipt()))
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.profile_photo.name, old)
        self.assertEqual(StoredFile.objects.count(), 1)

    def test_removal_cancels_both_members_and_blocks_late_completion(self):
        self.old_photo()
        row = self.submit()
        output = self.normalize(row)
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        self.assertFalse(self.worker.scan(output.receipt()))
        self.assertFalse(self.worker.publish(row.receipt()))
        self.assertEqual(QuarantinedUpload.objects.filter(state=State.CANCELLED).count(), 2)
        self.assertFalse(StoredFile.objects.exists())
        self.owner.refresh_from_db()
        self.assertFalse(self.owner.profile_photo)
        self.assertTrue(self.owner.must_complete_profile())

    def test_profile_changes_during_validation_and_permission_loss_block_publication(self):
        row = self.submit()
        output = self.normalize(row)
        self.worker.scan(output.receipt())
        newer = self.old_photo()
        self.assertFalse(self.worker.publish(row.receipt()))
        row = self.submit()
        output = self.normalize(row)
        self.worker.scan(output.receipt())
        User.objects.filter(pk=self.owner.pk).update(is_active=False)
        self.assertFalse(self.worker.publish(row.receipt()))
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.profile_photo.name, newer)

    def test_unrelated_profile_edits_never_reencode_or_overwrite_a_newer_avatar(self):
        old = self.old_photo()
        row = self.submit()
        url = reverse('accounts:update')
        version = self.client.get(url).context['form'].initial['_form_version']
        fields = {'first_name': 'New', 'banner_gradient': 'default', '_form_version': version}
        with patch('hub.raster.inspect_image', side_effect=AssertionError('old avatar must not be decoded')):
            self.assertEqual(self.client.post(url, fields).status_code, 302)
        self.owner.refresh_from_db()
        self.assertEqual((self.owner.first_name, self.owner.profile_photo.name), ('New', old))
        stale = ProfileForm(data={**fields, 'first_name': 'Another'}, instance=self.owner)
        self.assertTrue(stale.is_valid(), stale.errors)
        output = self.normalize(row)
        self.worker.scan(output.receipt())
        self.assertTrue(self.worker.publish(row.receipt()))
        stale.save()
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.first_name, 'Another')
        self.assertNotEqual(self.owner.profile_photo.name, old)
        self.assertEqual(self.owner.profile_photo.name, StoredFile.objects.get().name)

    def test_new_submission_while_output_scan_is_in_flight_blocks_old_publication(self):
        row = self.submit()
        output = self.normalize(row)
        replacements = []
        self.scanner.during_scan = lambda: replacements.append(self.submit(image_bytes('red')))
        self.assertFalse(self.worker.scan(output.receipt()))
        self.scanner.during_scan = None
        self.assertFalse(self.worker.publish(row.receipt()))
        self.assertEqual(QuarantinedUpload.objects.filter(state=State.CANCELLED).count(), 2)
        self.assertFalse(StoredFile.objects.exists())
        self.assertTrue(self.worker.scan(replacements[0].receipt()))

    def test_unrecognized_revision_does_not_enter_the_scanner(self):
        row = self.submit()
        row.target_revision = 'unrecognized'
        row.save(update_fields=['target_revision'])
        self.assertFalse(self.worker.scan(row.receipt()))
        self.assertFalse(self.scanner.scanned)

    def test_existing_profile_form_keeps_explicit_upload_and_removal_behavior(self):
        url = reverse('accounts:update')
        for action in [{'profile_photo': SimpleUploadedFile('avatar.png', image_bytes())}, {'delete_photo': '1'}]:
            version = self.client.get(url).context['form'].initial['_form_version']
            response = self.client.post(url, {'_form_version': version, 'banner_gradient': 'default', **action})
            self.assertEqual(response.status_code, 302)
            self.owner.refresh_from_db()
            self.assertEqual(bool(self.owner.profile_photo), 'profile_photo' in action)
            self.assertEqual(StoredFile.objects.exists(), 'profile_photo' in action)
        self.assertFalse(QuarantinedUpload.objects.exists())

    def test_failed_registration_does_not_supersede_previous_request(self):
        row = self.submit()
        with patch.object(ProfilePhotoRevision, 'save', side_effect=DatabaseError):
            self.assertEqual(self.put().status_code, 503)
        self.assertEqual(QuarantinedUpload.objects.get().pk, row.pk)
        self.assertEqual(len(list(self.root.iterdir())), 1)
        self.assertTrue(self.worker.scan(row.receipt()))

    def test_failed_swap_rolls_back_media_and_consumption(self):
        old = self.old_photo()
        row = self.submit()
        output = self.normalize(row)
        self.worker.scan(output.receipt())
        with patch.object(User, 'save', side_effect=DatabaseError), self.assertRaises(DatabaseError):
            self.worker.publish(row.receipt())
        self.assertEqual(StoredFile.objects.get().name, old)
        self.assertTrue(self.worker.publish(row.receipt()))


class AdminPhotoTests(PhotoFixture):
    def setUp(self):
        site = RequestHubAdminSite(name='photo_tests')
        site.register(User, QuarantinedUserAdmin)
        self.photo_admin = site.get_model_admin(User)
        super().setUp()
        self.actor = User.objects.create_user(username='staff-editor', is_staff=True, role=User.Roles.ENGINEER)
        self.change = Permission.objects.get(content_type__app_label='accounts', codename='change_user')
        self.actor.user_permissions.add(self.change)
        self.client.force_login(self.actor)
        self.url = reverse('photo_tests:accounts_user_photo', args=[self.owner.pk])
        self.edit = reverse('photo_tests:accounts_user_change', args=[self.owner.pk])

    def test_only_submitter_sees_status_and_target_receives_the_approved_jpeg(self):
        row = self.submit()
        self.assertEqual(row.owner_id, self.actor.pk)
        status = reverse('check', args=[row.pk])
        self.assertContains(self.client.get(status), 'Pending scan')
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(status).status_code, 404)
        output = self.normalize(row)
        self.assertFalse(self.worker.publish(row.receipt()))
        self.worker.scan(output.receipt())
        self.assertTrue(self.worker.publish(row.receipt()))
        self.assertFalse(self.worker.publish(row.receipt()))
        self.owner.refresh_from_db()
        self.actor.refresh_from_db()
        self.assertFalse(self.actor.profile_photo)
        self.assertFalse(self.owner.profile_completed)
        self.assertEqual(self.owner.profile_photo.name, StoredFile.objects.get().name)
        self.assertEqual(bytes(StoredFile.objects.get().data), self.scanner.scanned[-1])

    def test_staff_and_change_permission_and_csrf_required_before_intake_or_removal(self):
        old = self.old_photo()
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.actor)
        self.assertEqual(self.put(client=strict).status_code, 403)
        self.assertEqual(strict.delete(self.url).status_code, 403)
        self.actor.user_permissions.clear()
        self.assertIn(self.put().status_code, (403, 404))
        self.assertIn(self.client.delete(self.url).status_code, (403, 404))
        self.actor.user_permissions.add(self.change)
        User.objects.filter(pk=self.actor.pk).update(is_staff=False, role=User.Roles.ADMIN)
        self.assertEqual(self.put().status_code, 302)
        self.assertEqual(self.client.delete(self.url).status_code, 302)
        self.assertFalse(QuarantinedUpload.objects.exists())
        self.assertEqual(StoredFile.objects.get().name, old)
        self.assertFalse(list(self.root.iterdir()))

    def test_csrf_header_and_fresh_permission_at_registration(self):
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.actor)
        token = str(strict.get(self.edit).context['csrf_token'])
        headers = {'HTTP_X_CSRFTOKEN': token}
        self.assertEqual(self.put(client=strict, **headers).status_code, 202)
        pending = QuarantinedUpload.objects.get()
        old_revision = ProfilePhotoRevision.objects.get().revision

        def revoke_before_registration(*args):
            self.actor.user_permissions.clear()

        with patch('hub.quarantine_storage.os.fsync', side_effect=revoke_before_registration):
            self.assertEqual(self.put(client=strict, **headers).status_code, 403)
        self.assertEqual(ProfilePhotoRevision.objects.get().revision, old_revision)
        self.assertEqual(QuarantinedUpload.objects.get().pk, pending.pk)
        self.assertEqual(len(list(self.root.iterdir())), 1)
        self.actor.user_permissions.add(self.change)
        self.assertEqual(strict.delete(self.url, **headers).status_code, 204)
        pending.refresh_from_db()
        self.assertEqual(pending.state, State.CANCELLED)

    def test_admin_work_is_not_cancelled_by_a_self_service_only_worker(self):
        row = self.submit()
        unconfigured = ProfilePhotoWorker(scanner=self.scanner)
        self.assertFalse(unconfigured.scan(row.receipt()))
        self.assertFalse(self.scanner.scanned)
        self.assertTrue(self.worker.scan(row.receipt()))

    def test_revoked_editor_cannot_use_a_ready_replacement(self):
        old = self.old_photo()
        row = self.submit()
        output = self.normalize(row)
        self.worker.scan(output.receipt())
        self.actor.user_permissions.remove(self.change)
        self.assertEqual(self.client.get(reverse('check', args=[row.pk])).status_code, 404)
        self.assertFalse(self.worker.publish(row.receipt()))
        self.assertEqual(QuarantinedUpload.objects.filter(state=State.CANCELLED).count(), 2)
        self.assertEqual(StoredFile.objects.get().name, old)

    def test_admin_editing_self_cannot_fall_back_to_self_service_after_revocation(self):
        self.url = reverse('photo_tests:accounts_user_photo', args=[self.actor.pk])
        row = self.submit()
        User.objects.filter(pk=self.actor.pk).update(is_staff=False)
        self.assertFalse(self.worker.scan(row.receipt()))
        self.assertFalse(self.scanner.scanned)
        row.refresh_from_db()
        self.assertEqual(row.state, State.CANCELLED)

    def test_permission_loss_while_scanning_and_deleted_target_fail_closed(self):
        row = self.submit()
        self.scanner.during_scan = lambda: self.actor.user_permissions.clear()
        self.assertFalse(self.worker.scan(row.receipt()))
        self.actor.user_permissions.add(self.change)
        self.scanner.during_scan = None
        other = self.submit()
        self.owner.delete()
        self.assertFalse(self.worker.scan(other.receipt()))
        self.assertEqual(len(self.scanner.scanned), 1)
        self.assertFalse(StoredFile.objects.exists())

    def test_admin_clear_supersedes_pending_pair_and_preserves_account_fields(self):
        initial_files = set(StoredFile.objects.values_list('name', flat=True))
        self.old_photo()
        row = self.submit()
        output = self.normalize(row)
        self.assertEqual(self.client.delete(self.url).status_code, 204)
        self.assertFalse(self.worker.scan(output.receipt()))
        self.assertFalse(self.worker.publish(row.receipt()))
        self.owner.refresh_from_db()
        self.assertTrue(self.owner.profile_completed)
        self.assertTrue(self.owner.must_complete_profile())
        self.assertFalse(self.owner.profile_photo)
        self.assertSetEqual(set(StoredFile.objects.values_list('name', flat=True)), initial_files)
        self.assertEqual(QuarantinedUpload.objects.filter(state=State.CANCELLED).count(), 2)

    def test_self_service_and_admin_replacements_share_one_revision(self):
        first = self.submit()
        output = self.normalize(first)
        staff_url = self.url
        self.client.force_login(self.owner)
        self.url = reverse('photo')
        second = self.submit(image_bytes('blue'))
        self.assertFalse(self.worker.scan(output.receipt()))
        self.client.force_login(self.actor)
        self.url = staff_url
        final = self.submit(image_bytes('red'))
        self.assertFalse(self.worker.scan(second.receipt()))
        self.assertEqual(QuarantinedUpload.objects.filter(state=State.CANCELLED).count(), 3)
        self.assertTrue(self.worker.scan(final.receipt()))

    def test_isolated_admin_form_edits_non_photo_fields_without_accepting_inline_images(self):
        old = self.old_photo()
        row = self.submit()
        page = self.client.get(self.edit)
        self.assertNotContains(page, 'name="profile_photo"')
        self.assertNotIsInstance(admin.site.get_model_admin(User), QuarantinedUserAdmin)
        data = {'username': self.owner.username, 'first_name': 'Updated', 'role': self.owner.role,
                'date_joined_0': '2026-01-01', 'date_joined_1': '12:00:00', 'is_active': 'on',
                'profile_completed': 'on', 'profile_photo-clear': 'on',
                'profile_photo': SimpleUploadedFile('inline.png', image_bytes('red'))}
        with patch('hub.raster.inspect_image', side_effect=AssertionError('unexpected inline decoding')):
            response = self.client.post(self.edit, data)
        self.assertEqual(response.status_code, 302)
        self.owner.refresh_from_db()
        self.assertEqual((self.owner.first_name, self.owner.profile_photo.name), ('Updated', old))
        self.assertTrue(self.worker.scan(row.receipt()))

    def test_management_form_still_saves_explicit_password_change_and_reset_requirement(self):
        old = self.old_photo()
        replacement = 'Synthetic-Account-Change-806!'
        form = UserManagementForm(data={
            'username': self.owner.username, 'role': self.owner.role, 'first_name': 'Updated',
            'password1': replacement, 'password2': replacement,
        }, instance=self.owner, _form_editor_skip=True)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.owner.refresh_from_db()
        self.assertEqual((self.owner.first_name, self.owner.profile_photo.name), ('Updated', old))
        self.assertTrue(self.owner.check_password(replacement))
        self.assertTrue(self.owner.must_change_password)

    def test_stale_account_editors_do_not_overwrite_a_worker_swap(self):
        self.old_photo()
        row = self.submit()
        stale = User.objects.get(pk=self.owner.pk)
        form = UserManagementForm(data={'username': stale.username, 'first_name': 'Manager', 'role': stale.role},
                                  instance=stale, _form_editor_skip=True)
        self.assertTrue(form.is_valid(), form.errors)
        page = self.client.get(self.edit)
        admin_form = page.context['adminform'].form
        output = self.normalize(row)
        self.worker.scan(output.receipt())
        self.assertTrue(self.worker.publish(row.receipt()))
        approved = StoredFile.objects.get().name
        form.save()
        self.owner.refresh_from_db()
        self.assertEqual((self.owner.first_name, self.owner.profile_photo.name), ('Manager', approved))
        admin_form.instance.first_name = 'Editor'
        self.photo_admin.save_model(page.wsgi_request, admin_form.instance, admin_form, change=True)
        self.owner.refresh_from_db()
        self.assertEqual((self.owner.first_name, self.owner.profile_photo.name), ('Editor', approved))

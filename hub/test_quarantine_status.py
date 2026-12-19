from datetime import timedelta
from types import ModuleType
from uuid import uuid4

from django.conf import settings
from django.test import Client, override_settings
from django.urls import include, path, reverse

from accounts.models import User
from hub.models import QuarantinedUpload
from hub.quarantine import Purpose, State, Verdict
from hub.quarantine_lifecycle import process_quarantine
from hub.test_quarantine_worker import WorkerFixture
from hub.views.quarantine import upload_status_view


class UploadStatusTests(WorkerFixture):
    def setUp(self):
        super().setUp()
        User.objects.filter(pk=self.owner.pk).update(must_change_password=False)
        self.other = User.objects.create_user(username='other', role=User.Roles.ADMIN, must_change_password=False)
        self.resumed = []
        self.handlers = {
            Purpose.SQR_IMPORT: lambda receipt, data: self.resumed.append(('workbook', receipt, data)),
            Purpose.BACKUP_UPLOAD: lambda receipt, data: self.resumed.append(('preview', receipt, data)),
        }
        urls = ModuleType('isolated_upload_urls')
        urls.urlpatterns = [
            path('checks/<uuid:submission_id>/', upload_status_view(worker=self.worker, handlers=self.handlers),
                 name='upload-status'),
            path('', include('request_hub.urls')),
        ]
        self.enterContext(override_settings(ROOT_URLCONF=urls))
        self.client.force_login(self.owner)

    def url(self, receipt=None):
        return reverse('upload-status', args=[(receipt or self.receipt).content.submission_id])

    def ready_book(self):
        receipt = self.upload('budget.xlsx', b'PK\x03\x04private', Purpose.SQR_IMPORT)
        self.assertTrue(self.worker.scan(receipt))
        self.assertTrue(self.worker.validate(receipt, lambda _: True))
        return receipt

    def test_other_admin_anonymous_and_inactive_owner_get_same_response_as_unknown(self):
        receipt = self.ready_book()
        unknown = self.client.get(reverse('upload-status', args=[uuid4()]))
        self.assertEqual(unknown.status_code, 404)
        self.assertIn('no-store', unknown['Cache-Control'])
        self.client.force_login(self.other)
        # Both accounts have operation permission; only the submitter owns this receipt.
        self.worker.authorize = lambda *_: True
        for user in (self.other, None, self.owner):
            if user is None:
                self.client.logout()
            elif user == self.owner:
                self.client.force_login(user)
                User.objects.filter(pk=user.pk).update(is_active=False)
            for request in (self.client.get, self.client.post):
                response = request(self.url(receipt), {'action': 'resume'})
                self.assertEqual((response.status_code, response.content), (404, unknown.content))
        self.assertEqual(self.row(receipt).state, State.READY)
        self.assertEqual(self.resumed, [])

    def test_receiving_and_derivative_ids_are_not_receipts(self):
        self.worker.scan(self.receipt)
        self.worker.validate(self.receipt, lambda _: self.output)
        output = self.row().derived_output
        self.assertEqual(self.client.get(self.url(output.receipt())).status_code, 404)
        QuarantinedUpload.objects.filter(pk=output.pk).update(source=None, state=output.RECEIVING, sha256='')
        self.assertEqual(self.client.get(self.url(output.receipt())).status_code, 404)

    def test_status_is_read_only_private_and_shows_delay_and_exhaustion(self):
        self.scanner.verdict = Verdict.TIMEOUT
        self.worker.scan(self.receipt)
        row = self.row()
        response = self.client.get(self.url())
        self.assertContains(response, 'Pending scan')
        self.assertContains(response, 'Check again')
        self.assertIn('no-store', response['Cache-Control'])
        for text in ('input.jpg', 'synthetic', self.scanner.policy, 'timeout', self.path.name, str(self.root),
                     row.sha256, row.version.hex, 'src=', 'href=', 'method="post"'):
            self.assertNotContains(response, text)
        self.now = row.created_at + timedelta(minutes=settings.QUARANTINE_ALERT_MINUTES)
        self.assertContains(self.client.get(self.url()), 'Scan delayed')
        QuarantinedUpload.objects.filter(pk=row.pk).update(attempts=settings.QUARANTINE_MAX_ATTEMPTS)
        self.assertContains(self.client.get(self.url()), 'Contact support')
        self.assertEqual(self.client.post(self.url(), {'action': 'resume'}).status_code, 409)
        self.assertEqual(self.row().state, State.PENDING)
        self.assertEqual(self.scanner.scanned, [self.data])

    def test_image_waits_for_validation_and_its_own_output_scan_and_never_has_resume(self):
        self.worker.scan(self.receipt)
        self.assertContains(self.client.get(self.url()), 'Checking file')
        self.worker.validate(self.receipt, lambda _: self.output)
        self.assertContains(self.client.get(self.url()), 'Pending scan')
        output = self.row().derived_output
        self.worker.scan(output.receipt())
        response = self.client.get(self.url())
        self.assertContains(response, 'Image checks complete')
        self.assertNotContains(response, 'method="post"')
        self.assertEqual(self.client.post(self.url(), {'action': 'resume'}).status_code, 409)
        output.delete()
        self.assertContains(self.client.get(self.url()), 'Checking file')

    def test_rejection_after_cleanup_then_expiry_and_removal(self):
        self.scanner.verdict = Verdict.DETECTED
        self.worker.scan(self.receipt)
        process_quarantine(apply=True, clock=lambda: self.now)
        self.assertFalse(self.path.exists())
        response = self.client.get(self.url())
        self.assertContains(response, 'Rejected')
        self.assertContains(response, 'Submit a different file')
        self.assertNotContains(response, 'detected')
        self.now = self.receipt.expires_at
        self.assertContains(self.client.get(self.url()), 'Expired')
        process_quarantine(apply=True, clock=lambda: self.now)
        self.assertEqual(self.client.get(self.url()).status_code, 404)

    def test_review_cancellation_and_inconsistent_clearance_never_offer_resume(self):
        receipt = self.ready_book()
        for state, verdict, label in [(State.REVIEW_REQUIRED, '', 'Under review'),
                                      (State.CANCELLED, '', 'Cancelled'), (State.READY, '', 'Unavailable')]:
            QuarantinedUpload.objects.filter(pk=receipt.content.submission_id).update(state=state, verdict=verdict)
            self.assertContains(self.client.get(self.url(receipt)), label)
            self.assertEqual(self.client.post(self.url(receipt), {'action': 'resume'}).status_code, 409)
        self.assertFalse(self.resumed)

    def test_rechecks_authority_and_revision_after_ready_page(self):
        receipt = self.ready_book()
        self.assertContains(self.client.get(self.url(receipt)), 'Ready to continue')
        self.revision = '2'
        for request in (self.client.get, self.client.post):
            self.assertEqual(request(self.url(receipt), {'action': 'resume'}).status_code, 404)
        self.revision = '1'
        self.worker.authorize = lambda owner, purpose, target, revision: purpose != Purpose.SQR_IMPORT
        self.assertEqual(self.client.post(self.url(receipt), {'action': 'resume'}).status_code, 404)
        self.assertFalse(self.resumed)

    def test_expiry_during_permission_check_blocks_resume_without_maintenance(self):
        receipt = self.ready_book()

        def slow_check(*args):
            self.now = receipt.expires_at
            return True

        self.worker.authorize = slow_check
        response = self.client.post(self.url(receipt), {'action': 'resume'})
        self.assertContains(response, 'Expired', status_code=409)
        self.assertFalse(self.resumed)

    def test_csrf_protected_explicit_resume_routes_by_stored_purpose_once(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        receipt = self.ready_book()
        url = self.url(receipt)
        response = client.get(url)
        self.assertContains(response, 'Resume import')
        self.assertNotContains(response, 'budget.xlsx')
        self.assertNotIn(b'PK\x03\x04private', response.content)
        self.assertEqual(client.post(url, {'action': 'resume'}).status_code, 403)
        token = str(response.context['csrf_token'])
        self.assertEqual(client.post(url, {'csrfmiddlewaretoken': token}).status_code, 400)
        self.assertFalse(self.resumed)
        post = {'csrfmiddlewaretoken': token, 'action': 'resume', 'purpose': 'backup_upload'}
        self.assertContains(client.post(url, post), 'Completed')
        self.assertEqual(client.post(url, post).status_code, 409)
        self.assertEqual(self.resumed, [('workbook', receipt, b'PK\x03\x04private')])
        self.assertEqual(self.row(receipt).state, State.CONSUMED)

    def test_worker_rechecks_changed_target_under_lock_before_applying(self):
        receipt = self.ready_book()
        self.assertContains(self.client.get(self.url(receipt)), 'Resume import')

        def authorize_then_replace(*args):
            allowed = self.authorize(*args)
            self.revision = '2'
            return allowed

        self.worker.authorize = authorize_then_replace
        response = self.client.post(self.url(receipt), {'action': 'resume'})
        self.assertContains(response, 'Upload status changed', status_code=409)
        self.assertEqual(self.row(receipt).state, State.CANCELLED)
        self.assertFalse(self.resumed)

    def test_storage_outage_keeps_receipt_ready_and_resume_retryable(self):
        receipt = self.ready_book()
        with override_settings(QUARANTINE_ROOT=''):
            response = self.client.post(self.url(receipt), {'action': 'resume'})
        self.assertContains(response, 'Check again', status_code=503)
        self.assertNotContains(response, str(self.root), status_code=503)
        self.assertEqual(self.row(receipt).state, State.READY)
        self.assertFalse(self.resumed)
        self.assertContains(self.client.post(self.url(receipt), {'action': 'resume'}), 'Completed')

    def test_changed_output_binding_cannot_signal_image_completion(self):
        receipt = self.upload('change.jpg', self.data, Purpose.CHANGELOG_IMAGE)
        self.worker.scan(receipt)
        self.worker.validate(receipt, lambda _: self.output)
        output = self.row(receipt).derived_output
        self.worker.scan(output.receipt())
        QuarantinedUpload.objects.filter(pk=output.pk).update(target_revision='other')
        response = self.client.get(self.url(receipt))
        self.assertContains(response, 'Unavailable')
        self.assertNotContains(response, 'Image checks complete')
        self.assertNotContains(response, str(output.pk))

    def test_backup_only_continues_to_trusted_preview_handler(self):
        data = b'{"private":true}'
        receipt = self.upload('private.json', data, Purpose.BACKUP_UPLOAD)
        self.worker.scan(receipt)
        self.assertEqual(self.client.post(self.url(receipt), {'action': 'resume'}).status_code, 409)
        self.worker.validate(receipt, lambda _: True)
        response = self.client.get(self.url(receipt))
        self.assertContains(response, 'Continue to preview')
        self.assertNotContains(response, 'private.json')
        self.assertFalse(self.resumed)
        self.assertContains(self.client.post(self.url(receipt), {'action': 'resume'}), 'Completed')
        self.assertEqual(self.resumed, [('preview', receipt, data)])

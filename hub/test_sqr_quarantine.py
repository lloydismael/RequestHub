from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
from unittest.mock import patch
from zipfile import ZipFile

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError
from django.test import Client, TransactionTestCase, override_settings
from django.test.client import BOUNDARY, MULTIPART_CONTENT, encode_multipart
from django.urls import include, path, reverse
from django.utils import timezone
from openpyxl import Workbook

from accounts.models import User
from hub.models import QuarantinedUpload, SqrSubmission
from hub.quarantine import State, Verdict
from hub.quarantine_lifecycle import process_quarantine
from hub.services.sqr_exports import build_sqr_export_workbook
from hub.services.sqr_import import SqrWorkbookImport
from hub.sqr_quarantine import SqrImportWorker, sqr_import_request, sqr_status_view
from hub.test_quarantine_worker import SyntheticScanner


def workbook(*rows, extra_sheet=False):
    book = Workbook()
    for row in rows:
        book.active.append(row)
    if extra_sheet:
        book.create_sheet().append(['More data'])
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


class SqrQuarantineTests(TransactionTestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root, backups = base / 'private', base / 'backups'
        for folder in (self.root, backups):
            folder.mkdir(mode=0o700)
        self.actor = User.objects.create_user(username='sqr-owner', role=User.Roles.ADMIN)
        self.old = SqrSubmission.objects.create(engineer=self.actor, pm_esg_reviewer=self.actor,
            customer_name='Existing', project_title='Original', project_details='Implementation')
        self.now = timezone.now()
        self.scanner = SyntheticScanner()
        self.worker = SqrImportWorker(scanner=self.scanner, clock=lambda: self.now)
        urls = ModuleType('isolated_sqr_quarantine_urls')
        urls.urlpatterns = [
            path('intake/', sqr_import_request, name='intake'),
            path('check/<uuid:submission_id>/', sqr_status_view(self.worker), name='check'),
            path('', include('request_hub.urls')),
        ]
        self.enterContext(override_settings(ROOT_URLCONF=urls, QUARANTINE_ROOT=self.root,
                                            QUARANTINE_RECOVERY_ROOT=backups, MEDIA_ROOT=base / 'media'))
        self.client.force_login(self.actor)
        self.old.customer_name = 'Replacement'
        self.data = build_sqr_export_workbook([self.old], 'sqr')[1].getvalue()
        self.confirm = {'action': 'resume', 'confirm_overwrite': '1'}

    def put(self, data=None, *, client=None, **headers):
        body = encode_multipart(BOUNDARY, {'import_file': SimpleUploadedFile('private.xlsx', data or self.data)})
        return (client or self.client).put(reverse('intake'), body, content_type=MULTIPART_CONTENT, **headers)

    def submit(self, data=None):
        response = self.put(data)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(set(response.json()), {'submission_id', 'status'})
        self.assertEqual(response.json()['status'], 'pending')
        self.assertIn('no-store', response['Cache-Control'])
        row = QuarantinedUpload.objects.get(pk=response.json()['submission_id'])
        self.url = reverse('check', args=[row.pk])
        return row

    def cleared(self, data=None):
        row = self.submit(data)
        self.assertTrue(self.worker.scan(row.receipt()))
        return row

    def unchanged(self):
        self.assertEqual(list(SqrSubmission.objects.values_list('pk', 'customer_name')), [(self.old.pk, 'Existing')])

    def test_outage_restart_explicit_overwrite_and_single_use(self):
        with patch('zipfile.ZipFile.__init__', side_effect=AssertionError('premature archive access')):
            row = self.submit()
            self.scanner.verdict = Verdict.UNAVAILABLE
            self.assertFalse(self.worker.scan(row.receipt()))
            self.assertContains(self.client.get(self.url), 'Pending scan')
            self.assertEqual(self.client.post(self.url, self.confirm).status_code, 409)
            restarted = SqrImportWorker(scanner=SyntheticScanner())
            self.assertTrue(restarted.scan(row.receipt()))
            page = self.client.get(self.url)
            self.assertContains(page, 'Replace all SQRs')
            self.assertNotContains(page, 'private.xlsx')
            for value in (None, '0', ['1', '1']):
                post = {'action': 'resume'}
                if value is not None:
                    post['confirm_overwrite'] = value
                self.assertEqual(self.client.post(self.url, post).status_code, 400)
            self.unchanged()
        response = self.client.post(self.url, self.confirm)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['result'], {'created': 1, 'updated': 0})
        imported = SqrSubmission.objects.get()
        self.assertEqual(imported.customer_name, 'Replacement')
        self.assertNotEqual(imported.pk, self.old.pk)
        self.assertEqual(self.client.post(self.url, self.confirm).status_code, 409)
        self.assertEqual(SqrSubmission.objects.get().pk, imported.pk)
        self.assertEqual(process_quarantine(apply=True)['removed'], 1)
        self.assertContains(self.client.get(self.url), 'Completed')

    def test_csrf_and_original_owner_required_for_both_requests(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.actor)
        self.assertEqual(self.put(client=client).status_code, 403)
        self.assertFalse(QuarantinedUpload.objects.exists())
        page = client.get(reverse('accounts:update'))
        response = self.put(client=client, HTTP_X_CSRFTOKEN=str(page.context['csrf_token']))
        row = QuarantinedUpload.objects.get(pk=response.json()['submission_id'])
        self.worker.scan(row.receipt())
        url = reverse('check', args=[row.pk])
        self.assertEqual(client.post(url, self.confirm).status_code, 403)
        self.client.force_login(User.objects.create_user(username='second', role=User.Roles.ADMIN))
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url, self.confirm).status_code, 404)
        self.unchanged()
        token = str(client.get(url).context['csrf_token'])
        self.assertEqual(client.post(url, dict(self.confirm, csrfmiddlewaretoken=token)).status_code, 200)

    def test_detected_or_expired_work_never_opens_workbook(self):
        self.scanner.verdict = Verdict.DETECTED
        self.cleared()
        with patch('openpyxl.load_workbook', side_effect=AssertionError('unexpected parse')):
            self.assertContains(self.client.get(self.url), 'Rejected')
            self.assertEqual(self.client.post(self.url, self.confirm).status_code, 409)
            self.scanner.verdict = Verdict.COMPLETE_CLEAN
            row = self.cleared()
            self.now = row.expires_at
            self.assertEqual(self.client.post(self.url, self.confirm).status_code, 409)
        self.unchanged()

    def test_role_and_protected_table_policy_are_current(self):
        self.cleared()
        User.objects.filter(pk=self.actor.pk).update(role=User.Roles.PM_ESG)
        self.assertEqual(self.put().status_code, 403)
        self.assertEqual(self.client.post(self.url, self.confirm).status_code, 404)
        User.objects.filter(pk=self.actor.pk).update(role=User.Roles.ADMIN)
        SqrSubmission.objects.update(status=SqrSubmission.Status.APPROVED)
        self.assertEqual(self.put().status_code, 403)
        self.assertEqual(self.client.post(self.url, self.confirm).status_code, 404)
        self.unchanged()
        User.objects.filter(pk=self.actor.pk).update(is_superuser=True)
        self.cleared()
        self.assertEqual(self.client.post(self.url, self.confirm).status_code, 200)

    def test_change_while_parsing_cancels_replacement_even_without_timestamp_update(self):
        row = self.cleared()
        original = SqrWorkbookImport._prepare_row_payload

        def edit(importer, **kwargs):
            SqrSubmission.objects.filter(pk=self.old.pk).update(customer_name='New edit')
            return original(importer, **kwargs)

        with patch.object(SqrWorkbookImport, '_prepare_row_payload', edit):
            self.assertEqual(self.client.post(self.url, self.confirm).status_code, 409)
        self.assertEqual(SqrSubmission.objects.get(pk=self.old.pk).customer_name, 'New edit')
        row.refresh_from_db()
        self.assertEqual(row.state, State.CANCELLED)

    def test_revoked_during_parse_or_expiry_during_parse_stops_writes(self):
        original = SqrWorkbookImport._prepare_row_payload
        for revoke in (False, True):
            row = self.cleared()

            def change(importer, **kwargs):
                if revoke:
                    User.objects.filter(pk=self.actor.pk).update(is_active=False)
                else:
                    self.now = row.expires_at
                return original(importer, **kwargs)

            with patch.object(SqrWorkbookImport, '_prepare_row_payload', change):
                self.assertEqual(self.client.post(self.url, self.confirm).status_code, 409)
            self.unchanged()
            self.now = timezone.now()

    def test_invalid_rows_template_and_corrupt_archive_rejected_privately(self):
        headers = SqrWorkbookImport.EXPECTED_HEADERS
        bad = [None] * len(headers)
        bad[1] = 'private-value'
        for data in (b'PK\x03\x04invalid', workbook(['Unrelated', 'File']), workbook(headers),
                     workbook(headers, bad), workbook(['wrong', 'SQR ID', 'Account Name'], [1, 2, 3])):
            row = self.cleared(data)
            response = self.client.post(self.url, self.confirm)
            self.assertEqual(response.status_code, 400)
            self.assertNotIn(b'private-value', response.content)
            self.assertNotIn(b'private.xlsx', response.content)
            row.refresh_from_db()
            self.assertEqual(row.state, State.REJECTED)
            self.assertEqual(process_quarantine(apply=True)['removed'], 1)
            self.unchanged()

    def test_limits_checked_before_loading_including_other_worksheets(self):
        rows = [SqrWorkbookImport.EXPECTED_HEADERS, [None, 'SQR-2026-0042', 'New']]
        data = workbook(*rows, extra_sheet=True)
        with ZipFile(BytesIO(data)) as archive:
            count = len(archive.infolist())
            size = sum(item.file_size for item in archive.infolist())
        width = len(rows[0])
        for setting, bound in [('MAX_ENTRIES', count - 1), ('MAX_EXPANDED', size - 1),
                               ('MAX_ROWS', 1), ('MAX_COLUMNS', width - 1), ('MAX_CELLS', width * 2)]:
            with self.subTest(limit=setting), patch('hub.services.sqr_workbook.' + setting, bound), \
                    patch('openpyxl.load_workbook', side_effect=AssertionError('loaded over limit')):
                self.cleared(data)
                self.assertEqual(self.client.post(self.url, self.confirm).status_code, 400)
                self.unchanged()
                process_quarantine(apply=True)

    def test_supported_legacy_headerless_and_named_layouts(self):
        legacy = SqrWorkbookImport.LEGACY_POSITIONAL_HEADERS
        for headers in (None, legacy, [h for h in legacy if h not in ('Remarks', 'Hold Reason')]):
            values = [None, 'SQR-2028-0021', 'Legacy', 'Example', 'Implementation']
            data = workbook(headers, values) if headers else workbook(values)
            self.cleared(data)
            self.assertEqual(self.client.post(self.url, self.confirm).status_code, 200)
            self.assertEqual(SqrSubmission.objects.get().customer_name, 'Legacy')

    def test_duplicate_ids_are_rejected_before_deletion(self):
        values = [None, 'SQR-2028-0021', 'Duplicate']
        row = self.cleared(workbook(SqrWorkbookImport.EXPECTED_HEADERS, values, values))
        with patch.object(SqrWorkbookImport, 'replace_rows', side_effect=AssertionError('unexpected replacement')):
            self.assertEqual(self.client.post(self.url, self.confirm).status_code, 400)
        row.refresh_from_db()
        self.assertEqual(row.state, State.REJECTED)
        self.unchanged()

    def test_expiry_during_replacement_rolls_back_the_import(self):
        row = self.cleared()
        original = SqrSubmission.save

        def delayed_save(submission, *args, **kwargs):
            original(submission, *args, **kwargs)
            self.now = row.expires_at

        with patch.object(SqrSubmission, 'save', delayed_save):
            self.assertEqual(self.client.post(self.url, self.confirm).status_code, 409)
        self.unchanged()
        self.assertContains(self.client.get(self.url), 'Expired')

    def test_changed_file_after_parsing_requires_review_and_preserves_table(self):
        row = self.cleared()
        original = SqrWorkbookImport._prepare_row_payload

        def changed(importer, **kwargs):
            path, = self.root.iterdir()
            path.write_bytes(self.data[:-1] + bytes([self.data[-1] ^ 1]))
            return original(importer, **kwargs)

        with patch.object(SqrWorkbookImport, '_prepare_row_payload', changed):
            self.assertEqual(self.client.post(self.url, self.confirm).status_code, 409)
        row.refresh_from_db()
        self.assertEqual(row.state, State.REVIEW_REQUIRED)
        self.unchanged()

    def test_overlapping_resume_can_only_replace_once(self):
        self.cleared()
        original = SqrWorkbookImport._prepare_row_payload
        nested = []

        def overlap(importer, **kwargs):
            if not nested:
                nested.append(True)
                response = self.client.post(self.url, self.confirm)
                self.assertEqual(response.status_code, 200)
                nested.append(SqrSubmission.objects.get().pk)
            return original(importer, **kwargs)

        with patch.object(SqrWorkbookImport, '_prepare_row_payload', overlap):
            self.assertEqual(self.client.post(self.url, self.confirm).status_code, 409)
        self.assertEqual(SqrSubmission.objects.get().pk, nested[-1])

    def test_invalid_numeric_amount_rejected_without_losing_old_rows(self):
        headers = SqrWorkbookImport.EXPECTED_HEADERS
        values = [None] * len(headers)
        values[1] = 'SQR-2028-0021'
        values[headers.index('SSE Man-hrs')] = '1e99'
        row = self.cleared(workbook(headers, values))
        self.assertEqual(self.client.post(self.url, self.confirm).status_code, 400)
        row.refresh_from_db()
        self.assertEqual(row.state, State.REJECTED)
        self.unchanged()

    def test_failed_write_rolls_back_deletion_and_allows_retry(self):
        row = self.cleared()
        with patch.object(SqrSubmission, 'save', side_effect=DatabaseError('private database failure')):
            response = self.client.post(self.url, self.confirm)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(b'private database failure', response.content)
        self.unchanged()
        row.refresh_from_db()
        self.assertEqual(row.state, State.CLEARED_FOR_VALIDATION)
        self.assertEqual(self.client.post(self.url, self.confirm).status_code, 200)

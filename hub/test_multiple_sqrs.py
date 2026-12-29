import io
import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from typing import Any
from unittest.mock import patch

from django.db import IntegrityError, close_old_connections, connection
from django.db.migrations.executor import MigrationExecutor
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from openpyxl import load_workbook

from accounts.models import User
from hub.forms import SqrSubmissionForm
from hub.models import (
    Account,
    Notification,
    Request,
    SqrProjectPerformance,
    SqrSubmission,
)
from hub.views import (
    RequestCollaborativeManageView,
    SqrEngineerUpdateView,
    SqrImportView,
    SqrListView,
    _make_sqr_edit_form,
)


class MultipleSqrFixtures:
    def setUp(self):
        super().setUp()
        self.engineer = User.objects.create_user(username="multi_sqr_engineer", role=User.Roles.ENGINEER)
        self.other = User.objects.create_user(username="multi_sqr_other", role=User.Roles.ENGINEER)
        self.pm = User.objects.create_user(username="multi_sqr_pm", role=User.Roles.PM_ESG)
        self.requestor = User.objects.create_user(username="multi_sqr_requestor", role=User.Roles.REQUESTOR)
        self.admin = User.objects.create_user(username="multi_sqr_admin", role=User.Roles.ADMIN)
        self.account = Account.objects.create(name="Multiple SQR Account")
        self.rq = Request.objects.create(
            requestor=self.requestor, account=self.account, account_manager="Contact",
            product_category="Azure", engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM, engineer=self.engineer,
        )
        self.payload = {
            "linked_request": str(self.rq.pk), "customer_name": self.account.name,
            "customer_company": "ESS", "customer_contact": "",
            "pm_esg_reviewer": str(self.pm.pk), "project_title": "Independent project",
            "project_details": "Deployment Only", "sse_manhrs": "20",
            "sqr_folder_link": "https://example.com/quotation",
        }

    def create_sqr(self, rq=None, engineer=None):
        return SqrSubmission.objects.create(
            linked_request=rq or self.rq, engineer=engineer or self.engineer,
            pm_esg_reviewer=self.pm, customer_name=self.account.name,
            customer_company="ESS", project_title="Independent project",
            project_details="Implementation", sse_manhrs=Decimal(20),
            sqr_folder_link="https://example.com/quotation",
        )


@override_settings(ACS_EMAIL_CONNECTION_STRING="", ACS_EMAIL_SENDER="")
class RequestServiceTests(MultipleSqrFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.engineer)
        self.url = reverse("hub:request-manage-collab", args=[self.rq.pk])

    def save_details(self, *, invalid=False, **changes):
        response = self.client.post(self.url, {
            "product_category": self.rq.product_category, "engagement_type": self.rq.engagement_type,
            "priority": self.rq.priority, "description": "Service lookup", "engineer": self.engineer.pk,
            **changes,
        })
        if invalid:
            self.assertEqual(response.status_code, 200)
            self.assertIn("reference_service_name", response.context["form"].errors)
        else:
            self.assertEqual(response.status_code, 302)
        self.rq.refresh_from_db()

    def test_individual_options_visibility_and_live_projection(self):
        first, second = self.create_sqr(), self.create_sqr()
        private = self.create_sqr(engineer=self.other)
        foreign = self.create_sqr()
        SqrSubmission.objects.filter(pk=second.pk).update(project_title=" Independent  PROJECT ", linked_request=None)
        SqrSubmission.objects.filter(pk=foreign.pk).update(customer_name="Other account", project_title="Unrelated")
        response = self.client.get(self.url)
        self.assertContains(response, 'name="reference_service_name"', count=1)
        self.assertNotContains(response, "Unrelated")
        self.assertNotContains(response, "service-hint")
        options = response.context["form"].service_options
        self.assertEqual([row["pk"] for row in options], [first.pk, second.pk])
        self.assertEqual(options[1]["name"], "Independent PROJECT")
        self.save_details(reference_service_name=first.project_title, service_choice=first.pk)
        self.assertEqual(self.rq.reference_service_name, "Independent project")
        self.assertTrue(self.rq.service_sources.get().is_primary)
        SqrSubmission.objects.filter(pk=first.pk).update(project_title="Renamed")
        later = self.create_sqr()
        SqrSubmission.objects.filter(pk=later.pk).update(linked_request=None)
        self.save_details(reference_service_name="Independent project")
        self.save_details()
        self.assertEqual(self.rq.reference_service_name, "Independent project")
        self.assertCountEqual(self.rq.service_sources.values_list("sqr_id", flat=True), [first.pk])
        second.refresh_from_db()
        self.assertIsNone(second.linked_request_id)
        response = self.client.get(self.url)
        self.assertEqual(response.context["service_reference"].name, "Renamed")
        self.assertContains(response, "Renamed")
        self.assertContains(response, f"?focus={first.pk}&amp;q={first.reference_code}")
        self.assertNotContains(response, f"?focus={later.pk}&amp;")
        self.assertNotContains(response, private.reference_code)
        self.client.force_login(self.requestor)
        self.assertNotContains(self.client.get(self.url), f"?focus={first.pk}&amp;")
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get(self.url), 'id="service-data"')
        self.assertEqual(self.client.post(self.url, {"reference_service_name": "Blocked"}).status_code, 403)

    def test_dialog_scope_order_and_confirmation(self):
        related = self.create_sqr()
        private = self.create_sqr(engineer=self.other)
        other = self.create_sqr()
        SqrSubmission.objects.filter(pk=other.pk).update(customer_name="Atlas", linked_request=None)

        def search(term):
            return self.client.get(self.url, {"service_search": term}).json()["options"]

        self.assertEqual([r["pk"] for r in search("")], [related.pk])
        matches = search("project")
        self.assertEqual([r["pk"] for r in matches], [related.pk, other.pk])
        self.assertTrue(matches[0]["same_account"])
        self.assertFalse(search("atlas")[0]["same_account"])
        self.assertEqual(search(other.reference_code.replace("-", ""))[0]["pk"], other.pk)
        for sqr, customer in [(private, self.account.name), (other, "Stale")]:
            self.save_details(invalid=True, reference_service_name=sqr.project_title, service_choice=sqr.pk,
                              service_confirmation=f"{sqr.pk}:{customer}")
        self.save_details(reference_service_name=other.project_title, service_choice=other.pk,
                          service_confirmation=f"{other.pk}:Atlas")
        self.assertEqual(self.rq.service_sources.get().sqr_id, other.pk)
        other.refresh_from_db()
        self.assertIsNone(other.linked_request_id)
        self.assertEqual(other.customer_name, "Atlas")
        for viewer in (self.other, self.requestor):
            self.client.force_login(viewer)
            self.assertEqual(self.client.get(self.url, {"service_search": ""}).status_code, 403)

    def test_service_visible_without_opening_editor(self):
        def overview():
            response = self.client.get(self.url)
            self.assertContains(response, '<dl class="rmf-overview">')
            return response.content.decode().split('<dl class="rmf-overview">', 1)[1].split('</dl>', 1)[0]

        self.create_sqr(engineer=self.other)
        empty = overview()
        self.assertIn('No SQRs listed for this account.', empty)
        self.assertIn('aria-controls="service-dialog"', empty)
        self.assertIn('Link to Existing SQR', empty)
        self.assertNotIn('Create SQR', empty)
        for viewer in (self.other, self.requestor):
            self.client.force_login(viewer)
            restricted = overview()
            self.assertIn('<span class="rmf-service-name">Not set</span>', restricted)
            self.assertNotIn('Link to Existing SQR', restricted)
            self.assertNotIn('data-service-open', restricted)
        self.client.force_login(self.engineer)
        self.create_sqr()
        self.assertIn('Link to Existing SQR', overview())
        Request.objects.filter(pk=self.rq.pk).update(reference_service_name="Cloud & Network")
        for viewer in (self.engineer, self.other):
            self.client.force_login(viewer)
            summary = overview()
            self.assertIn('<dt>Reference Service Name</dt>', summary)
            self.assertIn('<span class="rmf-service-name">Cloud &amp; Network</span>', summary)
            self.assertEqual('Change link' in summary, viewer == self.engineer)

        source = self.create_sqr()
        self.rq.service_sources.create(sqr=source, is_primary=True)
        self.assertNotIn(source.reference_code, overview())
        self.client.force_login(self.engineer)
        summary = overview()
        self.assertIn('<span class="rmf-service-name">Independent project</span>', summary)
        self.assertIn(f'?focus={source.pk}&amp;q={source.reference_code}', summary)
        self.assertIn('Live from SQR', summary)

    def test_only_explicit_reselection_links_later_matches(self):
        Request.objects.filter(pk=self.rq.pk).update(reference_service_name="Independent project")
        source = self.create_sqr()
        self.save_details(reference_service_name=source.project_title)
        self.assertFalse(self.rq.service_sources.exists())
        self.save_details(reference_service_name=source.project_title, service_choice=source.pk)
        self.assertEqual(self.rq.service_sources.get().sqr_id, source.pk)

    def test_duplicate_replacement_legacy_links_and_clear(self):
        from hub.models import ServiceName

        first, second = self.create_sqr(), self.create_sqr()
        self.save_details(reference_service_name=first.project_title, service_choice=first.pk)
        self.save_details(reference_service_name=second.project_title, service_choice=second.pk)
        self.assertEqual(self.rq.service_sources.get(is_primary=True).sqr_id, second.pk)
        self.assertCountEqual(self.rq.service_sources.values_list("sqr_id", flat=True), [first.pk, second.pk])
        self.rq.service_sources.filter(sqr=first).delete()
        self.rq.service_sources.create(sqr=first)
        self.save_details(reference_service_name=second.project_title)
        self.assertEqual(self.rq.service_sources.count(), 2)
        self.assertEqual(self.rq.service_sources.get(is_primary=True).sqr_id, second.pk)
        self.save_details(reference_service_name="", service_choice="unlink")
        self.assertFalse(self.rq.service_sources.exists())
        self.assertEqual(self.rq.reference_service_name, "")
        self.assertFalse(ServiceName.objects.exists())

    def test_live_projection_rename_empty_and_deleted_fallback(self):
        source = self.create_sqr()
        self.save_details(reference_service_name=source.project_title, service_choice=source.pk)
        SqrSubmission.objects.filter(pk=source.pk).update(project_title="  Renamed   Service  ")
        response = self.client.get(self.url)
        self.assertEqual(response.context["service_reference"].name, "Renamed Service")
        self.assertContains(response, "Renamed Service")
        self.assertContains(response, "Live from SQR")
        self.assertContains(response, f"?focus={source.pk}&amp;q={source.reference_code}")
        self.assertContains(response, 'data-service-linked="true"')
        self.assertContains(response, "Change linked SQR")
        self.assertContains(response, "Unlink")
        SqrSubmission.objects.filter(pk=source.pk).update(project_title="   ")
        response = self.client.get(self.url)
        self.assertEqual(response.context["service_reference"].state, "empty")
        self.assertContains(response, "SQR Service description is empty")
        self.assertContains(response, "Not set")
        SqrSubmission.objects.filter(pk=source.pk).delete()
        response = self.client.get(self.url)
        self.assertEqual(response.context["service_reference"].state, "saved")
        self.assertContains(response, "Independent project")
        self.assertNotContains(response, "Source SQR unavailable")

    def test_inaccessible_primary_falls_back_without_leaking_source(self):
        source = self.create_sqr(engineer=self.other)
        Request.objects.filter(pk=self.rq.pk).update(reference_service_name="Saved fallback")
        self.rq.service_sources.create(sqr=source, is_primary=True)
        response = self.client.get(self.url)
        self.assertEqual(response.context["service_reference"].state, "unavailable")
        self.assertContains(response, "Saved fallback")
        self.assertContains(response, "Source SQR unavailable")
        self.assertNotContains(response, source.reference_code)
        self.assertNotContains(response, f"?focus={source.pk}&amp;")
        self.client.force_login(self.requestor)
        response = self.client.get(self.url)
        self.assertEqual(response.context["service_reference"].state, "saved")
        self.assertContains(response, "Saved fallback")
        self.assertNotContains(response, "Source SQR unavailable")
        self.assertNotContains(response, source.reference_code)

    def test_hidden_primary_source_locks_reference_until_unlinked(self):
        source = self.create_sqr(engineer=self.other)
        Request.objects.filter(pk=self.rq.pk).update(reference_service_name="Saved fallback")
        self.rq.service_sources.create(sqr=source, is_primary=True)
        response = self.client.get(self.url)
        self.assertTrue(response.context["form"].is_linked)
        self.assertContains(response, 'data-service-linked="true"')
        self.assertContains(response, "Change linked SQR")
        self.save_details(invalid=True, reference_service_name="Edited fallback")
        self.assertEqual(self.rq.service_sources.get().sqr_id, source.pk)
        self.save_details(invalid=True, reference_service_name="", service_choice="edited")
        self.assertEqual(self.rq.service_sources.get().sqr_id, source.pk)
        self.save_details(reference_service_name="Saved fallback")
        self.assertEqual(self.rq.service_sources.get().sqr_id, source.pk)
        self.save_details(invalid=True, reference_service_name="", service_choice="unlink")
        self.assertEqual(self.rq.service_sources.get().sqr_id, source.pk)

    def test_read_only_viewer_sees_live_name_without_actions(self):
        source = self.create_sqr(engineer=self.other)
        self.rq.service_sources.create(sqr=source, is_primary=True)
        SqrSubmission.objects.filter(pk=source.pk).update(project_title="Live for viewers")
        self.client.force_login(self.other)
        response = self.client.get(self.url)
        self.assertEqual(response.context["service_reference"].name, "Live for viewers")
        self.assertContains(response, "Live for viewers")
        self.assertContains(response, "Live from SQR")
        self.assertNotContains(response, "data-service-open")
        self.assertNotContains(response, "data-service-unlink")

    def test_primary_replacement_keeps_secondary_links_and_unlink_clears(self):
        first, second = self.create_sqr(), self.create_sqr()
        self.save_details(reference_service_name=first.project_title, service_choice=first.pk)
        self.rq.service_sources.create(sqr=second)
        response = self.client.get(self.url)
        self.assertEqual(response.context["service_reference"].primary_source_id, first.pk)
        self.assertEqual([row["pk"] for row in response.context["service_reference"].secondary], [second.pk])
        self.assertContains(response, "Also linked:")
        self.assertContains(response, second.reference_code)
        self.save_details(reference_service_name=second.project_title, service_choice=second.pk)
        self.assertEqual(self.rq.service_sources.get(is_primary=True).sqr_id, second.pk)
        self.assertCountEqual(self.rq.service_sources.values_list("sqr_id", flat=True), [first.pk, second.pk])
        self.save_details(reference_service_name="", service_choice="unlink")
        self.assertFalse(self.rq.service_sources.exists())
        self.assertEqual(self.rq.reference_service_name, "")

    def test_primary_replacement_preserves_secondary_links(self):
        first, second, third = self.create_sqr(), self.create_sqr(), self.create_sqr()
        self.save_details(reference_service_name=first.project_title, service_choice=first.pk)
        self.rq.service_sources.create(sqr=second)
        self.save_details(reference_service_name=third.project_title, service_choice=third.pk)
        self.assertEqual(self.rq.service_sources.get(is_primary=True).sqr_id, third.pk)
        self.assertCountEqual(self.rq.service_sources.values_list("sqr_id", flat=True), [first.pk, second.pk, third.pk])

    def test_account_change_clears_linked_reference(self):
        from hub.forms import RequestAdminForm

        source = self.create_sqr()
        self.save_details(reference_service_name=source.project_title, service_choice=source.pk)
        new_account = Account.objects.create(name="New Account")
        form = RequestAdminForm(
            service_sqrs=SqrSubmission.objects.all(),
            data={
                "reference_service_name": source.project_title,
                "account_name": new_account.name,
                "request_date": "2026-08-01",
                "requestor": str(self.requestor.pk),
                "product_category": "Azure",
                "priority": Request.Priority.MEDIUM,
                "status": self.rq.status,
                "engineer": "",
                "backup_engineer": "",
                "due_date": "",
                "end_date": "",
                "description": self.rq.description,
            },
            instance=self.rq,
            allow_capacity_override=True,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.rq.refresh_from_db()
        self.assertEqual(self.rq.account_id, new_account.pk)
        self.assertFalse(self.rq.service_sources.exists())
        self.assertEqual(self.rq.reference_service_name, "")

    def test_choice_survives_an_unrelated_validation_error(self):
        source = self.create_sqr()
        response = self.client.post(self.url, {
            "reference_service_name": source.project_title, "service_choice": source.pk,
            "engagement_type": Request.Engagement.SUPPORT, "priority": "invalid",
            "engineer": self.engineer.pk, "product_category": self.rq.product_category,
            "description": "Service lookup",
        })
        self.assertIn("priority", response.context["form"].errors)
        self.assertNotIn("reference_service_name", response.context["form"].errors)
        self.assertContains(response, f'name="service_choice" value="{source.pk}"')
        self.assertFalse(self.rq.service_sources.exists())

    def test_invalid_choices_leave_saved_reference_intact(self):
        source, foreign = self.create_sqr(), self.create_sqr()
        private = self.create_sqr(engineer=self.other)
        SqrSubmission.objects.filter(pk=foreign.pk).update(customer_name="Other account")
        self.save_details(reference_service_name=source.project_title, service_choice=source.pk)
        for choice, title in [("", "Custom"), (source.pk, "Wrong title"), ("edited", source.project_title),
                              (foreign.pk, source.project_title), (private.pk, source.project_title),
                              ("missing", source.project_title), (999999, source.project_title)]:
            with self.subTest(choice=choice):
                self.save_details(invalid=True, reference_service_name=title, service_choice=choice)
                self.assertEqual(self.rq.service_sources.get().sqr_id, source.pk)
                self.assertEqual(self.rq.reference_service_name, source.project_title)


@override_settings(ACS_EMAIL_CONNECTION_STRING="", ACS_EMAIL_SENDER="")
class MultipleSqrTests(MultipleSqrFixtures, TestCase):
    def test_model_allows_shared_request_and_independent_lifecycles(self):
        first = self.create_sqr()
        second = self.create_sqr()
        self.assertNotEqual(first.reference_code, second.reference_code)
        self.assertEqual(second.sequence_number, first.sequence_number + 1)
        first.status = SqrSubmission.Status.APPROVED
        first.save()
        second.refresh_from_db()
        self.assertEqual(second.status, SqrSubmission.Status.FOR_PROCESSING)
        SqrProjectPerformance.objects.create(submission=first)
        SqrProjectPerformance.objects.create(submission=second)
        self.assertEqual(SqrProjectPerformance.objects.filter(submission__linked_request=self.rq).count(), 2)
        first.delete()
        self.assertTrue(SqrSubmission.objects.filter(pk=second.pk).exists())
        self.assertTrue(Request.objects.filter(pk=self.rq.pk).exists())

    @patch("hub.views._send_sqr_new_submission_email")
    def test_repeated_posts_keep_request_available_and_notify_per_sqr(self, send_email):
        self.client.force_login(self.engineer)
        for _ in range(3):
            response = self.client.post(reverse("hub:sqr"), self.payload)
            self.assertEqual(response.status_code, 302)
            response = self.client.get(reverse("hub:sqr"))
            self.assertIn(self.rq, response.context["sqr_form"].fields["linked_request"].queryset)
        sqrs = list(SqrSubmission.objects.filter(linked_request=self.rq))
        self.assertEqual(len(sqrs), 3)
        self.assertEqual(len({s.reference_code for s in sqrs}), 3)
        self.assertEqual(send_email.call_count, 3)
        self.assertEqual(Notification.objects.filter(recipient=self.pm, source="SQR · New Submission").count(), 3)

    def test_submission_notifies_unique_reviewer_and_admins_in_one_insert(self):
        User.objects.create_user(username="additional_sqr_admin", role=User.Roles.ADMIN)
        admin_ids = list(User.objects.filter(role=User.Roles.ADMIN).values_list("pk", flat=True))
        self.client.force_login(self.engineer)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.post(reverse("hub:sqr"), self.payload)
        self.assertEqual(response.status_code, 302)
        submission = SqrSubmission.objects.get(linked_request=self.rq)
        notifications = Notification.objects.filter(source="SQR · New Submission")
        self.assertCountEqual(notifications.values_list("recipient_id", flat=True), [self.pm.pk, *admin_ids])
        self.assertEqual(notifications.exclude(message__contains=submission.reference_code).count(), 0)
        inserts = [query for query in queries if f'INSERT INTO "{Notification._meta.db_table}"' in query['sql']]
        self.assertEqual(len(inserts), 1)

    def test_engineer_can_submit_training_scope_with_sse_hours(self):
        self.client.force_login(self.engineer)
        url = reverse("hub:sqr")
        page = self.client.get(url)
        scope_field = page.context["sqr_form"]["project_details"]
        self.assertIn('<option value="Training">Training</option>', str(scope_field))

        response = self.client.post(url, {**self.payload, "project_details": "Training"})

        self.assertRedirects(response, url, fetch_redirect_response=False)
        submission = SqrSubmission.objects.get(linked_request=self.rq)
        self.assertEqual(submission.project_details, "Training")
        self.assertEqual(submission.sse_manhrs, Decimal(20))
        self.assertIsNone(submission.managed_support_amount)

    def test_filing_requires_positive_sse_hours_for_applicable_scopes(self):
        self.client.force_login(self.engineer)
        url = reverse("hub:sqr")
        for scope in ("Deployment Only", "On-Call Services", "Deployment and Project Management", "Training"):
            for value in (None, "", "0", "-1"):
                with self.subTest(scope=scope, value=value):
                    payload = {**self.payload, "project_details": scope}
                    if value is None:
                        del payload["sse_manhrs"]
                    else:
                        payload["sse_manhrs"] = value
                    response = self.client.post(url, payload)
                    self.assertEqual(response.status_code, 200)
                    self.assertIn("sse_manhrs", response.context["sqr_form"].errors)
                    self.assertFalse(SqrSubmission.objects.exists())
        response = self.client.post(url, {**self.payload, "sse_manhrs": "1"})
        self.assertRedirects(response, url, fetch_redirect_response=False)
        self.assertEqual(SqrSubmission.objects.get().sse_manhrs, Decimal(1))

    def test_filing_allows_hidden_sse_hours_for_other_scopes(self):
        self.client.force_login(self.engineer)
        url = reverse("hub:sqr")
        for scope in ("Maintenance", "Project Management"):
            with self.subTest(scope=scope):
                response = self.client.post(url, {**self.payload, "project_details": scope, "sse_manhrs": ""})
                self.assertRedirects(response, url, fetch_redirect_response=False)
                self.assertIsNone(SqrSubmission.objects.latest("pk").sse_manhrs)

    def test_edit_still_accepts_blank_and_zero_sse_hours(self):
        submission = self.create_sqr()
        self.client.force_login(self.engineer)
        url = reverse("hub:sqr-edit", args=[submission.pk])
        for value, expected in (("", None), ("0", Decimal(0))):
            with self.subTest(value=value):
                response = self.client.post(url, {**self.payload, "sse_manhrs": value})
                self.assertRedirects(response, reverse("hub:sqr"), fetch_redirect_response=False)
                submission.refresh_from_db()
                self.assertEqual(submission.sse_manhrs, expected)

    def test_invalid_post_retains_reusable_request(self):
        self.create_sqr()
        self.client.force_login(self.engineer)
        response = self.client.post(reverse("hub:sqr"), {**self.payload, "project_title": ""})
        self.assertEqual(response.status_code, 200)
        self.assertIn("project_title", response.context["sqr_form"].errors)
        self.assertIn(self.rq, response.context["sqr_form"].fields["linked_request"].queryset)
        self.assertEqual(SqrSubmission.objects.filter(linked_request=self.rq).count(), 1)

    def test_other_and_backup_engineer_cannot_create_for_request(self):
        self.rq.backup_engineer = self.other
        self.rq.save()
        self.client.force_login(self.other)
        response = self.client.post(reverse("hub:sqr"), self.payload)
        self.assertEqual(response.status_code, 200)
        self.assertIn("linked_request", response.context["sqr_form"].errors)
        self.assertFalse(SqrSubmission.objects.filter(linked_request=self.rq).exists())
        response = self.client.get(reverse("hub:sqr"))
        self.assertNotIn(self.rq, response.context["sqr_form"].fields["linked_request"].queryset)

    def test_reassigned_filing_recovers_from_context_integrity_error(self) -> None:
        """Render both form errors when the stale-assignment context fails once."""
        self.client.force_login(self.engineer)
        original_valid = SqrSubmissionForm.is_valid
        original_context = SqrListView.get_context_data
        failed_once = False

        def valid_then_reassign(form: SqrSubmissionForm) -> bool:
            """Change the primary engineer after validating the submitted request."""
            valid = original_valid(form)
            if valid:
                Request.objects.filter(pk=self.rq.pk).update(engineer=self.other)
            return valid

        def context_with_failure(view: SqrListView, **kwargs: Any) -> dict[str, Any]:
            """Fail once while preparing the stale-assignment response."""
            nonlocal failed_once
            form = kwargs.get("form")
            if form is not None and "linked_request" in form.errors and not failed_once:
                failed_once = True
                raise IntegrityError("test context failure")
            return original_context(view, **kwargs)

        with (
            patch.object(SqrSubmissionForm, "is_valid", valid_then_reassign),
            patch.object(SqrListView, "get_context_data", context_with_failure),
            patch("hub.views.logger.exception"),
        ):
            response = self.client.post(reverse("hub:sqr"), self.payload)

        self.assertEqual(response.status_code, 200)
        form_errors = response.context["sqr_form"].errors
        self.assertIn("This request is no longer assigned to you.", form_errors["linked_request"])
        self.assertIn("The SQR could not be saved. Please try again.", form_errors["__all__"])
        self.assertFalse(SqrSubmission.objects.exists())
        self.assertFalse(Notification.objects.filter(source="SQR · New Submission").exists())

    def test_non_engineer_creation_permissions_unchanged(self):
        for user in (self.pm, self.admin, self.requestor):
            self.client.force_login(user)
            self.assertEqual(self.client.post(reverse("hub:sqr"), self.payload).status_code, 302)
        self.assertFalse(SqrSubmission.objects.filter(linked_request=self.rq).exists())

    def test_siblings_edit_independently_and_refresh_account_map(self):
        first, second = self.create_sqr(), self.create_sqr()
        self.client.force_login(self.engineer)
        response = self.client.post(reverse("hub:sqr-edit", args=[first.pk]), {
            **self.payload, "project_title": "Changed only first",
        })
        self.assertEqual(response.status_code, 302)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.project_title, "Changed only first")
        self.assertEqual(second.project_title, "Independent project")
        self.assertEqual(first.history_entries.count(), 1)
        self.assertEqual(second.history_entries.count(), 0)
        self.assertIn(self.rq, _make_sqr_edit_form(self.engineer).fields["linked_request"].queryset)
        request = RequestFactory().get(reverse("hub:sqr-edit", args=[first.pk]))
        request.user = self.admin
        view = SqrEngineerUpdateView()
        view.setup(request, pk=first.pk)
        view.object = first
        form = view.get_form()
        self.assertIn(self.rq, form.fields["linked_request"].queryset)
        mapping = json.loads(form.fields["linked_request"].widget.attrs["data-account-map"])
        self.assertEqual(mapping[str(self.rq.pk)], self.account.name)

    def test_reassigned_historical_link_can_still_be_edited_not_created(self):
        first, second = self.create_sqr(), self.create_sqr()
        self.rq.engineer = self.other
        self.rq.save()
        self.client.force_login(self.engineer)
        self.assertEqual(self.client.post(reverse("hub:sqr-edit", args=[first.pk]), self.payload).status_code, 302)
        self.assertIn(self.rq, _make_sqr_edit_form(self.engineer).fields["linked_request"].queryset)
        response = self.client.post(reverse("hub:sqr"), self.payload)
        self.assertIn("linked_request", response.context["sqr_form"].errors)
        self.assertEqual(SqrSubmission.objects.filter(linked_request=self.rq).count(), 2)

    def test_request_management_shows_all_authorized_siblings(self):
        first, second = self.create_sqr(), self.create_sqr()
        hidden = self.create_sqr(engineer=self.other)
        self.client.force_login(self.engineer)
        response = self.client.get(reverse("hub:request-manage-collab", args=[self.rq.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["linked_sqrs"]), [second, first])
        self.assertContains(response, f"View linked SQR {first.reference_code}")
        self.assertContains(response, f"View linked SQR {second.reference_code}")
        self.assertNotContains(response, hidden.reference_code)
        request = RequestFactory().get("/")
        request.user = self.admin
        view = RequestCollaborativeManageView()
        view.setup(request)
        self.assertEqual(list(view.get_context_data(self.rq)["linked_sqrs"]), [hidden, second, first])
        request.user = self.requestor
        self.assertFalse(view.get_context_data(self.rq)["linked_sqrs"].exists())

    def test_export_and_import_preserve_sibling_rows(self):
        first, second = self.create_sqr(), self.create_sqr()
        self.client.force_login(self.admin)
        response = self.client.get(reverse("hub:sqr-export"))
        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(io.BytesIO(response.content))
        rows = list(workbook.active.iter_rows(values_only=True))
        headers = list(rows[0])
        sqr_col, rq_col = headers.index("SQR ID"), headers.index("RQ ID")
        siblings = [row for row in rows[1:] if row[rq_col] == self.rq.reference_code]
        self.assertEqual({row[sqr_col] for row in siblings}, {first.reference_code, second.reference_code})
        importer = SqrImportView()
        with patch("hub.views.close_old_connections"):
            importer._run_import_job(
                job_id="multi-sqr-import-test", user_id=self.admin.pk, file_bytes=response.content,
            )
        status = importer._get_status(self.admin, "multi-sqr-import-test")
        self.assertEqual(status["state"], "completed", status)
        self.assertEqual(SqrSubmission.objects.filter(linked_request=self.rq).count(), 2)

    def test_request_management_zero_and_single_link(self):
        self.client.force_login(self.engineer)
        url = reverse("hub:request-manage-collab", args=[self.rq.pk])
        response = self.client.get(url)
        self.assertEqual(list(response.context["linked_sqrs"]), [])
        first = self.create_sqr()
        response = self.client.get(url)
        self.assertEqual(list(response.context["linked_sqrs"]), [first])
        self.assertContains(response, f"View linked SQR {first.reference_code}")

    def test_database_constraint_removed(self):
        with connection.cursor() as cursor:
            constraints = connection.introspection.get_constraints(cursor, SqrSubmission._meta.db_table)
        self.assertNotIn("unique_sqrsubmission_linked_request", constraints)

    @patch("hub.views._send_sqr_new_submission_email")
    @patch("hub.views.logger.exception")
    @patch("hub.views.save_configured_instance", side_effect=IntegrityError("save failure"))
    def test_integrity_failure_is_not_reported_as_duplicate_request(self, save, log, email):
        self.client.force_login(self.engineer)
        response = self.client.post(reverse("hub:sqr"), self.payload)
        self.assertEqual(response.status_code, 200)
        self.assertIn("The SQR could not be saved. Please try again.", response.context["sqr_form"].non_field_errors())
        self.assertContains(response, "The SQR could not be saved. Please try again.")
        self.assertFalse(SqrSubmission.objects.filter(linked_request=self.rq).exists())
        email.assert_not_called()


class ConcurrentMultipleSqrTests(MultipleSqrFixtures, TransactionTestCase):
    def test_migration_preserves_existing_submission(self):
        previous = [("hub", "0051_allow_admin_requestor")]
        current = [("hub", "0052_allow_multiple_sqrs_per_request")]
        first = self.create_sqr()
        original = (first.pk, first.reference_code, first.linked_request_id, first.project_title)
        executor = MigrationExecutor(connection)
        leaf_migrations = executor.loader.graph.leaf_nodes()
        try:
            executor.migrate(previous)
            executor = MigrationExecutor(connection)
            executor.migrate(current)
            historical_sqr = executor.loader.project_state(current).apps.get_model("hub", "SqrSubmission")
            first = historical_sqr.objects.get(pk=original[0])
            self.assertEqual((first.pk, first.reference_code, first.linked_request_id, first.project_title), original)
            values = {
                field.attname: getattr(first, field.attname)
                for field in historical_sqr._meta.local_fields if not field.primary_key
            }
            values["sequence_number"] += 1
            values["reference_code"] = f"SQR-{first.year}-{values['sequence_number']:05d}"
            second = historical_sqr.objects.create(**values)
            self.assertEqual(second.linked_request_id, first.linked_request_id)
            self.assertNotEqual(first.reference_code, second.reference_code)
        finally:
            MigrationExecutor(connection).migrate(leaf_migrations)

    def test_concurrent_numbering_same_and_different_requests(self):
        if connection.vendor != "postgresql":
            self.skipTest("Production PostgreSQL advisory-lock assertion")
        second_rq = Request.objects.create(
            requestor=self.requestor, account=self.account, account_manager="Contact",
            product_category="Azure", engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM, engineer=self.engineer,
        )
        for requests in ((self.rq, self.rq), (self.rq, second_rq)):
            barrier = Barrier(2)

            def create(rq):
                close_old_connections()
                try:
                    barrier.wait(timeout=10)
                    return self.create_sqr(rq=rq).reference_code
                finally:
                    close_old_connections()

            with ThreadPoolExecutor(max_workers=2) as executor:
                codes = list(executor.map(create, requests))
            self.assertEqual(len(set(codes)), 2)
        self.assertEqual(SqrSubmission.objects.count(), 4)

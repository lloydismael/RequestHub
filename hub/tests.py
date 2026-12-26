import csv
import io
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, ClassVar
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from django.contrib.auth import authenticate
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.management import call_command
from django.http import HttpRequest, HttpResponse
from django.templatetags.static import static
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from accounts.models import User
from hub.forms import (
    AdminRequestFilterForm,
    EngineerActivityLogForm,
    RequestAdminForm,
    RequestForm,
    RequestStatusForm,
    SqrSubmissionForm,
)
from hub.models import (
    Account,
    EngineerActivityLog,
    Notification,
    Request,
    SqrProjectPerformance,
    SqrSubmission,
    SqrSubmissionChange,
    SqrSubmissionHistory,
)
from hub.services.notifications import (
    queue_assignment_notifications,
    queue_new_request_notifications,
)
from hub.views import (
    AssignmentEmailResult,
    DashboardLiveDataView,
    DashboardView,
    RequestAdminUpdateView,
    RequestCollaborativeManageView,
    SqrListView,
    UserManagementView,
    _build_sqr_approval_body_lines,
    _build_sqr_approval_html,
    _get_sqr_approval_email_context,
    _resolve_sqr_account_manager_email,
    _send_sqr_approved_email,
    notify_engineer_assignment_email,
)
from request_hub.test_html_helpers import extract_scripts


class ProductCategoryChoiceTests(SimpleTestCase):
    def test_microsoft_is_a_product_category_choice(self):
        choices = dict(Request._meta.get_field("product_category").choices)

        self.assertEqual(choices["Microsoft"], "Microsoft")


class AssignmentEmailTests(TestCase):
    def setUp(self):
        self.requestor = User.objects.create_user(
            username="requestor1",
            password="pass12345",
            role=User.Roles.REQUESTOR,
            email="requestor@example.com",
        )
        self.engineer = User.objects.create_user(
            username="engineer1",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="engineer@example.com",
        )

    def test_notify_engineer_assignment_email_returns_no_new_assignee_without_assignment(self):
        request_obj = Request.objects.create(
            requestor=self.requestor,
            account_manager="Requestor One",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            account_id=self._create_account_id("Account A"),
        )

        result = notify_engineer_assignment_email(request_obj, actor_user=self.requestor)

        self.assertEqual(result.status, "no_new_assignee")

    def test_notify_engineer_assignment_email_returns_missing_email_when_assignee_has_no_email(self):
        self.engineer.email = ""
        self.engineer.save(update_fields=["email"])
        request_obj = Request.objects.create(
            requestor=self.requestor,
            account_manager="Requestor One",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            engineer=self.engineer,
            account_id=self._create_account_id("Account B"),
        )

        result = notify_engineer_assignment_email(request_obj, actor_user=self.requestor)

        self.assertEqual(result.status, "missing_assignee_email")

    def test_dashboard_post_surfaces_assignment_delivery_failure(self):
        factory = RequestFactory()
        request = factory.post(
            reverse("hub:dashboard"),
            data={
                "account_name": "Account C",
                "needed_by": "2026-04-19",
                "product_category": "Azure",
                "engagement_type": Request.Engagement.SUPPORT,
                "priority": Request.Priority.MEDIUM,
                "description": "Need deployment help.",
                "engineer": str(self.engineer.pk),
            },
        )
        request.user = self.requestor
        self._attach_session_and_messages(request)

        with patch("hub.views.notify_engineer_assignment_email", return_value=AssignmentEmailResult("delivery_failed")):
            response = DashboardView.as_view()(request)

        self.assertEqual(response.status_code, 302)
        messages = [message.message for message in get_messages(request)]
        self.assertTrue(any(str(message).startswith("Request submitted") for message in messages))
        self.assertTrue(any("assignment email could not be delivered" in message for message in messages))

    @staticmethod
    def _attach_session_and_messages(request: HttpRequest) -> None:
        """Attach real session and fallback message storage to the test request."""
        session_middleware = SessionMiddleware(lambda req: None)
        session_middleware.process_request(request)
        request.session.save()
        request._messages = FallbackStorage(request)

    def _create_account_id(self, name: str) -> int:
        return Account.objects.create(name=name).pk


class AuthenticationBackendTests(TestCase):
    def test_exact_case_admin_username_takes_priority_over_case_insensitive_duplicate(self):
        canonical_admin, _ = User.objects.get_or_create(username="Admin")
        canonical_admin.set_password("@Password")
        canonical_admin.role = User.Roles.ADMIN
        canonical_admin.is_staff = True
        canonical_admin.is_superuser = True
        canonical_admin.save(update_fields=["password", "role", "is_staff", "is_superuser"])

        User.objects.create_user(
            username="admin",
            password="lowerpass",
            role=User.Roles.REQUESTOR,
            email="lowercase.admin@example.com",
            is_staff=True,
            is_superuser=True,
        )

        authenticated = authenticate(username="Admin", password="@Password")

        self.assertIsNotNone(authenticated)
        self.assertEqual(authenticated.pk, canonical_admin.pk)
        self.assertEqual(authenticated.username, "Admin")


class UserManagementPasswordResetTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="mgmt-admin",
            password="pass12345",
            role=User.Roles.ADMIN,
            email="mgmt-admin@example.com",
            is_staff=True,
            is_superuser=True,
        )
        self.target = User.objects.create_user(
            username="mgmt-target",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="mgmt-target@example.com",
        )

    def test_management_page_does_not_expose_shared_default_password(self):
        self.client.force_login(self.admin)

        response = self.client.get(reverse("hub:management"))

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("default_password", response.context)
        html = response.content.decode()
        self.assertNotIn("@Password", html)
        self.assertNotIn("Reset to Default Password", html)
        self.assertIn("Reset to Temporary Password", html)

    def test_application_admin_cannot_manage_django_superuser(self):
        actor = User.objects.create_user(username="application-admin", role=User.Roles.ADMIN)
        self.client.force_login(actor)
        password_hash = self.admin.password
        data = {"username": self.admin.username, "role": User.Roles.ADMIN, "first_name": "Updated"}
        actions = (
            (reverse("hub:management"), {"user_action": f"reset_password:{self.admin.pk}"}),
            (reverse("hub:user-edit", args=[self.admin.pk]), data),
            (reverse("hub:management"), {
                "form-TOTAL_FORMS": "1", "form-INITIAL_FORMS": "1",
                "form-0-id": self.admin.pk, **{f"form-0-{key}": value for key, value in data.items()},
            }),
        )
        for url, payload in actions:
            with self.subTest(payload=payload):
                self.assertEqual(self.client.post(url, payload).status_code, 403)
                self.admin.refresh_from_db()
                self.assertEqual(self.admin.password, password_hash)
                self.assertEqual(self.admin.first_name, "")

    def test_application_admin_can_reset_an_ordinary_account(self):
        actor = User.objects.create_user(username="application-admin", role=User.Roles.ADMIN)
        self.client.force_login(actor)
        previous_password = self.target.password
        response = self.client.post(reverse("hub:management"), {"user_action": f"reset_password:{self.target.pk}"})
        self.assertRedirects(response, reverse("hub:management"), fetch_redirect_response=False)
        self.target.refresh_from_db()
        self.assertNotEqual(self.target.password, previous_password)

    def test_password_reset_issues_one_time_password_and_requires_change(self):
        self.client.force_login(self.admin)
        one_time = "TempPasswrdXY2345"

        with patch.object(UserManagementView, "_generate_temporary_password", return_value=one_time):
            response = self.client.post(
                reverse("hub:management"),
                {"user_action": f"reset_password:{self.target.pk}"},
                follow=True,
            )

        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn(one_time, html)
        self.assertNotIn("@Password", html)
        self.target.refresh_from_db()
        self.assertTrue(self.target.must_change_password)
        self.assertIsNone(authenticate(username="mgmt-target", password="pass12345"))
        self.assertIsNotNone(authenticate(username="mgmt-target", password=one_time))


class RequestReportViewTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="reports-admin",
            password="pass12345",
            role=User.Roles.ADMIN,
            email="reports-admin@example.com",
        )
        self.requestor = User.objects.create_user(
            username="reports-requestor",
            password="pass12345",
            role=User.Roles.REQUESTOR,
            email="reports-requestor@example.com",
        )
        self.engineer = User.objects.create_user(
            username="reports-engineer",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="reports-engineer@example.com",
            first_name="Report",
            last_name="Engineer",
        )
        self.account = Account.objects.create(name="Reports Account")

    def _create_request(self, **overrides):
        values = {
            "requestor": self.requestor,
            "account": self.account,
            "account_manager": "Account Manager 01",
            "product_category": "Azure",
            "engagement_type": Request.Engagement.SUPPORT,
            "priority": Request.Priority.MEDIUM,
            "engineer": self.engineer,
        }
        values.update(overrides)
        return Request.objects.create(**values)

    def _create_activity_log(self, **overrides):
        values = {
            "engineer": self.engineer,
            "account": self.account,
            "request_date": date(2026, 8, 15),
            "activity_type": EngineerActivityLog.ActivityType.INTERNAL_SUPPORT,
            "actual_hours": Decimal("2.50"),
            "details": "Activity report regression entry",
            "location": EngineerActivityLog.Location.OFFICE,
            "is_billable": True,
            "status": EngineerActivityLog.Status.COMPLETED,
        }
        values.update(overrides)
        return EngineerActivityLog.objects.create(**values)

    def _csv_rows(self, url_name, **query):
        response = self.client.get(reverse(url_name), query)
        self.assertEqual(response.status_code, 200)
        return list(csv.DictReader(io.StringIO(response.content.decode("utf-8"))))

    def test_activity_csv_neutralizes_formula_and_control_prefixes(self):
        log = self._create_activity_log(request_date=timezone.localdate())
        self.client.force_login(self.admin)
        for payload in (
            "=1+1", "+SUM(1,1)", "-1+1", "@SUM(1,1)",
            " \t=1+1", "\r=1+1", "\v=1+1", "\ufeff=1+1", "\uff1d1+1",
        ):
            with self.subTest(payload=payload):
                EngineerActivityLog.objects.filter(pk=log.pk).update(details=payload)
                rows = self._csv_rows("hub:report-export", report_view="activity")
                self.assertEqual(rows[0]["Details"], "'" + payload)

    def test_activity_csv_preserves_plain_text_and_numeric_hours(self):
        self._create_activity_log(
            request_date=timezone.localdate(), details="Ordinary activity",
            actual_hours=Decimal("-2.50"),
        )
        self.client.force_login(self.admin)

        rows = self._csv_rows("hub:report-export", report_view="activity")

        self.assertEqual(rows[0]["Details"], "Ordinary activity")
        self.assertEqual(rows[0]["Hours"], "-2.50")

    def test_operational_csv_neutralizes_user_controlled_names(self):
        self.requestor.first_name = "=1+1"
        self.requestor.last_name = ""
        self.requestor.save(update_fields=["first_name", "last_name"])
        self.engineer.first_name = "@SUM(1,1)"
        self.engineer.last_name = ""
        self.engineer.save(update_fields=["first_name", "last_name"])
        self.account.name = "-1+1"
        self.account.save(update_fields=["name"])
        self._create_request()
        self.client.force_login(self.admin)

        row = self._csv_rows("hub:report-export", report_view="operational")[0]

        self.assertEqual(row["Requestor"], "'=1+1")
        self.assertEqual(row["Engineer"], "'@SUM(1,1)")
        self.assertEqual(row["Account"], "'-1+1")
        self.assertEqual(row["Product Category"], "Azure")

    def test_request_csv_neutralizes_description_and_account(self):
        self.account.name = "+SUM(1,1)"
        self.account.save(update_fields=["name"])
        self._create_request(description="=1+1")
        self.client.force_login(self.admin)

        row = self._csv_rows("hub:request-export")[0]

        self.assertEqual(row["Description"], "'=1+1")
        self.assertEqual(row["Account"], "'+SUM(1,1)")

    def test_report_requires_admin_or_pm_esg_role(self):
        self.client.force_login(self.requestor)
        response = self.client.get(reverse("hub:report"))
        self.assertEqual(response.status_code, 403)

        pm_esg = User.objects.create_user(
            username="reports-pm-esg",
            password="pass12345",
            role=User.Roles.PM_ESG,
        )
        self.client.force_login(pm_esg)
        response = self.client.get(reverse("hub:report"))
        self.assertEqual(response.status_code, 200)

    def test_operational_report_excludes_soft_deleted_requests(self):
        self._create_request(status=Request.Status.ONGOING)
        deleted = self._create_request(
            account_manager="Deleted Manager",
            status=Request.Status.COMPLETED,
        )
        deleted.is_deleted = True
        deleted.save(update_fields=["is_deleted"])

        self.client.force_login(self.admin)
        response = self.client.get(reverse("hub:report"))

        self.assertEqual(response.context["totals"]["requests"], 1)
        self.assertEqual(response.context["totals"]["ongoing"], 1)
        self.assertEqual(response.context["totals"]["completed"], 0)
        self.assertNotIn("Deleted Manager", response.context["account_manager_chart"]["labels"])

    def test_report_header_declares_adaptive_navbar_surface(self):
        self.client.force_login(self.admin)

        response = self.client.get(reverse("hub:report"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-navbar-surface="theme"')
        self.assertContains(response, "Request Hub analytics")

    def test_operational_charts_include_all_configured_categories(self):
        self._create_request(
            engagement_type=Request.Engagement.PROJECT_MANAGEMENT,
            product_category="VMware",
        )

        self.client.force_login(self.admin)
        response = self.client.get(reverse("hub:report"))

        self.assertEqual(
            response.context["engagement_chart"]["labels"],
            [label for _, label in Request.Engagement.choices],
        )
        self.assertEqual(
            response.context["product_chart"]["labels"],
            [label for _, label in Request._meta.get_field("product_category").choices],
        )
        engagement_index = response.context["engagement_chart"]["labels"].index("Project Management")
        product_index = response.context["product_chart"]["labels"].index("VMware")
        self.assertEqual(response.context["engagement_chart"]["totals"][engagement_index], 1)
        self.assertEqual(response.context["product_chart"]["totals"][product_index], 1)

    def test_ranked_charts_compact_after_top_ten_but_tables_remain_complete(self):
        for index in range(12):
            for _ in range(12 - index):
                self._create_request(
                    account_manager=f"Account Manager {index + 1:02d}",
                    engineer=None,
                    status=Request.Status.COMPLETED,
                )

        self.client.force_login(self.admin)
        response = self.client.get(reverse("hub:report"))

        chart = response.context["account_manager_chart"]
        self.assertEqual(len(chart["labels"]), 11)
        self.assertEqual(chart["labels"][-1], "Others")
        self.assertEqual(chart["totals"][-1], 3)
        self.assertEqual(len(response.context["account_manager_stats"]), 12)
        self.assertEqual(len(response.context["account_manager_chart_full"]["labels"]), 12)
        self.assertNotIn("Others", response.context["account_manager_chart_full"]["labels"])

    def test_activity_report_uses_operational_layout_and_retains_recent_activity(self):
        activity_log = self._create_activity_log()
        self.client.force_login(self.admin)

        response = self.client.get(
            reverse("hub:report"),
            {
                "report_view": "activity",
                "start_month": "2026-09",
                "end_month": "2026-08",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["report_view"], "activity")
        self.assertContains(response, "Activity overview")
        self.assertContains(response, "Hours and utilisation")
        self.assertContains(response, "Total Hours")
        self.assertContains(response, "Recent Engineer Activity")
        self.assertContains(response, "Activity report regression entry")
        self.assertEqual(response.context["activity_start_month"], "2026-08")
        self.assertEqual(response.context["activity_end_month"], "2026-09")
        self.assertTrue(response.context["activity_range_swapped"])
        self.assertContains(response, "Range was reversed")
        self.assertContains(response, "August 2026 to September 2026")
        self.assertContains(response, "start_month=2026-08&end_month=2026-09")
        self.assertContains(response, f"edit_activity={activity_log.pk}")

    def test_reversed_month_filter_stays_visible_and_links_use_normalized_range(self):
        self.client.force_login(self.admin)
        for view, other, caption in (("operational", "activity", "Created:"), ("activity", "operational", "Dated:")):
            with self.subTest(view=view):
                response = self.client.get(reverse("hub:report"), {
                    "report_view": view, "start_month": "2026-09", "end_month": "2026-08",
                })
                self.assertContains(response, '<details class="rpt-filters" open>')
                self.assertContains(response, f"{caption} August 2026 to September 2026")
                self.assertContains(response, "Range was reversed")
                self.assertContains(response, 'name="start_month" value="2026-08"')
                self.assertContains(response, 'name="end_month" value="2026-09"')
                range_query = "&start_month=2026-08&end_month=2026-09"
                self.assertContains(response, f'href="?report_view={other}{range_query}"')
                self.assertContains(response, f'href="{reverse("hub:report-export")}?report_view={view}{range_query}"')

    def test_activity_report_pagination_preserves_month_filters(self):
        for index in range(51):
            self._create_activity_log(details=f"Paginated activity {index:02d}")
        self.client.force_login(self.admin)

        response = self.client.get(
            reverse("hub:report"),
            {
                "report_view": "activity",
                "start_month": "2026-08",
                "end_month": "2026-08",
            },
        )

        self.assertEqual(response.context["activity_logs_page_obj"].paginator.num_pages, 2)
        page_two_url = "?report_view=activity&start_month=2026-08&end_month=2026-08&activity_log_page=2"
        self.assertContains(response, page_two_url)
        page_two = self.client.get(reverse("hub:report") + page_two_url)
        self.assertEqual(len(page_two.context["activity_logs"]), 1)
        self.assertEqual(page_two.context["activity_start_month"], "2026-08")
        self.assertContains(page_two, 'aria-current="page">2</span>')

    def test_report_activity_edit_preserves_errors_and_filtered_return(self):
        log = self._create_activity_log()
        self.client.force_login(self.admin)
        url = reverse("hub:report")
        filters = {"report_view": "activity", "start_month": "2026-08", "end_month": "2026-09"}
        return_url = f"{url}?report_view=activity&start_month=2026-08&end_month=2026-09"
        editing = self.client.get(url, {**filters, "edit_activity": log.pk})
        self.assertContains(editing, f'href="{return_url}"')
        data = {
            **filters, "log_id": log.pk, "account": log.account_id,
            "request_date": log.request_date.isoformat(), "activity_type": log.activity_type,
            "details": log.details, "location": log.location, "status": log.status,
            "is_billable": "true", "actual_hours": "not-a-number",
        }
        rejected = self.client.post(url, data)
        self.assertIn("actual_hours", rejected.context["activity_form"].errors)
        log.refresh_from_db()
        self.assertEqual(log.actual_hours, Decimal("2.50"))
        saved = self.client.post(url, {**data, "actual_hours": "3.50"})
        self.assertRedirects(saved, return_url)
        log.refresh_from_db()
        self.assertEqual(log.actual_hours, Decimal("3.50"))

    def test_operational_report_health_metrics_and_attention_list(self):
        today = timezone.localdate()
        overdue = self._create_request()
        due_soon = self._create_request()
        unassigned = self._create_request(engineer=None)
        completed = self._create_request(status=Request.Status.COMPLETED)
        Request.objects.filter(pk=overdue.pk).update(due_date=today - timedelta(days=3))
        Request.objects.filter(pk=due_soon.pk).update(due_date=today + timedelta(days=2))
        Request.objects.filter(pk=unassigned.pk).update(due_date=today + timedelta(days=30))
        Request.objects.filter(pk=self._create_request().pk).update(due_date=None)
        Request.objects.filter(pk=completed.pk).update(due_date=today + timedelta(days=1), end_date=today)

        self.client.force_login(self.admin)
        response = self.client.get(reverse("hub:report"))

        health = response.context["health"]
        self.assertEqual(health["overdue"], 1)
        self.assertEqual(health["due_soon"], 1)
        self.assertEqual(health["other_active"], 2)
        self.assertEqual(health["unassigned"], 1)
        self.assertEqual(health["on_time_rate"], 100)
        attention = response.context["attention_requests"]
        self.assertEqual([item["reference"] for item in attention], [overdue.reference_code, due_soon.reference_code])
        self.assertTrue(attention[0]["is_overdue"])
        self.assertEqual(attention[0]["days"], 3)
        self.assertContains(response, "3 days overdue")
        self.assertContains(response, "Due in 2 days")

    def test_operational_report_and_export_honor_month_filter(self) -> None:
        """Use the same month range for the operational page and export."""
        january = self._create_request()
        march = self._create_request()
        Request.objects.filter(pk=january.pk).update(created_at=datetime(2026, 1, 15, 12, tzinfo=UTC))
        Request.objects.filter(pk=march.pk).update(created_at=datetime(2026, 3, 10, 12, tzinfo=UTC))
        self.client.force_login(self.admin)

        response = self.client.get(
            reverse("hub:report"),
            {"report_view": "operational", "start_month": "2026-01", "end_month": "2026-01"},
        )

        self.assertEqual(response.context["totals"]["requests"], 1)
        self.assertEqual(response.context["period_label"], "January 2026")
        self.assertEqual(response.context["request_trend_chart"]["labels"], ["Jan 2026"])
        self.assertContains(response, 'name="report_view" value="operational"')
        self.assertContains(response, 'name="start_month" value="2026-01"')
        self.assertContains(response, 'name="end_month" value="2026-01"')
        self.assertContains(response, "report_view=operational&start_month=2026-01&end_month=2026-01")

        export = self.client.get(
            reverse("hub:report-export"),
            {"report_view": "operational", "start_month": "2026-01", "end_month": "2026-01"},
        )
        body = export.content.decode()
        self.assertIn(january.reference_code, body)
        self.assertNotIn(march.reference_code, body)
        self.assertIn("2026-01_to_2026-01", export["Content-Disposition"])

    def test_operational_report_renders_chart_canvases_and_data(self):
        self._create_request()
        self.client.force_login(self.admin)

        response = self.client.get(reverse("hub:report"))

        for chart_id in ("requestTrendChart", "engagementChart", "productChart", "engineerChart", "accountManagerChart"):
            self.assertContains(response, f'id="{chart_id}"')
            self.assertContains(response, f'id="{chart_id}-data"')
        self.assertContains(response, "View chart values")
        self.assertContains(response, "report-charts")
        self.assertContains(response, 'class="rpt-ranking"', count=4)
        self.assertEqual(response.context['product_stats'][0]['name'], 'Azure')
        self.assertEqual(response.context['engagement_stats'][0]['total'], 1)

    def test_activity_rankings_include_accounts_beyond_the_old_chart_limit(self):
        for n in range(1, 12):
            self._create_activity_log(account=Account.objects.create(name=f"Account {n}"), actual_hours=Decimal(n))
        self.client.force_login(self.admin)
        response = self.client.get(reverse("hub:report"), {"report_view": "activity"})
        expected = [f"Account {n}" for n in range(11, 0, -1)]
        self.assertEqual(response.context["activity_account_chart"]["labels"], expected)
        self.assertEqual([row["name"] for row in response.context["activity_account_table"]], expected)
        self.assertContains(response, 'class="rpt-ranking"', count=4)
        self.assertEqual(response.context["activity_location_table"][0]["total_hours"], 66)

    def test_empty_activity_has_no_utilisation_percentage(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("hub:report"), {"report_view": "activity"})
        self.assertContains(response, 'class="visually-hidden">No hours logged</span>')
        self.assertNotContains(response, '0% utilisation')
        self.assertNotContains(response, 'class="rpt-switch"')

    def test_activity_report_includes_monthly_trend_account_breakdown_and_utilisation(self):
        other_account = Account.objects.create(name="Second Reports Account")
        self._create_activity_log(request_date=date(2026, 8, 5), actual_hours=Decimal("3.00"), is_billable=True)
        self._create_activity_log(
            request_date=date(2026, 9, 5),
            actual_hours=Decimal("1.00"),
            is_billable=False,
            account=other_account,
        )
        self.client.force_login(self.admin)

        response = self.client.get(reverse("hub:report"), {"report_view": "activity"})

        self.assertEqual(response.context["activity_totals"]["billable_rate"], 75)
        monthly = response.context["activity_monthly_chart"]
        self.assertEqual(monthly["labels"], ["Aug 2026", "Sep 2026"])
        self.assertEqual(monthly["billable"], [3.0, 0.0])
        self.assertEqual(monthly["non_billable"], [0.0, 1.0])
        accounts = response.context["activity_account_table"]
        self.assertEqual([row["name"] for row in accounts], ["Reports Account", "Second Reports Account"])
        self.assertEqual(response.context["activity_account_chart"]["labels"], ["Reports Account", "Second Reports Account"])
        self.assertContains(response, 'id="activityMonthlyChart"')
        self.assertContains(response, "Account Hour Breakdown")


class NotificationBadgeTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            username="notification_badge_admin",
            password="pass12345",
            role=User.Roles.ADMIN,
        )
        self.client.force_login(self.admin)

    def test_navbar_hides_notification_dot_when_count_is_zero(self):
        response = self.client.get(reverse("hub:notifications"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "notification-dot--nav")
        self.assertNotContains(response, "nav-link-with-dot")

    def test_navbar_shows_notification_dot_for_unread_new_request(self):
        Notification.objects.create(
            recipient=self.admin,
            message="A new request was submitted.",
            source="New Request",
        )

        response = self.client.get(reverse("hub:notifications"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "notification-dot--nav")
        self.assertContains(response, 'aria-label="1 new items"')


class UserManagementSearchTests(TestCase):
    def test_management_page_renders_themed_glass_header(self):
        admin = User.objects.create_user(
            username="management-header-admin",
            password="pass12345",
            role=User.Roles.ADMIN,
        )
        self.client.force_login(admin)

        response = self.client.get(reverse("hub:management"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="glass-card management-header p-3 mb-3 lg-enter"')
        self.assertContains(response, 'data-navbar-surface="theme"')

    def test_management_user_modals_use_requestor_modal(self):
        admin = User.objects.create_user(
            username="management-modal-admin",
            password="pass12345",
            role=User.Roles.ADMIN,
        )
        self.client.force_login(admin)

        response = self.client.get(reverse("hub:management"))
        html = response.content.decode()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="create-user-modal"')
        self.assertContains(response, 'id="manage-user-modal"')
        self.assertContains(response, "requestor-modal")
        self.assertContains(response, "requestor-modal__dialog--wide")
        self.assertNotIn('data-bs-target="#create-user-modal"', html)
        self.assertNotIn('data-bs-target="#manage-user-modal"', html)
        self.assertNotIn("mgmt-modal", html)

    def test_notifications_page_declares_shared_theme_scope(self):
        admin = User.objects.create_user(
            username="notifications-theme-admin",
            password="pass12345",
            role=User.Roles.ADMIN,
        )
        self.client.force_login(admin)

        response = self.client.get(reverse("hub:notifications"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "notifications-page authenticated")

    def test_user_search_prioritizes_best_matches_and_sorts_results(self) -> None:
        """Rank stronger user matches first and order the returned results."""
        alina = User.objects.create_user(
            username="alina",
            password="pass12345",
            role=User.Roles.REQUESTOR,
            email="alina@example.com",
            first_name="Alina",
            last_name="Smith",
        )
        alice = User.objects.create_user(
            username="alice",
            password="pass12345",
            role=User.Roles.ADMIN,
            email="alice@example.com",
            first_name="Alice",
            last_name="Wong",
        )
        User.objects.create_user(
            username="zoe",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="zoe@example.com",
            first_name="Zoe",
            last_name="Brown",
        )

        alina.date_joined = datetime(2024, 1, 1, tzinfo=UTC)
        alice.date_joined = datetime(2024, 1, 3, tzinfo=UTC)
        alina.save(update_fields=["date_joined"])
        alice.save(update_fields=["date_joined"])

        request = RequestFactory().get("/management/", {"user_q": "ali"})

        page_obj, query = UserManagementView()._paginate_users(request)
        usernames = [user.username for user in page_obj.object_list]

        self.assertEqual(query, "ali")
        self.assertEqual(usernames[:2], ["alice", "alina"])

    def test_user_search_covers_users_beyond_first_page(self):
        for index in range(60):
            User.objects.create_user(
                username=f"bulk{index:02d}",
                password="pass12345",
                role=User.Roles.REQUESTOR,
                first_name="Bulk",
                last_name=f"User{index:02d}",
            )
        User.objects.create_user(
            username="zz-needle",
            password="pass12345",
            role=User.Roles.REQUESTOR,
            first_name="Zelda",
            last_name="Needle",
        )

        page_obj, _ = UserManagementView()._paginate_users(RequestFactory().get("/management/"))
        self.assertNotIn("zz-needle", [user.username for user in page_obj.object_list])

        page_obj, query = UserManagementView()._paginate_users(
            RequestFactory().get("/management/", {"user_q": "zelda needle"})
        )
        self.assertEqual([user.username for user in page_obj.object_list], ["zz-needle"])
        self.assertEqual(query, "zelda needle")


class RequestStatusValidationTests(TestCase):
    def setUp(self):
        self.requestor = User.objects.create_user(
            username="status_requestor",
            password="pass12345",
            role=User.Roles.REQUESTOR,
            email="status.requestor@example.com",
        )
        self.engineer = User.objects.create_user(
            username="status_engineer",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="status.engineer@example.com",
        )
        self.backup_engineer = User.objects.create_user(
            username="status_backup_engineer",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="status.backup@example.com",
        )
        self.account = Account.objects.create(name="Status Validation Account")
        self.request_obj = Request.objects.create(
            requestor=self.requestor,
            account=self.account,
            account_manager="Status Requestor",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            engineer=self.engineer,
            backup_engineer=self.backup_engineer,
            status=Request.Status.ONGOING,
            description="Status validation request.",
        )

    def test_assigned_engineer_cannot_complete_without_related_activity_logs(self):
        form = RequestStatusForm(
            data={"status": Request.Status.COMPLETED, "end_date": timezone.now().date()},
            instance=self.request_obj,
            actor_user=self.engineer,
        )

        self.assertFalse(form.is_valid())
        self.assertIn("status", form.errors)
        self.assertIn("related activity", form.errors["status"][0].lower())

    def test_backup_engineer_cannot_complete_without_related_activity_logs(self):
        form = RequestStatusForm(
            data={"status": Request.Status.COMPLETED, "end_date": timezone.now().date()},
            instance=self.request_obj,
            actor_user=self.backup_engineer,
        )

        self.assertFalse(form.is_valid())
        self.assertIn("status", form.errors)
        self.assertIn("related activity", form.errors["status"][0].lower())


class OutlookThreadingTests(TestCase):
    def setUp(self):
        self.requestor = User.objects.create_user(
            username="thread_requestor",
            password="pass12345",
            role=User.Roles.REQUESTOR_ESS,
            email="thread.requestor@example.com",
            first_name="Thread",
            last_name="Requestor",
        )
        self.engineer = User.objects.create_user(
            username="thread_engineer",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="thread.engineer@example.com",
            first_name="Thread",
            last_name="Engineer",
        )
        self.backup_engineer = User.objects.create_user(
            username="thread_backup",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="thread.backup@example.com",
        )
        self.account = Account.objects.create(name="Thread Account")
        self.request_obj = Request.objects.create(
            requestor=self.requestor,
            account=self.account,
            account_manager="Thread Requestor",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            engineer=self.engineer,
            backup_engineer=self.backup_engineer,
            status=Request.Status.COMPLETED,
            description="Threading support request.",
        )

    def test_closing_draft_reuses_acknowledgement_subject(self):
        contexts = self._post_acknowledgement_and_closing_with_captured_contexts()
        acknowledgement_query = self._mailto_query(contexts[0]["mailto_url"])
        closing_query = self._mailto_query(contexts[1]["mailto_url"])

        self.assertEqual(acknowledgement_query["subject"], [f"Re: {self.request_obj.reference_code} · Thread Account"])
        self.assertEqual(closing_query["subject"], acknowledgement_query["subject"])
        self.assertNotIn("Advisory Only", closing_query["subject"][0])

    def test_closing_draft_uses_updated_message_format(self):
        contexts = self._post_acknowledgement_and_closing_with_captured_contexts()
        closing_query = self._mailto_query(contexts[1]["mailto_url"])
        detail_url = f"https://esgrequesthub.com{self.request_obj.get_absolute_url()}"

        self.assertEqual(
            closing_query["body"][0],
            "Hello Thread Requestor,\n\n"
            f"This is to confirm that {self.request_obj.reference_code} has been completed and closed.\n\n"
            f"Request details: {self.request_obj.reference_code} — {detail_url}\n\n"
            "If additional assistance is needed, please create a new request through https://esgrequesthub.com\n\n"
            "Thanks,\n"
            "ESG",
        )

    def test_closing_draft_keeps_requestor_ess_cc_consistent_with_acknowledgement(self):
        contexts = self._post_acknowledgement_and_closing_with_captured_contexts()
        acknowledgement_cc = set(self._mailto_query(contexts[0]["mailto_url"])["cc"][0].split(","))
        closing_cc = set(self._mailto_query(contexts[1]["mailto_url"])["cc"][0].split(","))

        self.assertIn("JoanI@phildata.com", acknowledgement_cc)
        self.assertIn("JoanI@phildata.com", closing_cc)
        self.assertEqual(closing_cc, acknowledgement_cc)

    def _post_acknowledgement_and_closing_with_captured_contexts(self) -> list[dict]:
        self.client.force_login(self.engineer)
        contexts = []

        def capture_render(request, template_name, context=None, *args, **kwargs):
            contexts.append(context or {})
            return HttpResponse("OK")

        with patch("hub.views.render", side_effect=capture_render):
            acknowledgement_response = self.client.post(
                reverse("hub:request-outlook", args=[self.request_obj.pk]),
                HTTP_REFERER=reverse("hub:dashboard"),
            )
            closing_response = self.client.post(
                reverse("hub:request-outlook-closing", args=[self.request_obj.pk]),
                HTTP_REFERER=reverse("hub:request-manage-collab", args=[self.request_obj.pk]),
            )

        self.assertEqual(acknowledgement_response.status_code, 200)
        self.assertEqual(closing_response.status_code, 200)
        self.assertEqual(len(contexts), 2)
        return contexts

    @staticmethod
    def _mailto_query(mailto_url: str) -> dict[str, list[str]]:
        return parse_qs(urlparse(mailto_url).query)


class RequestTeamsUrlTests(TestCase):
    def test_teams_url_includes_only_requestor_assigned_and_backup(self):
        requestor = User.objects.create_user(
            username="teams_requestor",
            password="pass12345",
            role=User.Roles.REQUESTOR,
            email="teams.requestor@example.com",
        )
        engineer = User.objects.create_user(
            username="teams_engineer",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="teams.engineer@example.com",
        )
        backup_engineer = User.objects.create_user(
            username="teams_backup",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="teams.backup@example.com",
        )
        request_obj = Request.objects.create(
            requestor=requestor,
            account=Account.objects.create(name="Teams Account"),
            account_manager="Teams Requestor",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            engineer=engineer,
            backup_engineer=backup_engineer,
        )

        participants = set(parse_qs(urlparse(request_obj.teams_chat_url).query)["users"][0].split(","))

        self.assertEqual(
            participants,
            {"teams.requestor@example.com", "teams.engineer@example.com", "teams.backup@example.com"},
        )
        self.assertNotIn("JeanM@phildata.com", participants)


class DashboardViewTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.pm_ess = User.objects.create_user(
            username="pmess1",
            password="pass12345",
            role=User.Roles.PM_ESS,
            email="pmess@example.com",
        )
        self.requestor_ess = User.objects.create_user(
            username="requestoress1",
            password="pass12345",
            role=User.Roles.REQUESTOR_ESS,
            email="requestoress@example.com",
        )
        self.requestor = User.objects.create_user(
            username="requestor2",
            password="pass12345",
            role=User.Roles.REQUESTOR,
            email="requestor2@example.com",
        )
        self.pm_esg = User.objects.create_user(
            username="pmesg1",
            password="pass12345",
            role=User.Roles.PM_ESG,
            email="pmesg@example.com",
            first_name="PM",
            last_name="ESG",
        )
        self.engineer = User.objects.create_user(
            username="engineer_dashboard",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="engineer.dashboard@example.com",
        )
        self.account = Account.objects.create(name="Dashboard Account")

    def test_dashboard_includes_live_keyword_search_controls(self):
        admin = User.objects.create_user(
            username="admin_dashboard_search",
            password="pass12345",
            role=User.Roles.ADMIN,
            email="admin.dashboard.search@example.com",
        )
        Request.objects.create(
            requestor=self.requestor,
            account=self.account,
            account_manager="Regular Requestor",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            engineer=self.engineer,
            description="Searchable dashboard request",
        )

        self.client.force_login(admin)
        response = self.client.get(reverse("hub:dashboard"))

        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('id="dashboard-request-search"', content)
        self.assertIn('id="dashboard-request-count-badge"', content)
        self.assertIn('Search requests...', content)

    def test_admin_dashboard_renders_accessible_person_highlight_hooks(self):
        admin = User.objects.create_user(
            username="admin_dashboard_highlight",
            password="pass12345",
            role=User.Roles.ADMIN,
            email="admin.dashboard.highlight@example.com",
        )
        Request.objects.create(
            requestor=self.requestor,
            account=self.account,
            account_manager="Regular Requestor",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            engineer=self.engineer,
            description="Highlightable dashboard request",
        )

        self.client.force_login(admin)
        response = self.client.get(reverse("hub:dashboard"))

        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn(f'data-engineer-id="{self.engineer.pk}"', content)
        self.assertIn('class="table-cell-nowrap engineer-filter-cell"', content)
        self.assertIn('aria-pressed="false"', content)
        self.assertIn("window.reapplyDashboardEngineerHighlight", content)

    def test_dashboard_search_is_server_side_and_keeps_sort_links(self):
        admin = User.objects.create_user(
            username="admin_dashboard_sort",
            password="pass12345",
            role=User.Roles.ADMIN,
            email="admin.dashboard.sort@example.com",
        )
        self.client.force_login(admin)

        response = self.client.get(
            reverse("hub:dashboard"),
            {"sort": "engineer", "direction": "asc", "q": "nomatch-xyz"},
        )

        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("function runSearch()", content)
        self.assertNotIn("const filtered = !q", content)
        self.assertIn('value="nomatch-xyz"', content)
        self.assertIn("No requests match your search.", content)
        self.assertIn("q=nomatch-xyz", content)

    def test_sqr_page_includes_compact_toolbar_search_control(self):
        self.client.force_login(self.pm_esg)
        response = self.client.get(reverse("hub:sqr"))

        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn('id="sqr-header-search"', content)
        self.assertIn('placeholder="Search SQR..."', content)

    def test_pm_ess_dashboard_includes_own_and_requestor_ess_requests(self):
        own_request = Request.objects.create(
            requestor=self.pm_ess,
            account=self.account,
            account_manager="PM ESS",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
        )
        requestor_ess_request = Request.objects.create(
            requestor=self.requestor_ess,
            account=self.account,
            account_manager="Requestor ESS",
            product_category="M365",
            engagement_type=Request.Engagement.TRAINING,
            priority=Request.Priority.MEDIUM,
        )
        other_request = Request.objects.create(
            requestor=self.requestor,
            account=self.account,
            account_manager="Regular Requestor",
            product_category="Dell",
            engagement_type=Request.Engagement.INQUIRY,
            priority=Request.Priority.MEDIUM,
        )

        request = self.factory.get(reverse("hub:dashboard"))
        request.user = self.pm_ess

        view = DashboardView()
        view.setup(request)
        context = view.get_context_data()

        request_ids = {item.pk for item in context["requests"]}

        self.assertIn(own_request.pk, request_ids)
        self.assertIn(requestor_ess_request.pk, request_ids)
        self.assertNotIn(other_request.pk, request_ids)

    def test_pm_ess_dashboard_my_requests_tab_shows_only_own_requests(self):
        own_request = Request.objects.create(
            requestor=self.pm_ess,
            account=self.account,
            account_manager="PM ESS",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
        )
        requestor_ess_request = Request.objects.create(
            requestor=self.requestor_ess,
            account=self.account,
            account_manager="Requestor ESS",
            product_category="M365",
            engagement_type=Request.Engagement.TRAINING,
            priority=Request.Priority.MEDIUM,
        )

        request = self.factory.get(reverse("hub:dashboard"), data={"request_tab": "mine"})
        request.user = self.pm_ess

        view = DashboardView()
        view.setup(request)
        context = view.get_context_data()
        request_ids = {item.pk for item in context["requests"]}

        self.assertEqual(context["pm_ess_request_tab"], "mine")
        self.assertIn(own_request.pk, request_ids)
        self.assertNotIn(requestor_ess_request.pk, request_ids)

    def test_pm_esg_can_submit_request_from_dashboard(self):
        request = self.factory.post(
            reverse("hub:dashboard"),
            data={
                "account_name": self.account.name,
                "needed_by": "2026-04-19",
                "product_category": "Azure",
                "engagement_type": Request.Engagement.SUPPORT,
                "priority": Request.Priority.MEDIUM,
                "description": "PM ESG submitted request.",
                "engineer": str(self.engineer.pk),
            },
        )
        request.user = self.pm_esg
        AssignmentEmailTests._attach_session_and_messages(request)

        with patch("hub.views.notify_engineer_assignment_email", return_value=AssignmentEmailResult("sent")):
            response = DashboardView.as_view()(request)

        self.assertEqual(response.status_code, 302)
        request_obj = Request.objects.get(description="PM ESG submitted request.")
        self.assertEqual(request_obj.requestor, self.pm_esg)
        self.assertEqual(request_obj.account_manager, "PM ESG")
        self.assertEqual(request_obj.assignment_revision, 1)
        self.assertEqual(request_obj.lifecycle_stage, Request.LifecycleStage.ASSIGNED)
        self.assertEqual(
            list(request_obj.lifecycle_events.values_list("event_type", flat=True)),
            ["created", "assigned"],
        )

    def test_requestor_dashboard_post_initializes_unassigned_lifecycle(self):
        request = self.factory.post(
            reverse("hub:dashboard"),
            data={
                "account_name": self.account.name,
                "product_category": "Azure",
                "engagement_type": Request.Engagement.SUPPORT,
                "priority": Request.Priority.MEDIUM,
                "description": "Unassigned request lifecycle defaults.",
            },
        )
        request.user = self.requestor
        AssignmentEmailTests._attach_session_and_messages(request)

        response = DashboardView.as_view()(request)

        self.assertEqual(response.status_code, 302)
        request_obj = Request.objects.get(description="Unassigned request lifecycle defaults.")
        self.assertEqual(request_obj.assignment_revision, 0)
        self.assertEqual(request_obj.lifecycle_stage, Request.LifecycleStage.CREATED)
        self.assertEqual(
            list(request_obj.lifecycle_events.values_list("event_type", flat=True)),
            ["created"],
        )

    def test_requestor_dashboard_success_toast_highlights_reference(self):
        self.client.force_login(self.requestor)
        response = self.client.post(
            reverse("hub:dashboard"),
            {
                "account_name": self.account.name,
                "product_category": "Azure",
                "engagement_type": Request.Engagement.SUPPORT,
                "priority": Request.Priority.MEDIUM,
                "description": "Toast success request.",
            },
            follow=True,
        )

        request_obj = Request.objects.get(description="Toast success request.")
        self.assertContains(response, "Request submitted successfully")
        self.assertContains(response, request_obj.reference_code)
        self.assertContains(response, 'class="request-success-toast__ticket"')
        self.assertContains(response, 'data-notification-toast-config')


class NotificationToastTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.requestor = User.objects.create_user(
            username="toast-requestor",
            password="pass12345",
            role=User.Roles.REQUESTOR,
        )
        self.admin = User.objects.create_user(
            username="toast-admin",
            password="pass12345",
            role=User.Roles.ADMIN,
        )
        self.pm_esg = User.objects.create_user(
            username="toast-pmesg",
            password="pass12345",
            role=User.Roles.PM_ESG,
        )
        self.engineer = User.objects.create_user(
            username="toast-engineer",
            password="pass12345",
            role=User.Roles.ENGINEER,
        )
        self.backup = User.objects.create_user(
            username="toast-backup",
            password="pass12345",
            role=User.Roles.ENGINEER,
        )
        self.account = Account.objects.create(name="Toast Account")
        self.request_obj = Request.objects.create(
            requestor=self.requestor,
            account=self.account,
            account_manager="Toast Requestor",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.HIGH,
            engineer=self.engineer,
            backup_engineer=self.backup,
            assignment_revision=1,
        )

    def test_activity_compacts_only_unchanged_new_requests(self):
        Request.objects.filter(pk=self.request_obj.pk).update(due_date=date(2026, 12, 4))
        with self.captureOnCommitCallbacks(execute=True):
            queue_new_request_notifications(self.request_obj, actor_user=self.requestor)
        event = Notification.objects.get(recipient=self.admin, event_type=Notification.EventType.NEW_REQUEST)
        self.assertEqual(
            event.message,
            f"New High ticket {self.request_obj.reference_code} for Toast Account (Azure) "
            f"submitted by {event.actor}. Due Dec 04, 2026.",
        )
        self.client.force_login(self.admin)
        url = reverse("hub:notifications")
        empty = self.client.get(url, {"filter": "unread", "category": "mention"})
        self.assertContains(empty, "No notifications match these filters")
        self.assertNotContains(empty, "You are all caught up")
        activity = self.client.get(url)
        self.assertContains(activity, self.request_obj.reference_code, count=1)
        self.assertContains(activity, self.account.name, count=1)
        self.assertContains(activity, f"Submitted by {event.actor}")
        self.assertNotContains(activity, event.message)

        Request.objects.filter(pk=self.request_obj.pk).update(priority=Request.Priority.MEDIUM)
        self.assertContains(self.client.get(url), event.message)
        event.message = "Custom request details for the reviewer"
        event.save(update_fields=["message"])
        self.assertContains(self.client.get(url), event.message)

    def test_new_request_events_are_typed_and_idempotent(self):
        with self.captureOnCommitCallbacks(execute=True):
            queue_new_request_notifications(self.request_obj, actor_user=self.requestor)
        first_ids = set(
            Notification.objects.filter(
                event_type=Notification.EventType.NEW_REQUEST,
                related_request=self.request_obj,
            ).values_list("pk", flat=True)
        )
        with self.captureOnCommitCallbacks(execute=True):
            queue_new_request_notifications(self.request_obj, actor_user=self.requestor)

        events = Notification.objects.filter(
            event_type=Notification.EventType.NEW_REQUEST,
            related_request=self.request_obj,
        )
        self.assertEqual(set(events.values_list("pk", flat=True)), first_ids)
        self.assertTrue(events.filter(recipient=self.admin).exists())
        self.assertTrue(events.filter(recipient=self.pm_esg).exists())
        self.assertFalse(events.filter(recipient=self.requestor).exists())

    def test_assignment_events_deduplicate_and_exclude_actor(self):
        with self.captureOnCommitCallbacks(execute=True):
            queue_assignment_notifications(self.request_obj, actor_user=self.requestor)
        with self.captureOnCommitCallbacks(execute=True):
            queue_assignment_notifications(self.request_obj, actor_user=self.requestor)

        events = Notification.objects.filter(event_type=Notification.EventType.ASSIGNMENT)
        self.assertEqual(events.count(), 2)
        self.assertEqual(set(events.values_list("recipient_id", flat=True)), {self.engineer.pk, self.backup.pk})

        actor_request = Request.objects.create(
            requestor=self.requestor,
            account=self.account,
            account_manager="Toast Requestor",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            engineer=self.engineer,
            assignment_revision=1,
        )
        with self.captureOnCommitCallbacks(execute=True):
            queue_assignment_notifications(actor_request, actor_user=self.engineer)
        self.assertFalse(Notification.objects.filter(related_request=actor_request).exists())

    def test_toast_endpoint_baselines_then_returns_only_current_users_events(self):
        with self.captureOnCommitCallbacks(execute=True):
            queue_new_request_notifications(self.request_obj, actor_user=self.requestor)
        baseline_id = Notification.objects.filter(recipient=self.admin).get().pk
        self.client.force_login(self.admin)

        baseline = self.client.get(reverse("hub:notification-toast-data"))
        self.assertEqual(baseline.status_code, 200)
        self.assertEqual(baseline.json()["events"], [])
        self.assertEqual(baseline.json()["next_cursor"], baseline_id)

        newer = Notification.objects.create(
            recipient=self.admin,
            related_request=self.request_obj,
            event_type=Notification.EventType.NEW_REQUEST,
            event_key="toast-endpoint-newer",
            message=f"New request {self.request_obj.reference_code}",
        )
        response = self.client.get(reverse("hub:notification-toast-data"), {"cursor": baseline_id})
        payload = response.json()
        self.assertEqual([event["id"] for event in payload["events"]], [newer.pk])
        self.assertEqual(payload["events"][0]["reference_code"], self.request_obj.reference_code)
        self.assertEqual(
            payload["events"][0]["manage_url"],
            reverse("hub:notification-follow", args=[newer.pk]),
        )

    def test_toast_endpoint_excludes_read_events_and_does_not_replay_cursor(self):
        self.client.force_login(self.admin)
        read_event = Notification.objects.create(
            recipient=self.admin,
            related_request=self.request_obj,
            event_type=Notification.EventType.NEW_REQUEST,
            message="Already read request",
            is_read=True,
        )
        unread_event = Notification.objects.create(
            recipient=self.admin,
            related_request=self.request_obj,
            event_type=Notification.EventType.ASSIGNMENT,
            message="Unread assignment",
        )
        endpoint = reverse("hub:notification-toast-data")

        baseline = self.client.get(endpoint).json()
        self.assertEqual(baseline["events"], [])
        self.assertEqual(baseline["next_cursor"], unread_event.pk)

        payload = self.client.get(endpoint, {"cursor": read_event.pk - 1}).json()
        self.assertEqual([event["id"] for event in payload["events"]], [unread_event.pk])
        self.assertEqual(payload["next_cursor"], unread_event.pk)
        replay = self.client.get(endpoint, {"cursor": payload["next_cursor"]}).json()
        self.assertEqual(replay["events"], [])
        unread_event.refresh_from_db()
        self.assertFalse(unread_event.is_read)

    def test_toast_baseline_includes_read_events_without_replaying_old_unread(self):
        self.client.force_login(self.admin)
        Notification.objects.create(
            recipient=self.admin,
            related_request=self.request_obj,
            event_type=Notification.EventType.NEW_REQUEST,
            message="Old unread request",
        )
        latest = Notification.objects.create(
            recipient=self.admin,
            related_request=self.request_obj,
            event_type=Notification.EventType.ASSIGNMENT,
            message="Already read assignment",
            is_read=True,
        )
        endpoint = reverse("hub:notification-toast-data")
        baseline = self.client.get(endpoint).json()
        self.assertEqual(baseline["next_cursor"], latest.pk)
        self.assertEqual(self.client.get(endpoint, {"cursor": latest.pk}).json()["events"], [])

    def test_toast_endpoint_rejects_invalid_cursor_and_requires_login(self):
        anonymous = self.client.get(reverse("hub:notification-toast-data"))
        self.assertEqual(anonymous.status_code, 302)
        self.client.force_login(self.admin)
        invalid = self.client.get(reverse("hub:notification-toast-data"), {"cursor": "bad"})
        self.assertEqual(invalid.status_code, 400)

    def test_non_dashboard_page_initializes_global_live_toast_polling(self):
        event = Notification.objects.create(
            recipient=self.engineer,
            related_request=self.request_obj,
            event_type=Notification.EventType.ASSIGNMENT,
            event_key="global-toast-config",
            message=f"Assigned to {self.request_obj.reference_code}",
        )
        self.client.force_login(self.engineer)

        response = self.client.get(reverse("hub:notifications"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-notification-toast-config')
        self.assertContains(response, f'data-initial-cursor="{event.pk}"')
        self.assertContains(response, 'notification-toasts')
        self.assertRegex(response.content.decode(), r'notification-toasts(?:\.[a-f0-9]+)?\.js\?v=\d+')

    def test_engineer_completed_filter_orders_recent_first(self):
        engineer = User.objects.create_user(
            username="engineer_completed_order",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="engineer.completed@example.com",
        )

        older_request = Request.objects.create(
            requestor=self.requestor,
            account=self.account,
            account_manager="Regular Requestor",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            engineer=engineer,
            status=Request.Status.COMPLETED,
            end_date=timezone.now().date(),
            description="older completed request",
        )
        newer_request = Request.objects.create(
            requestor=self.requestor,
            account=self.account,
            account_manager="Regular Requestor",
            product_category="M365",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            engineer=engineer,
            status=Request.Status.COMPLETED,
            end_date=timezone.now().date(),
            description="newer completed request",
        )

        older_timestamp = timezone.now() - timedelta(days=2)
        newer_timestamp = timezone.now() - timedelta(days=1)
        Request.objects.filter(pk=older_request.pk).update(created_at=older_timestamp, updated_at=older_timestamp)
        Request.objects.filter(pk=newer_request.pk).update(created_at=newer_timestamp, updated_at=newer_timestamp)

        request = self.factory.get(reverse("hub:dashboard"), data={"metric_filter": "completed"})
        request.user = engineer

        view = DashboardView()
        view.setup(request)
        context = view.get_context_data()
        request_ids = [item.pk for item in context["requests"]]

        self.assertEqual(context["active_metric_filter"], "completed")
        self.assertEqual(request_ids, [newer_request.pk, older_request.pk])


class DashboardLiveDataViewTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.admin = User.objects.create_user(
            username="admin_live",
            password="pass12345",
            role=User.Roles.ADMIN,
            email="admin.live@example.com",
        )
        self.engineer = User.objects.create_user(
            username="engineer_live",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="engineer.live@example.com",
        )
        self.requestor = User.objects.create_user(
            username="requestor_live",
            password="pass12345",
            role=User.Roles.REQUESTOR,
            email="requestor.live@example.com",
        )
        self.account = Account.objects.create(name="Live Dashboard Account")
        self.request_obj = Request.objects.create(
            requestor=self.requestor,
            account=self.account,
            account_manager="Live Requestor",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            engineer=self.engineer,
            description="live dashboard request",
        )

    def test_non_admin_denied(self):
        request = self.factory.get(reverse("hub:dashboard-live"))
        request.user = self.engineer
        response = DashboardLiveDataView.as_view()(request)
        self.assertEqual(response.status_code, 403)
        payload = json.loads(response.content)
        self.assertFalse(payload["ok"])

    def test_admin_receives_rows_and_metrics(self):
        request = self.factory.get(reverse("hub:dashboard-live"))
        request.user = self.admin
        response = DashboardLiveDataView.as_view()(request)
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["changed"])
        self.assertIn(self.request_obj.reference_code, payload["html_rows"])
        self.assertIn(f'data-engineer-id="{self.engineer.pk}"', payload["html_rows"])
        self.assertIn('class="table-cell-nowrap engineer-filter-cell"', payload["html_rows"])
        self.assertIn('aria-pressed="false"', payload["html_rows"])
        self.assertIn("dashboard-live-metrics", payload["html_metrics"])
        self.assertNotIn("html_status_pills", payload)
        self.assertTrue(payload["version"])

    def test_unchanged_version_short_circuits(self):
        version = DashboardView._admin_dashboard_live_version(self.admin)
        request = self.factory.get(reverse("hub:dashboard-live"), data={"version": version})
        request.user = self.admin
        response = DashboardLiveDataView.as_view()(request)
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["changed"])
        self.assertEqual(payload["version"], version)
        self.assertNotIn("html_rows", payload)

    def test_soft_delete_removes_row_from_live_payload(self):
        Request.objects.filter(pk=self.request_obj.pk).update(
            is_deleted=True,
            deleted_at=timezone.now(),
            updated_at=timezone.now(),
        )
        request = self.factory.get(reverse("hub:dashboard-live"))
        request.user = self.admin
        response = DashboardLiveDataView.as_view()(request)
        payload = json.loads(response.content)
        self.assertTrue(payload["ok"])
        self.assertNotIn(self.request_obj.reference_code, payload["html_rows"])

    def test_completed_metric_filter_applied(self):
        self.request_obj.status = Request.Status.COMPLETED
        self.request_obj.end_date = timezone.now().date()
        self.request_obj.save(update_fields=["status", "end_date", "updated_at"])
        request = self.factory.get(
            reverse("hub:dashboard-live"),
            data={"metric_filter": "completed"},
        )
        request.user = self.admin
        response = DashboardLiveDataView.as_view()(request)
        payload = json.loads(response.content)
        self.assertTrue(payload["ok"])
        self.assertIn(self.request_obj.reference_code, payload["html_rows"])
        self.assertGreaterEqual(payload["request_count"], 1)

    def test_search_finds_requests_beyond_row_limit_and_metric_filter(self):
        older = Request.objects.create(
            requestor=self.requestor,
            account=Account.objects.create(name="Zyxwv Unique Account"),
            account_manager="Live Requestor",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            engineer=self.engineer,
            status=Request.Status.COMPLETED,
            end_date=timezone.now().date(),
            description="old finished request",
        )
        with patch.object(DashboardView, "LIST_ROW_LIMIT", 1):
            request = self.factory.get(reverse("hub:dashboard-live"), data={"q": "zyxwv"})
            request.user = self.admin
            payload = json.loads(DashboardLiveDataView.as_view()(request).content)
            unfiltered = self.factory.get(reverse("hub:dashboard-live"))
            unfiltered.user = self.admin
            unfiltered_payload = json.loads(DashboardLiveDataView.as_view()(unfiltered).content)

        self.assertIn(older.reference_code, payload["html_rows"])
        self.assertNotIn(self.request_obj.reference_code, payload["html_rows"])
        self.assertEqual(payload["total_count"], 1)
        self.assertEqual(payload["search_query"], "zyxwv")
        self.assertNotIn(older.reference_code, unfiltered_payload["html_rows"])

    def test_search_matches_people_and_requires_all_terms(self):
        request = self.factory.get(reverse("hub:dashboard-live"), data={"q": "engineer_live live"})
        request.user = self.admin
        payload = json.loads(DashboardLiveDataView.as_view()(request).content)
        self.assertIn(self.request_obj.reference_code, payload["html_rows"])

        request = self.factory.get(reverse("hub:dashboard-live"), data={"q": "engineer_live nomatchterm"})
        request.user = self.admin
        payload = json.loads(DashboardLiveDataView.as_view()(request).content)
        self.assertNotIn(self.request_obj.reference_code, payload["html_rows"])
        self.assertEqual(payload["total_count"], 0)


class OnHoldRoleTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.requestor = User.objects.create_user(
            username="requestor_onhold",
            password="pass12345",
            role=User.Roles.REQUESTOR,
            email="requestor.onhold@example.com",
        )
        self.engineer = User.objects.create_user(
            username="engineer_active",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="engineer.active@example.com",
        )
        self.on_hold_engineer = User.objects.create_user(
            username="engineer_onhold",
            password="pass12345",
            role=User.Roles.ON_HOLD,
            email="engineer.onhold@example.com",
        )
        self.account = Account.objects.create(name="On Hold Account")

    def test_new_request_form_excludes_on_hold_engineers_from_assignment_choices(self):
        form = RequestForm(actor_role=User.Roles.REQUESTOR)
        engineer_ids = set(form.fields["engineer"].queryset.values_list("id", flat=True))

        self.assertIn(self.engineer.pk, engineer_ids)
        self.assertNotIn(self.on_hold_engineer.pk, engineer_ids)

    def test_edit_request_form_keeps_current_on_hold_assignee_visible(self):
        request_obj = Request.objects.create(
            requestor=self.requestor,
            account=self.account,
            account_manager="Requestor On Hold",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            engineer=self.on_hold_engineer,
        )

        form = RequestForm(instance=request_obj, actor_role=User.Roles.REQUESTOR)
        engineer_ids = set(form.fields["engineer"].queryset.values_list("id", flat=True))

        self.assertIn(self.on_hold_engineer.pk, engineer_ids)

    def test_on_hold_user_dashboard_shows_assigned_requests(self):
        assigned_request = Request.objects.create(
            requestor=self.requestor,
            account=self.account,
            account_manager="Requestor On Hold",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            engineer=self.on_hold_engineer,
        )
        other_request = Request.objects.create(
            requestor=self.requestor,
            account=self.account,
            account_manager="Requestor On Hold",
            product_category="M365",
            engagement_type=Request.Engagement.TRAINING,
            priority=Request.Priority.MEDIUM,
            engineer=self.engineer,
        )

        request = self.factory.get(reverse("hub:dashboard"))
        request.user = self.on_hold_engineer

        view = DashboardView()
        view.setup(request)
        context = view.get_context_data()
        request_ids = {item.pk for item in context["requests"]}

        self.assertEqual(context["role"], User.Roles.ENGINEER)
        self.assertIn(assigned_request.pk, request_ids)
        self.assertNotIn(other_request.pk, request_ids)

    def test_on_hold_user_can_manage_previously_assigned_request(self):
        request_obj = Request.objects.create(
            requestor=self.requestor,
            account=self.account,
            account_manager="Requestor On Hold",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            engineer=self.on_hold_engineer,
        )

        request = self.factory.get(reverse("hub:request-manage-collab", args=[request_obj.pk]))
        request.user = self.on_hold_engineer

        view = RequestCollaborativeManageView()
        view.setup(request, pk=request_obj.pk)
        view.kwargs = {"pk": request_obj.pk}

        self.assertEqual(view.get_object(), request_obj)

    def test_on_hold_assignee_gets_read_only_request_management(self):
        request_obj = Request.objects.create(
            requestor=self.requestor,
            account=self.account,
            account_manager="Requestor On Hold",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            engineer=self.on_hold_engineer,
        )
        self.client.force_login(self.on_hold_engineer)
        url = reverse("hub:request-manage-collab", args=[request_obj.pk])

        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertTrue(page.context["request_read_only"])
        self.assertIsNone(page.context["status_form"])

        update = self.client.post(url, {"form_type": "details", "status": Request.Status.COMPLETED})
        self.assertEqual(update.status_code, 403)
        request_obj.refresh_from_db()
        self.assertEqual(request_obj.status, Request.Status.ONGOING)

    def test_on_hold_user_cannot_delete_activity_logs(self):
        request_obj = Request.objects.create(
            requestor=self.requestor,
            account=self.account,
            account_manager="Requestor On Hold",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            engineer=self.on_hold_engineer,
        )
        log = EngineerActivityLog.objects.create(
            engineer=self.on_hold_engineer,
            account=self.account,
            request=request_obj,
            request_date=date(2026, 1, 5),
            actual_hours=Decimal("1.00"),
            details="Historical on-hold activity.",
        )
        self.client.force_login(self.on_hold_engineer)

        response = self.client.post(reverse("hub:activity-log-delete", args=[log.pk]))

        self.assertEqual(response.status_code, 403)
        self.assertTrue(EngineerActivityLog.objects.filter(pk=log.pk).exists())


class RequestActivityLogEditModalTests(TestCase):
    def setUp(self):
        self.requestor = User.objects.create_user(
            username="activity_modal_requestor",
            password="pass12345",
            role=User.Roles.REQUESTOR,
            email="activity.modal.requestor@example.com",
        )
        self.engineer = User.objects.create_user(
            username="activity_modal_engineer",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="activity.modal.engineer@example.com",
        )
        self.account = Account.objects.create(name="Activity Modal Account")
        self.request_obj = Request.objects.create(
            requestor=self.requestor,
            account=self.account,
            account_manager="Activity Modal Manager",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            engineer=self.engineer,
            description="Request for activity log editing modal test.",
        )
        self.activity_log = EngineerActivityLog.objects.create(
            engineer=self.engineer,
            account=self.account,
            request=self.request_obj,
            request_date=date.today(),
            activity_type=EngineerActivityLog.ActivityType.DEPLOYMENT,
            actual_hours=Decimal("2.50"),
            details="Fix deployment follow-up bug.",
            location=EngineerActivityLog.Location.OFFICE,
            is_billable=False,
            status=EngineerActivityLog.Status.IN_PROGRESS,
        )

    def test_add_activity_button_is_only_visible_to_engineer_and_admin(self):
        url = reverse("hub:request-manage-collab", args=[self.request_obj.pk])
        for role in User.Roles.values:
            with self.subTest(role=role):
                actor = self.engineer if role in {"engineer", "on_hold"} else self.requestor
                actor.role = role
                actor.save(update_fields=["role"])
                self.client.force_login(actor)
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                if role in {"engineer", "admin"}:
                    self.assertContains(response, "Add Activity Logs", count=1)
                    summary = response.content.decode().partition("Related Activity Logs")[2].partition("</summary>")[0]
                    target = reverse("hub:activity-logs") + f"?request={self.request_obj.pk}"
                    self.assertIn(f'href="{target}"', summary)
                    self.assertIn("Add Activity Logs", summary)
                else:
                    self.assertNotContains(response, "Add Activity Logs")

    def test_activity_split_uses_filtered_totals_across_pages_and_preserves_edit_context(self):
        self.client.force_login(self.engineer)
        self.activity_log.request_date = date(2026, 1, 1)
        self.activity_log.save()
        EngineerActivityLog.objects.bulk_create([
            EngineerActivityLog(engineer=self.engineer, account=self.account, request_date=day,
                                actual_hours=Decimal("0.25"), is_billable=True, location="office")
            for day in [date(2026, 1, 2)] * 50 + [date(2026, 2, 1)]
        ])
        url = reverse("hub:activity-logs")
        page = self.client.get(url, {"month": "2026-01", "page": 2})
        self.assertContains(page, "83% billable")
        self.assertContains(page, "17% non-billable")
        self.assertContains(page, f'?edit={self.activity_log.pk}&amp;month=2026-01&amp;page=2')
        self.assertContains(page, reverse("hub:request-manage-collab", args=[self.request_obj.pk]))
        self.assertNotContains(page, reverse("hub:activity-log-delete", args=[self.activity_log.pk]))
        empty = self.client.get(url, {"month": "2026-03"})
        self.assertContains(empty, "No hours logged")
        self.assertContains(empty, "No entries this month")
        self.assertNotContains(empty, "% billable")

    def test_activity_page_and_creation_only_allow_engineer_and_admin(self):
        payload = {
            "request_date": date.today().isoformat(),
            "request": self.request_obj.pk,
            "activity_type": EngineerActivityLog.ActivityType.DEPLOYMENT,
            "actual_hours": "1.25",
            "details": "Role-restricted activity creation.",
            "location": EngineerActivityLog.Location.OFFICE,
            "is_billable": "false",
            "status": EngineerActivityLog.Status.COMPLETED,
        }
        url = reverse("hub:activity-logs")
        for role in User.Roles.values:
            with self.subTest(role=role):
                self.engineer.role = role
                self.engineer.save(update_fields=["role"])
                self.client.force_login(self.engineer)
                page = self.client.get(url, {"request": self.request_obj.pk})
                before = EngineerActivityLog.objects.count()
                response = self.client.post(url, payload)
                if role in {"engineer", "admin"}:
                    self.assertEqual(page.status_code, 200)
                    self.assertEqual(response.status_code, 302)
                    self.assertEqual(EngineerActivityLog.objects.count(), before + 1)
                else:
                    self.assertEqual(page.status_code, 403)
                    self.assertEqual(response.status_code, 403)
                    self.assertEqual(EngineerActivityLog.objects.count(), before)

    def test_admin_activity_page_can_prefill_and_log_another_engineers_request(self):
        self.requestor.role = User.Roles.ADMIN
        self.requestor.save(update_fields=["role"])
        self.client.force_login(self.requestor)
        response = self.client.get(
            reverse("hub:activity-logs"), {"request": self.request_obj.pk}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["form"].initial["request"], self.request_obj.pk)
        self.assertIn(self.request_obj, response.context["form"].fields["request"].queryset)
        response = self.client.post(reverse("hub:activity-logs"), {
            "request_date": date.today().isoformat(),
            "request": self.request_obj.pk,
            "activity_type": EngineerActivityLog.ActivityType.DEPLOYMENT,
            "actual_hours": "1.25",
            "details": "Admin activity for an assigned request.",
            "location": EngineerActivityLog.Location.OFFICE,
            "is_billable": "false",
            "status": EngineerActivityLog.Status.COMPLETED,
        })
        self.assertRedirects(response, reverse("hub:activity-logs"))
        self.assertTrue(EngineerActivityLog.objects.filter(
            request=self.request_obj, engineer=self.requestor,
            details="Admin activity for an assigned request.",
        ).exists())

    def test_manage_request_rejects_activity_creation_for_other_roles(self) -> None:
        """Reject activity creation from roles without access to the management action."""
        url = reverse("hub:request-manage-collab", args=[self.request_obj.pk])
        for role in ("requestor", "requestor_ess", "pm_ess", "pm_esg", "on_hold"):
            with self.subTest(role=role):
                actor = self.engineer if role == "on_hold" else self.requestor
                actor.role = role
                actor.save(update_fields=["role"])
                self.client.force_login(actor)
                before = EngineerActivityLog.objects.count()
                response = self.client.post(url, {"form_type": "activity_log"})
                self.assertEqual(response.status_code, 403)
                self.assertEqual(EngineerActivityLog.objects.count(), before)

    def test_manage_request_shows_edit_activity_modal_for_selected_log(self):
        self.client.force_login(self.engineer)

        response = self.client.get(
            reverse("hub:request-manage-collab", args=[self.request_obj.pk]),
            {"edit_activity": self.activity_log.pk},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Edit Activity Report")
        self.assertContains(response, 'id="activity-log-form"')
        self.assertContains(response, 'name="form_type" value="activity_log"')
        self.assertContains(response, f'name="log_id" value="{self.activity_log.pk}"')

    def _activity_data(self, **overrides):
        return {
            "form_type": "activity_log",
            "request": self.request_obj.pk,
            "request_date": self.activity_log.request_date.isoformat(),
            "activity_type": self.activity_log.activity_type,
            "actual_hours": "1.25",
            "details": "Updated activity details",
            "location": self.activity_log.location,
            "is_billable": "false",
            "status": EngineerActivityLog.Status.COMPLETED,
            **overrides,
        }

    def test_collaborators_cannot_open_or_submit_an_activity_edit(self):
        url = reverse("hub:request-manage-collab", args=[self.request_obj.pk])
        backup = User.objects.create_user(username="activity-backup-viewer", role=User.Roles.ENGINEER)
        Request.objects.filter(pk=self.request_obj.pk).update(backup_engineer=backup)
        for actor, role in (
            (self.requestor, User.Roles.REQUESTOR),
            (self.requestor, User.Roles.REQUESTOR_ESS),
            (self.requestor, User.Roles.PM_ESS),
            (backup, User.Roles.ENGINEER),
        ):
            with self.subTest(role=role):
                actor.role = role
                actor.save(update_fields=["role"])
                self.client.force_login(actor)
                with self.subTest(method="GET"):
                    page = self.client.get(url, {"edit_activity": self.activity_log.pk})
                    self.assertEqual(page.status_code, 200)
                    self.assertIsNone(page.context["editing_activity_log"])
                    self.assertIsNone(page.context["activity_form"])
                with self.subTest(method="POST"):
                    response = self.client.post(url, {"form_type": "activity_log", "log_id": self.activity_log.pk})
                    self.assertRedirects(response, url, fetch_redirect_response=False)
        self.activity_log.refresh_from_db()
        self.assertEqual(self.activity_log.actual_hours, Decimal("2.50"))

    def test_authorized_activity_edits_keep_the_original_author(self):
        url = reverse("hub:request-manage-collab", args=[self.request_obj.pk])
        for actor, role in (
            (self.engineer, User.Roles.ENGINEER),
            (self.engineer, User.Roles.ON_HOLD),
            (self.requestor, User.Roles.ADMIN),
            (self.requestor, User.Roles.PM_ESG),
        ):
            with self.subTest(role=role):
                actor.role = role
                actor.save(update_fields=["role"])
                self.client.force_login(actor)
                page = self.client.get(url, {"edit_activity": self.activity_log.pk})
                self.assertEqual(page.status_code, 200)
                self.assertEqual(page.context["editing_activity_log"], self.activity_log)
                details = f"Activity reviewed by {role}"
                response = self.client.post(url, self._activity_data(log_id=self.activity_log.pk, details=details))
                self.assertRedirects(response, url, fetch_redirect_response=False)
                self.activity_log.refresh_from_db()
                self.assertEqual(self.activity_log.engineer_id, self.engineer.pk)
                self.assertEqual(self.activity_log.details, details)

    def test_activity_edit_selection_is_scoped_to_the_current_request(self):
        other_request = Request.objects.create(
            requestor=self.requestor,
            account=self.account,
            account_manager="Other request manager",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
        )
        self.requestor.role = User.Roles.ADMIN
        self.requestor.save(update_fields=["role"])
        self.client.force_login(self.requestor)
        url = reverse("hub:request-manage-collab", args=[other_request.pk])
        page = self.client.get(url, {"edit_activity": self.activity_log.pk})
        self.assertEqual(page.status_code, 200)
        self.assertIsNone(page.context["activity_form"])
        response = self.client.post(url, {"form_type": "activity_log", "log_id": self.activity_log.pk})
        self.assertRedirects(response, url, fetch_redirect_response=False)

    def test_backup_engineer_activity_is_attributed_to_the_actor(self):
        backup = User.objects.create_user(username="activity-backup-author", role=User.Roles.ENGINEER)
        Request.objects.filter(pk=self.request_obj.pk).update(backup_engineer=backup)
        self.client.force_login(backup)
        url = reverse("hub:request-manage-collab", args=[self.request_obj.pk])
        response = self.client.post(url, self._activity_data())

        self.assertRedirects(response, url, fetch_redirect_response=False)
        log = self.request_obj.activity_logs.get(details="Updated activity details")
        self.assertEqual(log.engineer_id, backup.pk)
        self.assertEqual(log.account_id, self.account.pk)

    def test_admin_collaborative_activity_retains_assignee_attribution(self):
        self.requestor.role = User.Roles.ADMIN
        self.requestor.save(update_fields=["role"])
        self.client.force_login(self.requestor)
        url = reverse("hub:request-manage-collab", args=[self.request_obj.pk])
        response = self.client.post(url, self._activity_data())

        self.assertRedirects(response, url, fetch_redirect_response=False)
        log = self.request_obj.activity_logs.get(details="Updated activity details")
        self.assertEqual(log.engineer_id, self.engineer.pk)


class SqrSubmissionAccountManagerTests(TestCase):
    def test_hp_account_manager_is_available_and_accepted(self):
        name = "Maria Hilda C. Mallillin"
        form = SqrSubmissionForm()
        member_map = json.loads(
            form.fields["customer_company"].widget.attrs["data-member-map"]
        )

        self.assertIn(name, member_map["HP"])
        self.assertEqual(sum(name in members for members in member_map.values()), 1)
        self.assertIn((name, name), form.fields["customer_contact"].choices)
        self.assertEqual(form.fields["customer_contact"].clean(name), name)


class SqrApprovalEmailTemplateTests(TestCase):
    def setUp(self) -> None:
        """Create the submission and recipients for approval email previews."""
        self.engineer = User.objects.create_user(
            username="sqr_approval_engineer",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="sqr.approval.engineer@example.com",
            first_name="SQR",
            last_name="Engineer",
        )
        self.pm = User.objects.create_user(
            username="sqr_approval_pm",
            password="pass12345",
            role=User.Roles.PM_ESG,
            email="sqr.approval.pm@example.com",
            first_name="SQR",
            last_name="PM",
        )
        self.submission = SqrSubmission.objects.create(
            engineer=self.engineer,
            pm_esg_reviewer=self.pm,
            customer_name="Acme Systems",
            customer_company="Acme",
            customer_contact="Jane Customer",
            project_title="Cloud Migration",
            project_details="Infrastructure assessment, migration planning, support handoff",
            sse_manhrs=Decimal(20),
            pm_manhrs=Decimal(8),
            sse_amount=Decimal("40000.00"),
            pm_amount=Decimal("24000.00"),
            managed_support_amount=Decimal("15000.00"),
            quotation_total_price=Decimal("79000.00"),
            validity_due_date=date(2026, 12, 31),
            reviewed_at=datetime(2026, 9, 4, 0, 0, tzinfo=UTC),
        )

    def test_approval_body_includes_requested_summary_sections(self):
        lines = _build_sqr_approval_body_lines(self.submission, "sqr_engineer")
        text = "\n".join(lines)

        self.assertIn("Submitted SQR is now approved, please refer to the ff. details below.", text)
        self.assertIn(f"SQR ID : {self.submission.reference_code}", text)
        self.assertIn("Customer Name : Acme Systems", text)
        self.assertIn("Service Description : Cloud Migration", text)
        self.assertIn("Account Manager : Jane Customer", text)
        self.assertIn("Scope of Services : Infrastructure assessment, migration planning, support handoff", text)
        self.assertIn("Add-On Service : Systems Support & Maintenance Service - 1 Year", text)
        self.assertIn("Quantity: 1 Lot", text)
        self.assertIn("Approval Date : September 04, 2026", text)
        self.assertIn("Quotation Validity Until: December 31, 2026", text)
        self.assertIn("Professional Services Investment Summary", text)
        self.assertNotIn("**Professional Services Investment Summary**", text)
        self.assertIn("Project Implementation: PHP 40,000.00", text)
        self.assertIn("Project Management: PHP 24,000.00", text)
        self.assertIn("Systems Support & Maintenance Service - 1 Year (Optional): PHP 15,000.00", text)
        self.assertIn("Total Professional Services Investment: PHP 79,000.00", text)
        self.assertNotIn("**Total Professional Services Investment: PHP 79,000.00**", text)

        html = _build_sqr_approval_html(self.submission, "sqr_engineer")
        self.assertIn('font-weight:700;">Professional Services Investment Summary</span>', html)
        self.assertIn('<b>Total Professional Services Investment</b>', html)

    @override_settings(DEBUG=True)
    def test_formatted_preview_and_compose_preserve_saved_approval(self):
        from urllib.parse import parse_qs, urlsplit

        self.submission.status = SqrSubmission.Status.APPROVED
        self.submission.save(update_fields=["status"])
        self.client.force_login(self.pm)
        response = self.client.get(reverse("hub:sqr-approval-email-formatted-draft", args=[self.submission.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "hub/sqr_approval_preview.html")
        self.assertContains(response, "Copy formatted body")
        self.assertContains(response, "sandbox=\"\"")
        self.assertContains(response, "sqr_approval_preview.js")
        compose = urlsplit(response.context["compose_url"])
        self.assertEqual(compose.scheme, "mailto")
        self.assertNotIn("body", parse_qs(compose.query))
        self.assertEqual(parse_qs(compose.query)["subject"], [response.context["email_subject"]])
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, SqrSubmission.Status.APPROVED)
        self.assertIn("no-store", response["Cache-Control"])

    @override_settings(DEBUG=True)
    def test_preview_offers_mailto_with_plain_text_body_unless_too_long(self) -> None:
        """Offer a plain-text mailto draft only when the message fits."""
        from urllib.parse import parse_qs, unquote, urlsplit

        self.submission.status = SqrSubmission.Status.APPROVED
        self.submission.save(update_fields=["status"])
        self.client.force_login(self.pm)
        url = reverse("hub:sqr-approval-email-formatted-draft", args=[self.submission.pk])
        response = self.client.get(url)
        body_url = response.context["compose_body_url"]
        self.assertContains(response, 'data-body-href="mailto:')
        self.assertEqual(urlsplit(body_url).scheme, "mailto")
        self.assertIn("%0D%0A", body_url)
        body = parse_qs(urlsplit(body_url).query)["body"][0]
        self.assertIn("SQR Approval Advisory", body)
        self.assertIn("Total Professional Services Investment: PHP 79,000.00", unquote(body))
        self.assertNotIn("body", parse_qs(urlsplit(response.context["compose_url"]).query))

        with patch("hub.views.SQR_APPROVAL_MAILTO_BODY_URL_LIMIT", 100):
            response = self.client.get(url)
        self.assertEqual(response.context["compose_body_url"], "")
        self.assertNotContains(response, "data-body-href")
        from cryptography.fernet import Fernet

        self.submission.status = SqrSubmission.Status.APPROVED
        self.submission.save(update_fields=["status"])
        self.client.force_login(self.pm)
        url = reverse("hub:sqr-approval-email-formatted-draft", args=[self.submission.pk])
        microsoft = reverse("hub:sqr-approval-email-microsoft", args=[self.submission.pk])
        self.assertEqual(microsoft, f"/sqr/{self.submission.pk}/approval-email/microsoft/")
        self.assertEqual(reverse("hub:sqr-outlook-callback"), "/sqr/outlook/callback/")

        with override_settings(SQR_OUTLOOK_CLIENT_ID=""):
            response = self.client.get(url)
        self.assertEqual(response.context["microsoft_draft_url"], "")
        self.assertNotContains(response, 'id="sqr-email-microsoft"')

        configured = {
            "SQR_OUTLOOK_TENANT_ID": "11111111-1111-1111-1111-111111111111",
            "SQR_OUTLOOK_CLIENT_ID": "22222222-2222-2222-2222-222222222222",
            "SQR_OUTLOOK_CLIENT_SECRET": "test-client-secret",
            "SQR_OUTLOOK_REDIRECT_URI": "https://example.com/sqr/outlook/callback/",
            "SQR_OUTLOOK_TOKEN_KEY": Fernet.generate_key().decode(),
            "SESSION_ENGINE": "django.contrib.sessions.backends.db",
        }
        with override_settings(**configured):
            response = self.client.get(url)
            resumed = self.client.get(url + "?outlook=1")
        self.assertEqual(response.context["microsoft_draft_url"], microsoft)
        self.assertContains(response, 'id="sqr-email-microsoft"')
        self.assertContains(response, f'action="{microsoft}"')
        self.assertContains(response, "csrfmiddlewaretoken")
        self.assertNotContains(response, 'data-autostart="true"')
        self.assertContains(resumed, 'data-autostart="true"')
        self.assertContains(response, "Copy formatted body")

    def test_eml_retains_unsent_html_and_plain_text_parts(self):
        import base64
        from email import policy
        from email.parser import BytesParser

        from hub.views import _build_sqr_approval_mime_message

        context = _get_sqr_approval_email_context(self.submission)
        mime = _build_sqr_approval_mime_message(context, self.pm.email, mark_as_unsent=True)
        message = BytesParser(policy=policy.default).parsebytes(base64.b64decode(mime))
        self.assertEqual(message["X-Unsent"], "1")
        html_part = message.get_body(preferencelist=("html",)).get_content()
        plain_part = message.get_body(preferencelist=("plain",)).get_content()
        for body in (html_part, plain_part):
            self.assertIn("SQR Approval Advisory", body)
            self.assertIn("Next steps", body)
            self.assertIn("PHP 79,000.00", body)
        self.assertIn("cid:", html_part)

    def test_preview_requires_approved_status_and_assigned_reviewer(self):
        self.client.force_login(self.pm)
        url = reverse("hub:sqr-approval-email-formatted-draft", args=[self.submission.pk])
        self.assertEqual(self.client.get(url).status_code, 302)
        self.submission.status = SqrSubmission.Status.APPROVED
        self.submission.save(update_fields=["status"])
        self.client.force_login(self.engineer)
        self.assertEqual(self.client.get(url).status_code, 302)

    def test_email_summary_escapes_values_and_omits_absent_maintenance(self):
        self.submission.customer_name = '<script>alert("customer")</script>'
        self.submission.managed_support_amount = None
        self.submission.discount_rate = 10
        self.submission.documentation_links = "https://example.com/docs?a=1&b=2\njavascript:alert(1)"
        markup = _build_sqr_approval_html(self.submission, "Engineer <Name>")
        text = "\n".join(_build_sqr_approval_body_lines(self.submission, "Engineer <Name>"))
        self.assertIn("&lt;script&gt;", markup)
        self.assertNotIn('<script>', markup)
        self.assertIn("Engineer &lt;Name&gt;", markup)
        self.assertIn("Discount (10%)", markup)
        self.assertIn("PHP 57,600.00", markup)
        self.assertIn("PHP 2,000.00", markup)
        self.assertIn("https://example.com/docs?a=1&amp;b=2", markup)
        self.assertNotIn("javascript:alert", markup)
        self.assertNotIn("Included Services:", markup)
        self.assertNotIn("Included Services:", text)
        self.assertNotIn("**TERMS", text)
        self.assertIn("Next steps", markup)
        self.assertIn("Next steps", text)

    def test_approval_recipients_include_assigned_account_manager(self):
        User.objects.create_user(
            username="jimlyn",
            password="pass12345",
            role=User.Roles.REQUESTOR,
            email="JimlynE@phildata.com",
            first_name="Jimlyn",
            last_name="Espinosa",
        )
        self.submission.customer_contact = "Jimlyn Espinosa"
        self.submission.save(update_fields=["customer_contact"])

        context = _get_sqr_approval_email_context(self.submission)

        self.assertEqual(
            context["recipients"],
            [
                "sqr.approval.engineer@example.com",
                "JimlynE@phildata.com",
                "ESGRequestHub@phildata.com",
            ],
        )
        self.assertEqual(
            _resolve_sqr_account_manager_email(self.submission),
            "JimlynE@phildata.com",
        )

    def test_approval_acs_to_field_includes_assigned_account_manager(self):
        self.submission.customer_contact = "Jimlyn Espinosa"
        self.submission.save(update_fields=["customer_contact"])
        captured = {}

        class FakePoller:
            def result(self):
                return None

        class FakeEmailClient:
            def __init__(self, *_args, **_kwargs):
                pass

            @classmethod
            def from_connection_string(cls, *_args, **_kwargs):
                return cls()

            def begin_send(self, message):
                captured["message"] = message
                return FakePoller()

        with patch("hub.views.settings.ACS_EMAIL_CONNECTION_STRING", "endpoint=https://example/;accesskey=test"), \
             patch("hub.views.settings.ACS_EMAIL_SENDER", "noreply@example.com"), \
             patch.dict("sys.modules", {"azure.communication.email": type("mod", (), {"EmailClient": FakeEmailClient})}):
            _send_sqr_approved_email(self.submission, "SQR PM")

        self.assertEqual(
            captured["message"]["recipients"]["to"],
            [
                {"address": "sqr.approval.engineer@example.com"},
                {"address": "JimlynE@phildata.com"},
                {"address": "ESGRequestHub@phildata.com"},
            ],
        )


class SqrEngineerLinkedRequestAccessTests(TestCase):
    def setUp(self) -> None:
        """Create a linked request and users on both sides of its access boundary."""
        self.engineer = User.objects.create_user(
            username="sqr_link_owner",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="sqr.link.owner@example.com",
        )
        self.other_engineer = User.objects.create_user(
            username="sqr_link_request_assignee",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="sqr.link.assignee@example.com",
        )
        self.pm = User.objects.create_user(
            username="sqr_link_pm",
            password="pass12345",
            role=User.Roles.PM_ESG,
            email="sqr.link.pm@example.com",
            first_name="Linked",
            last_name="PM",
        )
        self.requestor = User.objects.create_user(
            username="sqr_link_requestor",
            password="pass12345",
            role=User.Roles.REQUESTOR,
            email="sqr.link.requestor@example.com",
        )
        self.account = Account.objects.create(name="SQR Linked Request Account")
        self.linked_request = Request.objects.create(
            requestor=self.requestor,
            account=self.account,
            account_manager="SQR Link Requestor",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            engineer=self.other_engineer,
        )
        self.submission = SqrSubmission.objects.create(
            linked_request=self.linked_request,
            engineer=self.engineer,
            pm_esg_reviewer=self.pm,
            customer_name="Linked Customer",
            customer_company="ESS",
            customer_contact="Linked Contact",
            project_title="Linked Project",
            project_details="Implementation",
            sse_manhrs=Decimal(20),
            documentation_links="https://example.com/doc",
            sqr_folder_link="https://example.com/sqr",
        )

    def test_engineer_can_open_request_linked_to_owned_sqr(self):
        request = RequestFactory().get(reverse("hub:request-manage-collab", args=[self.linked_request.pk]))
        request.user = self.engineer
        view = RequestCollaborativeManageView()
        view.setup(request, pk=self.linked_request.pk)
        view.kwargs = {"pk": self.linked_request.pk}

        self.assertEqual(view.get_object(), self.linked_request)

    def test_sqr_editor_advertises_only_supported_html_methods(self):
        self.client.force_login(self.engineer)
        response = self.client.options(reverse("hub:sqr-edit", args=[self.submission.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.headers["Allow"].split(", ")), {"GET", "POST", "HEAD", "OPTIONS"})

    def test_historical_sqr_grants_read_access_only(self):
        self.client.force_login(self.engineer)
        url = reverse("hub:request-manage-collab", args=[self.linked_request.pk])
        response = self.client.get(url)
        self.assertContains(response, self.submission.reference_code)
        self.assertContains(response, "Read-only request")
        for form_type in ("details", "status", "status_log", "activity_log"):
            with self.subTest(form_type=form_type):
                self.assertEqual(self.client.post(url, {"form_type": form_type}).status_code, 403)

    def test_only_superuser_can_permanently_remove_protected_sqrs(self):
        admin = User.objects.create_user(username="sqr-app-admin", role=User.Roles.ADMIN)
        root = User.objects.create_superuser(username="sqr-root", role=User.Roles.ADMIN)
        url = reverse("hub:sqr-delete", args=[self.submission.pk])
        for fields in (
            {"status": SqrSubmission.Status.APPROVED},
            {"proposal_status": SqrSubmission.ProposalStatus.CLOSED_LOST},
            {"revenue_status": SqrSubmission.RevenueStatus.BILLED},
            {"status": SqrSubmission.Status.FOR_REVISION},
        ):
            with self.subTest(fields=fields):
                SqrSubmission.objects.filter(pk=self.submission.pk).update(
                    status=SqrSubmission.Status.FOR_PROCESSING,
                    proposal_status=SqrSubmission.ProposalStatus.SUBMITTED_PENDING,
                    revenue_status=SqrSubmission.RevenueStatus.NOT_YET_BILLED,
                )
                SqrSubmission.objects.filter(pk=self.submission.pk).update(**fields)
                if fields.get("status") == SqrSubmission.Status.FOR_REVISION:
                    SqrSubmissionHistory.objects.create(
                        submission=self.submission, actor=self.pm, field="status",
                        old_values={"status": SqrSubmission.Status.APPROVED}, new_values=fields,
                    )
                for actor in (self.engineer, admin):
                    self.client.force_login(actor)
                    with patch.object(SqrSubmission, "delete", return_value=(0, {})):
                        for method in (self.client.get, self.client.post, self.client.delete):
                            self.assertEqual(method(url).status_code, 403)
        self.client.force_login(root)
        self.assertRedirects(self.client.post(url), reverse("hub:sqr"), fetch_redirect_response=False)
        self.assertFalse(SqrSubmission.objects.filter(pk=self.submission.pk).exists())

    def test_application_admin_cannot_replace_a_table_containing_protected_sqrs(self):
        self.submission.status = SqrSubmission.Status.APPROVED
        self.submission.save(update_fields=["status"])
        admin = User.objects.create_user(username="sqr-import-admin", role=User.Roles.ADMIN)
        self.client.force_login(admin)

        response = self.client.post(reverse("hub:sqr-import"))

        self.assertEqual(response.status_code, 403)
        self.assertTrue(SqrSubmission.objects.filter(pk=self.submission.pk).exists())

    def test_django_staff_with_delete_permission_cannot_delete_protected_sqr(self):
        from django.contrib.auth.models import Permission

        self.submission.status = SqrSubmission.Status.APPROVED
        self.submission.save(update_fields=["status"])
        staff = User.objects.create_user(username="sqr-staff", is_staff=True)
        staff.user_permissions.add(Permission.objects.get(content_type__app_label="hub", codename="delete_sqrsubmission"))
        self.client.force_login(staff)

        response = self.client.get(reverse("admin:hub_sqrsubmission_delete", args=[self.submission.pk]))

        self.assertEqual(response.status_code, 403)
        self.assertTrue(SqrSubmission.objects.filter(pk=self.submission.pk).exists())

    def test_protected_sqr_has_no_delete_action_in_tracker(self):
        self.submission.status = SqrSubmission.Status.APPROVED
        self.submission.save(update_fields=["status"])
        admin = User.objects.create_user(username="sqr-tracker-admin", role=User.Roles.ADMIN)
        self.client.force_login(admin)

        response = self.client.get(reverse("hub:sqr-prototype-data"), {"pk": self.submission.pk})

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["record"]["perms"]["delete"])

    def test_owner_can_still_delete_an_unprotected_sqr(self):
        SqrSubmissionHistory.objects.create(
            submission=self.submission, actor=self.pm, field="status",
            old_values={"status": SqrSubmission.Status.FOR_PROCESSING, "reviewed_at": None},
            new_values={"status": SqrSubmission.Status.ON_HOLD, "validity_due_date": None, "revenue_date": ""},
        )
        self.client.force_login(self.engineer)
        url = reverse("hub:sqr-delete", args=[self.submission.pk])
        self.assertRedirects(self.client.post(url), reverse("hub:sqr"), fetch_redirect_response=False)
        self.assertFalse(SqrSubmission.objects.filter(pk=self.submission.pk).exists())

    def test_django_staff_cannot_edit_protection_fields_on_approved_sqr(self):
        from django.contrib.auth.models import Permission

        self.submission.status = SqrSubmission.Status.APPROVED
        self.submission.save(update_fields=["status"])
        staff = User.objects.create_user(username="sqr-edit-staff", is_staff=True)
        staff.user_permissions.add(Permission.objects.get(content_type__app_label="hub", codename="change_sqrsubmission"))
        self.client.force_login(staff)

        response = self.client.get(reverse("admin:hub_sqrsubmission_change", args=[self.submission.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("status", response.context["adminform"].form.fields)
        self.assertIn("remarks", response.context["adminform"].form.fields)

    def test_django_staff_cannot_remove_protected_sqr_history(self):
        from django.contrib.auth.models import Permission

        self.submission.status = SqrSubmission.Status.FOR_REVISION
        self.submission.save(update_fields=["status"])
        entry = SqrSubmissionHistory.objects.create(
            submission=self.submission, actor=self.pm, field="status",
            old_values={"status": SqrSubmission.Status.APPROVED},
            new_values={"status": SqrSubmission.Status.FOR_REVISION},
        )
        staff = User.objects.create_user(username="sqr-history-staff", is_staff=True)
        staff.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="hub", codename__in=["view_sqrsubmissionhistory", "delete_sqrsubmissionhistory"],
        ))
        self.client.force_login(staff)

        response = self.client.get(reverse("admin:hub_sqrsubmissionhistory_delete", args=[entry.pk]))

        self.assertEqual(response.status_code, 403)
        self.assertTrue(SqrSubmissionHistory.objects.filter(pk=entry.pk).exists())

    def test_engineer_can_save_own_sqr_with_preserved_linked_request(self):
        self.client.force_login(self.engineer)

        response = self.client.post(
            reverse("hub:sqr-edit", args=[self.submission.pk]),
            data={
                "linked_request": str(self.linked_request.pk),
                "customer_company": "ESS",
                "customer_contact": "Linked Contact",
                "pm_esg_reviewer": str(self.pm.pk),
                "customer_name": "Linked Customer Updated",
                "project_title": "Linked Project Updated",
                "project_details": "Implementation",
                "sse_manhrs": "20",
                "sqr_folder_link": "https://example.com/sqr",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.linked_request, self.linked_request)
        self.assertEqual(self.submission.customer_name, "Linked Customer Updated")


class SqrInlineUndoTests(TestCase):
    def setUp(self) -> None:
        """Create the linked request and submission used by inline edit and undo tests."""
        self.engineer = User.objects.create_user(
            username="sqr_engineer",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="sqr.engineer@example.com",
        )
        self.pm = User.objects.create_user(
            username="sqr_pm",
            password="pass12345",
            role=User.Roles.PM_ESG,
            email="sqr.pm@example.com",
            first_name="SQR",
            last_name="PM",
        )
        self.requestor = User.objects.create_user(
            username="sqr_requestor",
            password="pass12345",
            role=User.Roles.REQUESTOR,
            email="sqr.requestor@example.com",
        )
        self.account = Account.objects.create(name="SQR Undo Account")
        self.request_obj = Request.objects.create(
            requestor=self.requestor,
            account=self.account,
            account_manager="SQR Requestor",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            engineer=self.engineer,
        )
        self.submission = SqrSubmission.objects.create(
            linked_request=self.request_obj,
            engineer=self.engineer,
            pm_esg_reviewer=self.pm,
            customer_name="Undo Customer",
            customer_company="ESS",
            customer_contact="Undo Contact",
            project_title="Undo Project",
            project_details="Implementation",
            sse_manhrs=Decimal(20),
            documentation_links="https://example.com/doc",
            sqr_folder_link="https://example.com/sqr",
        )
        self.client.force_login(self.pm)

    def _inline_update(self, field, value):
        return self.client.post(
            reverse("hub:sqr-inline-update", args=[self.submission.pk]),
            data=json.dumps({"field": field, "value": value}),
            content_type="application/json",
        )

    def _undo(self, change):
        return self.client.post(reverse("hub:sqr-inline-undo", args=[self.submission.pk, change.pk]))

    @patch("hub.views._send_sqr_for_revision_email")
    def test_revision_submission_saves_comments_and_emails_assigned_engineer(self, send_email):
        response = self.client.post(
            reverse("hub:sqr-inline-update", args=[self.submission.pk]),
            data=json.dumps({
                "field": "status",
                "value": "for_revision",
                "review_notes": "Please revise the project scope.",
            }),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, SqrSubmission.Status.FOR_REVISION)
        self.assertEqual(self.submission.review_notes, "Please revise the project scope.")
        self.assertEqual(self.submission.reviewed_by, self.pm)
        send_email.assert_called_once()
        emailed_submission = send_email.call_args.args[0]
        self.assertEqual(emailed_submission.engineer, self.engineer)
        self.assertEqual(emailed_submission.review_notes, self.submission.review_notes)
        self.assertEqual(send_email.call_args.args[1], "SQR PM")
        self.assertTrue(SqrSubmissionChange.objects.filter(submission=self.submission, field="status").exists())

    def test_invalid_inline_values_are_rejected_without_writes(self) -> None:
        """Reject invalid inline tracker values without changing the stored submission."""
        self.client.raise_request_exception = False
        cases = (
            ("sse_manhrs", "-1"), ("pm_manhrs", "-1"),
            ("managed_support_amount", "-1"),
            ("discount_rate", "7"), ("discount_rate", "100"),
            ("pm_manhrs", "1.234"), ("pm_manhrs", "1000000.00"),
            ("sse_manhrs", "NaN"), ("pm_manhrs", "Infinity"),
            ("managed_support_amount", "NaN"), ("pm_manhrs", "not-a-number"),
            ("proposal_status", "unexpected"),
            ("discount_rate", 5.9), ("discount_rate", False),
            ("delivery_progress", 5.9), ("delivery_progress", True),
            ("assigned_pm", float(self.pm.pk) + 0.5),
        )
        for field, value in cases:
            with self.subTest(field=field, value=value):
                SqrSubmission.objects.filter(pk=self.submission.pk).update(
                    sse_manhrs=Decimal(20), pm_manhrs=Decimal(8),
                    sse_amount=Decimal(40000), pm_amount=Decimal(24000),
                    managed_support_amount=None, discount_rate=0,
                )
                original = SqrSubmission.objects.filter(pk=self.submission.pk).values().get()
                change_count = SqrSubmissionChange.objects.count()
                history_count = SqrSubmissionHistory.objects.count()

                response = self._inline_update(field, value)

                self.assertEqual(response.status_code, 400)
                self.assertFalse(response.json()["ok"])
                self.assertEqual(
                    SqrSubmission.objects.filter(pk=self.submission.pk).values().get(),
                    original,
                )
                self.assertEqual(SqrSubmissionChange.objects.count(), change_count)
                self.assertEqual(SqrSubmissionHistory.objects.count(), history_count)

    def test_non_finite_json_integer_inputs_are_rejected_without_writes(self):
        self.client.raise_request_exception = False
        original = SqrSubmission.objects.filter(pk=self.submission.pk).values().get()
        change_count = SqrSubmissionChange.objects.count()
        history_count = SqrSubmissionHistory.objects.count()
        for number in ("1e400", "-1e400", "NaN", "Infinity", "-Infinity"):
            with self.subTest(number=number):
                response = self.client.post(
                    reverse("hub:sqr-inline-update", args=[self.submission.pk]),
                    data=f'{{"field":"discount_rate","value":{number}}}',
                    content_type="application/json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertFalse(response.json()["ok"])
                self.assertEqual(
                    SqrSubmission.objects.filter(pk=self.submission.pk).values().get(),
                    original,
                )
                self.assertEqual(SqrSubmissionChange.objects.count(), change_count)
                self.assertEqual(SqrSubmissionHistory.objects.count(), history_count)

    def test_integral_json_numbers_preserve_valid_inline_updates(self):
        for field, value, expected in (
            ("discount_rate", 5.0, 5), ("delivery_progress", 50.0, 50),
            ("assigned_pm", float(self.pm.pk), self.pm.pk),
        ):
            with self.subTest(field=field):
                response = self._inline_update(field, value)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.json()["ok"])
                self.assertEqual(response.json()["field_value"], expected)

    def test_inline_update_creates_undo_change(self):
        response = self._inline_update("pm_manhrs", "16")

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertIn("undo_url", data)
        change = SqrSubmissionChange.objects.get(pk=data["change_id"])
        self.assertEqual(change.field, "pm_manhrs")
        self.assertEqual(change.old_values["pm_manhrs"], "8")
        self.assertEqual(change.new_values["pm_manhrs"], "16")
        self.assertEqual(change.old_values["pm_amount"], "24000")
        self.assertEqual(change.new_values["pm_amount"], "48000")

    def test_undo_restores_dependent_sse_values(self) -> None:
        """Restore derived SSE values along with the inline value being undone."""
        response = self._inline_update("sse_manhrs", "50")
        self.assertEqual(response.status_code, 200)
        change = SqrSubmissionChange.objects.get(pk=response.json()["change_id"])
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.sse_manhrs, Decimal(50))
        self.assertEqual(self.submission.pm_manhrs, Decimal(24))

        undo_response = self._undo(change)

        self.assertEqual(undo_response.status_code, 200)
        undo_data = undo_response.json()
        self.assertTrue(undo_data["ok"])
        self.assertTrue(undo_data["undone"])
        self.submission.refresh_from_db()
        change.refresh_from_db()
        self.assertEqual(self.submission.sse_manhrs, Decimal(20))
        self.assertEqual(self.submission.sse_amount, Decimal("40000.00"))
        self.assertEqual(self.submission.pm_manhrs, Decimal(8))
        self.assertEqual(self.submission.pm_amount, Decimal("24000.00"))
        self.assertIsNotNone(change.undone_at)
        self.assertEqual(change.undone_by, self.pm)

    def test_approval_response_offers_direct_microsoft_draft_when_configured(self) -> None:
        """Offer the direct Microsoft draft URL when Outlook is configured."""
        from cryptography.fernet import Fernet

        configured = {
            "SQR_OUTLOOK_TENANT_ID": "11111111-1111-1111-1111-111111111111",
            "SQR_OUTLOOK_CLIENT_ID": "22222222-2222-2222-2222-222222222222",
            "SQR_OUTLOOK_CLIENT_SECRET": "test-client-secret",
            "SQR_OUTLOOK_REDIRECT_URI": "https://example.com/sqr/outlook/callback/",
            "SQR_OUTLOOK_TOKEN_KEY": Fernet.generate_key().decode(),
            "SESSION_ENGINE": "django.contrib.sessions.backends.db",
        }
        with override_settings(**configured):
            response = self._inline_update("status", SqrSubmission.Status.APPROVED)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["approval_email_microsoft_url"],
            reverse("hub:sqr-approval-email-microsoft", args=[self.submission.pk]),
        )

    def test_approval_keeps_its_email_action_without_offering_undo(self):
        with override_settings(SQR_OUTLOOK_CLIENT_ID=""):
            response = self._inline_update("status", SqrSubmission.Status.APPROVED)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["approval_email_draft_url"], reverse("hub:sqr-approval-email-formatted-draft", args=[self.submission.pk]))
        self.assertNotIn("approval_email_microsoft_url", data)
        self.assertNotIn("undo_url", data)
        self.assertNotIn("undo_expires_at", data)
        self.assertIn("For Revision", data["workflow_side_effect_message"])
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.status, SqrSubmission.Status.APPROVED)
        self.assertIsNotNone(self.submission.reviewed_at)
        self.assertIsNotNone(self.submission.validity_due_date)

    def test_stale_undo_is_rejected(self) -> None:
        """Reject an undo token after another edit changes the submission."""
        response = self._inline_update("pm_manhrs", "16")
        self.assertEqual(response.status_code, 200)
        change = SqrSubmissionChange.objects.get(pk=response.json()["change_id"])
        SqrSubmission.objects.filter(pk=self.submission.pk).update(
            pm_manhrs=Decimal(24),
            pm_amount=Decimal("72000.00"),
        )

        undo_response = self._undo(change)

        self.assertEqual(undo_response.status_code, 409)
        self.assertFalse(undo_response.json()["ok"])

    def test_non_pm_admin_cannot_inline_update(self):
        self.client.force_login(self.engineer)

        response = self._inline_update("pm_manhrs", "16")

        self.assertEqual(response.status_code, 403)
        self.assertEqual(SqrSubmissionChange.objects.count(), 0)


class SqrHistoryTests(TestCase):
    def setUp(self) -> None:
        """Create the linked SQR and role fixtures used by history and restore tests."""
        self.engineer = User.objects.create_user(
            username="sqr_history_engineer",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="sqr.history.engineer@example.com",
        )
        self.pm = User.objects.create_user(
            username="sqr_history_pm",
            password="pass12345",
            role=User.Roles.PM_ESG,
            email="sqr.history.pm@example.com",
            first_name="History",
            last_name="PM",
        )
        self.admin = User.objects.create_user(
            username="sqr_history_admin",
            password="pass12345",
            role=User.Roles.ADMIN,
            email="sqr.history.admin@example.com",
        )
        self.requestor = User.objects.create_user(
            username="sqr_history_requestor",
            password="pass12345",
            role=User.Roles.REQUESTOR,
            email="sqr.history.requestor@example.com",
        )
        self.account = Account.objects.create(name="SQR History Account")
        self.request_obj = Request.objects.create(
            requestor=self.requestor,
            account=self.account,
            account_manager="SQR History Requestor",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            engineer=self.engineer,
        )
        self.submission = SqrSubmission.objects.create(
            linked_request=self.request_obj,
            engineer=self.engineer,
            pm_esg_reviewer=self.pm,
            customer_name="History Customer",
            customer_company="ESS",
            customer_contact="History Contact",
            project_title="History Project",
            project_details="Implementation",
            sse_manhrs=Decimal(20),
            documentation_links="https://example.com/doc",
            sqr_folder_link="https://example.com/sqr",
        )
        self.client.force_login(self.pm)

    def _inline_update(self, field, value):
        return self.client.post(
            reverse("hub:sqr-inline-update", args=[self.submission.pk]),
            data=json.dumps({"field": field, "value": value}),
            content_type="application/json",
        )

    def test_inline_update_creates_permanent_history(self):
        response = self._inline_update("pm_manhrs", "16")

        self.assertEqual(response.status_code, 200)
        history = SqrSubmissionHistory.objects.get(submission=self.submission)
        self.assertEqual(history.action, SqrSubmissionHistory.Action.UPDATED)
        self.assertEqual(history.field, "pm_manhrs")
        self.assertEqual(history.old_values["pm_manhrs"], "8")
        self.assertEqual(history.new_values["pm_manhrs"], "16")
        self.assertIn("PM Man-hrs", history.summary)

    def test_pm_admin_can_fetch_history(self):
        self._inline_update("pm_manhrs", "16")

        pm_response = self.client.get(reverse("hub:sqr-history", args=[self.submission.pk]))
        self.assertEqual(pm_response.status_code, 200)
        self.assertTrue(pm_response.json()["ok"])
        self.assertEqual(len(pm_response.json()["entries"]), 1)

        self.client.force_login(self.admin)
        admin_response = self.client.get(reverse("hub:sqr-history", args=[self.submission.pk]))
        self.assertEqual(admin_response.status_code, 200)
        self.assertTrue(admin_response.json()["ok"])

    def test_engineer_cannot_fetch_history(self):
        self._inline_update("pm_manhrs", "16")
        self.client.force_login(self.engineer)

        response = self.client.get(reverse("hub:sqr-history", args=[self.submission.pk]))

        self.assertEqual(response.status_code, 403)
        self.assertFalse(response.json()["ok"])

    def test_restore_reverts_history_entry(self) -> None:
        """Restore the saved values from the selected history entry."""
        response = self._inline_update("pm_manhrs", "16")
        self.assertEqual(response.status_code, 200)
        history = SqrSubmissionHistory.objects.get(action=SqrSubmissionHistory.Action.UPDATED)

        restore_response = self.client.post(reverse("hub:sqr-history-restore", args=[self.submission.pk, history.pk]))

        self.assertEqual(restore_response.status_code, 200)
        self.assertTrue(restore_response.json()["ok"])
        self.submission.refresh_from_db()
        history.refresh_from_db()
        self.assertEqual(self.submission.pm_manhrs, Decimal(8))
        self.assertEqual(self.submission.pm_amount, Decimal("24000.00"))
        self.assertIsNotNone(history.restored_at)
        self.assertEqual(history.restored_by, self.pm)
        restore_entry = SqrSubmissionHistory.objects.get(action=SqrSubmissionHistory.Action.RESTORED)
        self.assertEqual(restore_entry.metadata["restored_history_id"], history.pk)

    def test_stale_restore_is_rejected(self) -> None:
        """Keep a stale history restore from overwriting newer work."""
        response = self._inline_update("pm_manhrs", "16")
        self.assertEqual(response.status_code, 200)
        history = SqrSubmissionHistory.objects.get(action=SqrSubmissionHistory.Action.UPDATED)
        SqrSubmission.objects.filter(pk=self.submission.pk).update(
            pm_manhrs=Decimal(24),
            pm_amount=Decimal("72000.00"),
        )

        restore_response = self.client.post(reverse("hub:sqr-history-restore", args=[self.submission.pk, history.pk]))

        self.assertEqual(restore_response.status_code, 409)
        self.assertFalse(restore_response.json()["ok"])


class SqrExportTests(TestCase):
    ESG_HEADERS: ClassVar[list[str]] = [
        "Account Name",
        "Service Description",
        "Project Name",
        "SSE1",
        "SSE2",
        "SSE3",
        "Project?",
        "PM",
        "Status",
        "Start and Finish Dates",
        "% Complete",
        "Key Updates",
        "Active Risks/Issues",
        "Scope Status",
        "Schedule Status",
        "Budget Status",
        "Folder",
        "Quoted SSE hrs",
        "Billed SSE hrs",
        "Quoted PM hrs",
        "Billed PM hrs",
        "Project Management",
        "Deployment",
        "On-Call",
        "Total Revenue",
        "Revenue?",
        "SI Type",
        "SI Reference",
        "SI Date",
        "Remarks",
        "Action",
    ]

    SQR_HEADERS: ClassVar[list[str]] = [
        "SQR Date",
        "SQR ID",
        "Account Name",
        "Service Description",
        "Scope of Services",
        "RQ ID",
        "Group Name",
        "Account Manager",
        "Requester Name",
        "Approver Name",
        "SQR Doc. Ref. Link",
        "SSE Man-hrs",
        "SSE Amount",
        "PM Man-hrs",
        "PM Amount",
        "Maintenance Amt.",
        "Discount Rate (%)",
        "Discount Amount",
        "Total Price",
        "Remarks",
        "SQR Status",
        "Hold Reason",
        "Approval Date",
        "Validity Due Date",
        "Proposal Status",
        "Assigned PM",
        "Assigned SSE",
        "Start Date",
        "Legacy Target Finish Date",
        "Overall Status",
        "Schedule Performance",
        "Budget/Effort Performance",
        "Quality Performance",
        "Legacy Health Status",
        "Overall Progress %",
        "Key Updates / Risks",
        "Finish Date",
        "Legacy Completion Signed Date",
        "Legacy Stored Warranty End Date",
        "Completion Warranty End Date",
        "Maintenance Start Date",
        "Maintenance End Date",
        "PO / PNL Date",
        "PO Remarks",
        "Billing Type",
        "Billed Date",
        "Billing Reference",
        "Billing Status",
        "Billing Remarks",
    ]

    def setUp(self):
        self.engineer = User.objects.create_user(
            username="sqr_export_engineer",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="sqr.export.engineer@example.com",
            first_name="Export",
            last_name="Engineer",
        )
        self.sse = User.objects.create_user(
            username="sqr_export_sse",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="sqr.export.sse@example.com",
            first_name="Assigned",
            last_name="SSE",
        )
        self.pm = User.objects.create_user(
            username="sqr_export_pm",
            password="pass12345",
            role=User.Roles.PM_ESG,
            email="sqr.export.pm@example.com",
            first_name="Export",
            last_name="PM",
        )
        self.assigned_pm = User.objects.create_user(
            username="sqr_export_assigned_pm",
            password="pass12345",
            role=User.Roles.PM_ESG,
            email="sqr.export.assigned.pm@example.com",
            first_name="Assigned",
            last_name="PM",
        )
        self.client.force_login(self.pm)

    def test_performance_export_uses_saved_sqr_not_legacy_performance(self):
        submission = self._create_submission(
            assigned_pm=self.assigned_pm, delivery_start_date=date(2026, 7, 1),
            delivery_actual_finish_date=date(2026, 7, 31), delivery_progress=75,
            overall_status="in_progress", key_updates_risks="Saved SQR update",
            schedule_performance="on_track", budget_effort_performance="over_budget",
            quality_performance="at_risk", sqr_folder_link="https://example.com/sqr",
        )
        legacy = SqrProjectPerformance.objects.create(
            submission=submission, project_manager=self.pm, percent_complete=25,
            status="planning", start_date=date(2025, 1, 1), next_action_remarks="Stale update",
            folder_link="https://example.com/stale",
        )
        response = self.client.get(reverse("hub:sqr-export"), {"report": "performance"})
        self.assertEqual(response.status_code, 200)
        sheet = load_workbook(io.BytesIO(response.content), data_only=False).active
        row = dict(zip([cell.value for cell in sheet[1]], [cell.value for cell in sheet[2]]))
        self.assertEqual(row["Project Manager"], "Assigned PM")
        self.assertEqual(row["Start Date"], "2026-07-01")
        self.assertEqual(row["Finish Date"], "2026-07-31")
        self.assertEqual(row["Status"], "In Progress")
        self.assertEqual(row["% Complete"], 75)
        self.assertEqual(row["Key Updates / Risks"], "Saved SQR update")
        self.assertEqual(row["Folder link"], "https://example.com/sqr")
        self.assertEqual(row["Schedule Performance"], "On Track")
        self.assertEqual(row["Budget/Effort Performance"], "Over Budget")
        self.assertEqual(row["Quality Performance"], "At Risk")
        self.assertEqual(row["Overall Performance"], "Action needed")
        self.assertEqual(row["Assessed Dimensions"], 3)
        self.assertNotIn("Schedule Health", row)
        legacy.refresh_from_db()
        self.assertEqual(legacy.percent_complete, 25)

    def test_performance_export_without_duplicate_row_keeps_partial_assessments_neutral(self):
        self._create_submission(delivery_progress=0, schedule_performance="on_track")
        response = self.client.get(reverse("hub:sqr-export"), {"report": "performance"})
        self.assertEqual(response.status_code, 200)
        sheet = load_workbook(io.BytesIO(response.content), data_only=False).active
        row = dict(zip([cell.value for cell in sheet[1]], [cell.value for cell in sheet[2]]))
        self.assertEqual(row["% Complete"], 0)
        self.assertEqual(row["Schedule Performance"], "On Track")
        self.assertEqual(row["Budget/Effort Performance"], "Not assessed")
        self.assertEqual(row["Quality Performance"], "Not assessed")
        self.assertEqual(row["Overall Performance"], "Incomplete assessment")
        self.assertEqual(row["Assessed Dimensions"], 1)
        self.assertFalse(SqrProjectPerformance.objects.exists())

    def test_all_workbook_reports_store_untrusted_text_as_literal_cells(self):
        submission = self._create_submission(delivery_progress=25)
        SqrProjectPerformance.objects.create(submission=submission, percent_complete=75)
        for report in ("sqr", "esg", "performance"):
            for payload in ("=1+1", "#DIV/0!", "\t=1+1"):
                with self.subTest(report=report, payload=payload):
                    SqrSubmission.objects.filter(pk=submission.pk).update(
                        customer_name=payload, project_title=payload,
                    )
                    response = self.client.get(reverse("hub:sqr-export"), {"report": report})
                    self.assertEqual(response.status_code, 200)
                    workbook = load_workbook(io.BytesIO(response.content), data_only=False)
                    sheet = workbook.active
                    assert sheet is not None
                    cells = list(sheet[2])
                    text_cells = [cell for cell in cells if cell.value == payload]
                    self.assertTrue(text_cells)
                    for cell in text_cells:
                        self.assertEqual(cell.data_type, "s")
                    self.assertTrue(any(
                        isinstance(cell.value, (int, float)) and cell.data_type == "n"
                        for cell in cells
                    ))

    def test_esg_export_headers_and_row_match_esg_tracker_table(self) -> None:
        """Keep ESG export columns and values aligned with the tracker table."""
        older = self._create_submission(customer_name="Older Account", project_title="Older Service")
        target = self._create_submission(
            customer_name="Acme Corp",
            project_title="Cloud Migration",
            project_details="Deployment Only",
            assigned_pm=self.assigned_pm,
            assigned_sse=self.sse,
            delivery_start_date=date(2026, 7, 1),
            delivery_target_finish_date=date(2026, 7, 31),
            delivery_progress=75,
            overall_status=SqrSubmission.OverallStatus.IN_PROGRESS,
            key_updates_risks="Migration is on track.",
            sse_manhrs=Decimal(12),
            pm_manhrs=Decimal(8),
            managed_support_amount=Decimal("5000.00"),
            revenue_date=date(2026, 8, 3),
            revenue_source="invoiced",
            revenue_reference_no="si-001",
            revenue_status=SqrSubmission.RevenueStatus.BILLED,
            revenue_remarks="Ready for billing.",
            revenue_declaration=SqrSubmission.RevenueDeclaration.DECLARED,
            sqr_folder_link="https://example.com/folder",
        )
        SqrSubmission.objects.filter(pk=older.pk).update(created_at=timezone.now() - timedelta(days=1))
        SqrSubmission.objects.filter(pk=target.pk).update(created_at=timezone.now())

        response = self.client.get(f"{reverse('hub:sqr-export')}?report=esg")

        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(io.BytesIO(response.content), data_only=True)
        sheet = workbook.active
        assert sheet is not None
        self.assertEqual(sheet.title, "ESG Performance Tracker")
        self.assertEqual([cell.value for cell in sheet[1]], self.ESG_HEADERS)
        self.assertEqual([sheet.cell(row=2, column=idx).value for idx in range(1, 32)], [
            "Acme Corp",
            "Cloud Migration",
            "Acme Corp - Cloud Migration",
            "Assigned SSE",
            None,
            None,
            "Yes",
            "Assigned PM",
            "ONGOING",
            "7/1/26-7/31/26",
            75,
            "Migration is on track.",
            "Migration is on track.",
            "Deployment Only",
            "7/31/26",
            None,
            "https://example.com/folder",
            12,
            None,
            8,
            None,
            24000,
            24000,
            5000,
            53000,
            "Yes",
            "Invoiced",
            "SI-001",
            "3-Aug-26",
            "Ready for billing.",
            "History",
        ])

    def test_sqr_export_includes_remarks_and_hold_reason(self):
        self._create_submission(
            customer_name="SQR Account",
            project_title="SQR Service",
            remarks="Primary proposal",
            status=SqrSubmission.Status.ON_HOLD,
            hold_reason="Awaiting customer confirmation",
        )

        response = self.client.get(f"{reverse('hub:sqr-export')}?report=sqr")

        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(io.BytesIO(response.content), data_only=True)
        sheet = workbook.active
        assert sheet is not None
        self.assertEqual(sheet.title, "SQR")
        self.assertEqual([cell.value for cell in sheet[1]], self.SQR_HEADERS)
        row = dict(zip(self.SQR_HEADERS, [cell.value for cell in sheet[2]]))
        self.assertEqual(row["Remarks"], "Primary proposal")
        self.assertEqual(row["SQR Status"], "On Hold")
        self.assertEqual(row["Hold Reason"], "Awaiting customer confirmation")

    def _create_submission(self, **overrides: Any) -> SqrSubmission:
        """Create an export fixture with optional overrides to the default row."""
        data = {
            "engineer": self.engineer,
            "pm_esg_reviewer": self.pm,
            "customer_name": "Export Account",
            "customer_company": "ESS",
            "customer_contact": "Export Contact",
            "project_title": "Export Service",
            "project_details": "Implementation",
            "sse_manhrs": Decimal(20),
            "documentation_links": "https://example.com/doc",
            "sqr_folder_link": "https://example.com/sqr",
        }
        data.update(overrides)
        return SqrSubmission.objects.create(**data)


class SqrMyAssignedFilterTests(TestCase):
    def setUp(self) -> None:
        """Create submissions assigned to different reviewers for filter checks."""
        self.factory = RequestFactory()
        self.engineer = User.objects.create_user(
            username="sqr_assigned_engineer",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="sqr.assigned.engineer@example.com",
        )
        self.pm = User.objects.create_user(
            username="sqr_assigned_pm",
            password="pass12345",
            role=User.Roles.PM_ESG,
            email="sqr.assigned.pm@example.com",
            first_name="Assigned",
            last_name="Approver",
        )
        self.other_pm = User.objects.create_user(
            username="sqr_other_pm",
            password="pass12345",
            role=User.Roles.PM_ESG,
            email="sqr.other.pm@example.com",
            first_name="Other",
            last_name="Approver",
        )
        self.admin = User.objects.create_user(
            username="sqr_assigned_admin",
            password="pass12345",
            role=User.Roles.ADMIN,
            email="sqr.assigned.admin@example.com",
        )
        self.mine = SqrSubmission.objects.create(
            engineer=self.engineer,
            pm_esg_reviewer=self.pm,
            customer_name="Mine Account",
            customer_company="ESS",
            customer_contact="Mine Contact",
            project_title="Mine Service",
            project_details="Implementation",
            sse_manhrs=Decimal(10),
            documentation_links="https://example.com/doc",
            sqr_folder_link="https://example.com/sqr-mine",
        )
        self.other = SqrSubmission.objects.create(
            engineer=self.engineer,
            pm_esg_reviewer=self.other_pm,
            customer_name="Other Account",
            customer_company="ESG",
            customer_contact="Other Contact",
            project_title="Other Service",
            project_details="Implementation",
            sse_manhrs=Decimal(12),
            documentation_links="https://example.com/doc",
            sqr_folder_link="https://example.com/sqr-other",
        )

    def _context_for(self, user):
        request = self.factory.get(reverse("hub:sqr"))
        request.user = user
        view = SqrListView()
        view.setup(request)
        return view.get_context_data()

    def test_pm_esg_defaults_to_my_assigned_page_but_keeps_full_totals(self):
        context = self._context_for(self.pm)

        self.assertTrue(context["default_my_assigned_filter"])
        self.assertTrue(context["is_pm_esg"])
        self.assertEqual(context["my_assigned_sqr_count"], 1)
        self.assertEqual(context["sqr_current_user_id"], self.pm.pk)
        self.assertEqual(len(context["proposal_submissions"]), 1)
        self.assertEqual(context["proposal_counts"]["total"], 2)

    def test_admin_does_not_default_to_my_assigned_filter(self):
        context = self._context_for(self.admin)

        self.assertFalse(context["default_my_assigned_filter"])
        self.assertFalse(context["is_pm_esg"])
        self.assertEqual(len(context["proposal_submissions"]), 2)


class SqrReportsDashboardTests(TestCase):
    retained_chart_ids = (
        "sqrFunnelChart",
        "sqrDealStageChart",
        "sqrRevenueOverviewChart",
        "sqrMonthlyTrendChart",
        "sqrGroupDistributionChart",
    )
    removed_chart_ids = (
        "sqrQuickOverviewChart",
        "sqrStatusChart",
        "sqrDeliveryHealthChart",
        "sqrScopeDistributionChart",
    )

    def setUp(self) -> None:
        """Create role fixtures for submission and reporting access checks."""
        self.admin = User.objects.create_user(
            username="sqr_reports_admin",
            password="pass12345",
            role=User.Roles.ADMIN,
            email="sqr.reports.admin@example.com",
        )
        self.pm = User.objects.create_user(
            username="sqr_reports_pm",
            password="pass12345",
            role=User.Roles.PM_ESG,
            email="sqr.reports.pm@example.com",
        )
        self.engineer = User.objects.create_user(
            username="sqr_reports_engineer",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="sqr.reports.engineer@example.com",
        )
        SqrSubmission.objects.create(
            engineer=self.engineer,
            pm_esg_reviewer=self.pm,
            customer_name="CRM Account",
            customer_company="Enterprise",
            customer_contact="CRM Contact",
            project_title="CRM Service",
            project_details="Implementation",
            sse_manhrs=Decimal(10),
            documentation_links="https://example.com/doc",
            sqr_folder_link="https://example.com/sqr-report",
        )

    def assert_compact_dashboard_contract(self, html):
        self.assertIn("Sales Pipeline", html)
        self.assertIn("Won Value", html)
        self.assertIn("Top Won Accounts", html)
        self.assertIn("Highest-Value Wins", html)
        for chart_id in self.retained_chart_ids:
            self.assertIn(f'id="{chart_id}"', html)
        for chart_id in self.removed_chart_ids:
            self.assertNotIn(f'id="{chart_id}"', html)
        self.assertNotIn("What the dashboard is saying right now", html)
        self.assertNotIn("Executive summary", html)

    def test_admin_reports_page_renders_compact_sales_dashboard(self):
        self.client.force_login(self.admin)

        response = self.client.get(reverse("hub:sqr"), {"tab": "reports"})

        self.assertEqual(response.status_code, 200)
        self.assert_compact_dashboard_contract(response.content.decode())

    def test_pm_reports_fragment_uses_same_dashboard_contract(self):
        self.client.force_login(self.pm)

        response = self.client.get(reverse("hub:sqr-reports-data"))

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assert_compact_dashboard_contract(payload["html"])

    def test_engineer_cannot_fetch_reports_fragment(self):
        self.client.force_login(self.engineer)

        response = self.client.get(reverse("hub:sqr-reports-data"))

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), {"ok": False, "error": "Permission denied"})


class AdminAccountChangeTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.admin = User.objects.create_user(
            username="admin_account_change",
            password="pass12345",
            role=User.Roles.ADMIN,
            email="admin.account@example.com",
            first_name="Admin",
            last_name="Account",
        )
        self.requestor = User.objects.create_user(
            username="requestor_account_change",
            password="pass12345",
            role=User.Roles.REQUESTOR,
            email="requestor.account@example.com",
            first_name="Req",
            last_name="Account",
        )
        self.original_account = Account.objects.create(name="Original Account")
        self.request_obj = Request.objects.create(
            requestor=self.requestor,
            account=self.original_account,
            account_manager="Req Account",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            description="Admin can reassign account.",
            start_date=date(2026, 8, 1),
        )

    def _make_used_account(self, name: str) -> Account:
        account = Account.objects.create(name=name)
        Request.objects.create(
            requestor=self.requestor,
            account=account,
            account_manager="Req Account",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            description=f"Anchor request for {name}",
            start_date=date(2026, 8, 1),
        )
        return account

    def test_admin_form_can_change_account_via_dropdown(self):
        from hub.models import SqrSubmission

        existing = self._make_used_account("Existing Target Account")
        source = SqrSubmission.objects.create(
            engineer=self.admin, pm_esg_reviewer=self.admin,
            customer_name=self.original_account.name, project_title="Old service",
        )
        self.request_obj.reference_service_name = source.project_title
        self.request_obj.save(update_fields=["reference_service_name"])
        self.request_obj.service_sources.create(sqr=source)
        form = RequestAdminForm(
            service_sqrs=SqrSubmission.objects.all(),
            data={
                "reference_service_name": source.project_title,
                "account_name": existing.name,
                "request_date": "2026-08-01",
                "requestor": str(self.requestor.pk),
                "product_category": "Azure",
                "priority": Request.Priority.MEDIUM,
                "status": self.request_obj.status,
                "engineer": "",
                "backup_engineer": "",
                "due_date": "",
                "end_date": "",
                "description": self.request_obj.description,
            },
            instance=self.request_obj,
            allow_capacity_override=True,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.request_obj.refresh_from_db()
        self.assertEqual(self.request_obj.account_id, existing.pk)
        self.assertEqual(self.request_obj.reference_service_name, "")
        self.assertFalse(self.request_obj.service_sources.exists())

    def test_admin_manage_view_exposes_account_field_and_saves_change(self) -> None:
        """Let an admin reassign the account from the management form."""
        target = self._make_used_account("Admin Reassigned Account")
        request = self.factory.get(reverse("hub:request-manage", args=[self.request_obj.pk]))
        request.user = self.admin
        AssignmentEmailTests._attach_session_and_messages(request)
        response = RequestAdminUpdateView.as_view()(request, pk=self.request_obj.pk)
        self.assertEqual(response.status_code, 200)
        response.render()
        html = response.content.decode()
        self.assertIn('name="account_name"', html)
        self.assertIn("form-control", html)
        self.assertIn('data-admin-account-field="true"', html)
        self.assertIn('data-account-autocomplete="true"', html)
        self.assertRegex(html, r'<input[^>]*name="account_name"[^>]*class="[^"]*form-control')
        self.assertIn('id="account-name-options"', html)
        self.assertIn("Original Account", html)
        self.assertIn(target.name, html)
        autocomplete_url = urlparse(static('js/account-autocomplete.js')).path
        autocomplete_scripts = [attrs for attrs, _ in extract_scripts(html)
                                if urlparse(attrs.get('src', '')).path == autocomplete_url]
        self.assertEqual(len(autocomplete_scripts), 1)
        self.assertIn('defer', autocomplete_scripts[0])
        self.assertRegex(html, r'<select[^>]*name="product_category"')
        self.assertIn('<option value="Veeam">Veeam</option>', html)

        post = self.factory.post(
            reverse("hub:request-manage", args=[self.request_obj.pk]),
            data={
                "form_type": "details",
                "override_capacity": "0",
                "account_name": target.name,
                "reference_service_name": "Managed network",
                "request_date": "2026-08-01",
                "requestor": str(self.requestor.pk),
                "product_category": "M365",
                "priority": Request.Priority.MEDIUM,
                "status": self.request_obj.status,
                "engineer": "",
                "backup_engineer": "",
                "due_date": "",
                "end_date": "",
                "description": self.request_obj.description,
            },
        )
        post.user = self.admin
        AssignmentEmailTests._attach_session_and_messages(post)
        with (
            patch("hub.views.notify_engineer_assignment_email", return_value=AssignmentEmailResult("no_new_assignee")),
            patch("hub.views.notify_engineer_assignment_notification"),
        ):
            response = RequestAdminUpdateView.as_view()(post, pk=self.request_obj.pk)
        self.assertEqual(response.status_code, 302)
        self.request_obj.refresh_from_db()
        self.assertEqual(self.request_obj.account_id, target.pk)
        self.assertEqual(self.request_obj.account.name, "Admin Reassigned Account")
        self.assertEqual(self.request_obj.reference_service_name, "Managed network")
        self.assertEqual(self.request_obj.product_category, "M365")

    def test_delete_user_account_blocks_when_user_has_protected_requests(self):
        engineer = User.objects.create_user(
            username="engineer_protected_delete",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="engineer.protected@example.com",
            first_name="Protected",
            last_name="Engineer",
        )
        account = Account.objects.create(name="Protected Request Account")
        request_obj = Request.objects.create(
            requestor=self.requestor,
            account=account,
            account_manager="Req Account",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            description="Engineer is referenced by a request.",
            start_date=date(2026, 8, 1),
            engineer=engineer,
        )

        request = self.factory.post(reverse("hub:management"), data={})
        request.user = self.admin
        AssignmentEmailTests._attach_session_and_messages(request)

        response = UserManagementView()._delete_user_account(request, engineer)

        self.assertEqual(response.status_code, 302)
        self.assertTrue(User.objects.filter(pk=engineer.pk).exists())
        self.assertEqual(Request.objects.get(pk=request_obj.pk).engineer_id, engineer.pk)
        messages = [message.message for message in get_messages(request)]
        self.assertTrue(any("cannot delete" in message.lower() for message in messages))
        self.assertTrue(any("request" in message.lower() for message in messages))


class UnusedAccountPruneTests(TestCase):
    def setUp(self):
        self.requestor = User.objects.create_user(
            username="unused_acct_requestor",
            password="pass12345",
            role=User.Roles.REQUESTOR,
            email="unused.acct.req@example.com",
            first_name="Unused",
            last_name="Requestor",
        )
        self.engineer = User.objects.create_user(
            username="unused_acct_engineer",
            password="pass12345",
            role=User.Roles.ENGINEER,
            email="unused.acct.eng@example.com",
            first_name="Unused",
            last_name="Engineer",
        )
        self.used_account = Account.objects.create(name="Used Live Account")
        self.live_request = Request.objects.create(
            requestor=self.requestor,
            account=self.used_account,
            account_manager="Unused Requestor",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            description="Live request keeps account used.",
            start_date=date(2026, 8, 1),
        )
        self.soft_deleted_account = Account.objects.create(name="Soft Deleted Only Account")
        self.soft_request = Request.all_objects.create(
            requestor=self.requestor,
            account=self.soft_deleted_account,
            account_manager="Unused Requestor",
            product_category="Azure",
            engagement_type=Request.Engagement.SUPPORT,
            priority=Request.Priority.MEDIUM,
            description="Soft-deleted request still counts.",
            start_date=date(2026, 8, 1),
            is_deleted=True,
            deleted_at=timezone.now(),
        )
        self.unused_account = Account.objects.create(name="Truly Unused Account")
        self.activity_only_account = Account.objects.create(name="Activity Log Only Account")
        EngineerActivityLog.objects.create(
            engineer=self.engineer,
            account=self.activity_only_account,
            request_date=date(2026, 8, 1),
            activity_type=EngineerActivityLog.ActivityType.INTERNAL_SUPPORT,
            actual_hours=Decimal("1.00"),
            details="Log without request",
            location=EngineerActivityLog.Location.OFFICE,
            is_billable=False,
            status=EngineerActivityLog.Status.COMPLETED,
        )

    def test_used_queryset_includes_live_and_soft_deleted_excludes_unused(self):
        names = set(Account.used_queryset().values_list("name", flat=True))
        self.assertIn(self.used_account.name, names)
        self.assertIn(self.soft_deleted_account.name, names)
        self.assertNotIn(self.unused_account.name, names)
        self.assertNotIn(self.activity_only_account.name, names)

    def test_request_form_suggestions_exclude_unused(self):
        form = RequestForm(actor_role=User.Roles.REQUESTOR, actor_user=self.requestor)
        self.assertIn(self.used_account.name, form.account_name_suggestions)
        self.assertIn(self.soft_deleted_account.name, form.account_name_suggestions)
        self.assertNotIn(self.unused_account.name, form.account_name_suggestions)
        self.assertNotIn(self.activity_only_account.name, form.account_name_suggestions)

    def test_admin_form_keeps_current_and_excludes_unused(self):
        form = RequestAdminForm(instance=self.live_request, allow_capacity_override=True)
        self.assertIn(self.used_account.name, form.account_name_suggestions)
        self.assertNotIn(self.unused_account.name, form.account_name_suggestions)
        self.assertEqual(form.fields["account_name"].initial, self.used_account.name)
        self.assertEqual(form.fields["account_name"].widget.attrs.get("data-account-autocomplete"), "true")
        self.assertEqual(form.fields["account_name"].__class__.__name__, "CharField")

    def test_sqr_and_filter_and_activity_forms_use_used_accounts(self):
        sqr_form = SqrSubmissionForm()
        self.assertIn(self.used_account.name, sqr_form.account_name_options)
        self.assertNotIn(self.unused_account.name, sqr_form.account_name_options)

        filter_form = AdminRequestFilterForm()
        filter_names = set(filter_form.fields["account"].queryset.values_list("name", flat=True))
        self.assertIn(self.used_account.name, filter_names)
        self.assertNotIn(self.unused_account.name, filter_names)

        activity_form = EngineerActivityLogForm(engineer=self.engineer)
        activity_names = set(activity_form.fields["account"].queryset.values_list("name", flat=True))
        self.assertIn(self.used_account.name, activity_names)
        self.assertNotIn(self.unused_account.name, activity_names)
        self.assertNotIn(self.activity_only_account.name, activity_names)

    def test_prune_command_deletes_unused_skips_protected_and_soft_deleted(self):
        call_command("prune_unused_accounts", "--apply")
        remaining = set(Account.objects.values_list("name", flat=True))
        self.assertIn(self.used_account.name, remaining)
        self.assertIn(self.soft_deleted_account.name, remaining)
        self.assertIn(self.activity_only_account.name, remaining)
        self.assertNotIn(self.unused_account.name, remaining)

    def test_management_baseline_does_not_reseed_when_empty(self):
        EngineerActivityLog.objects.all().delete()
        Request.all_objects.all().delete()
        Account.objects.all().delete()
        self.assertEqual(Account.objects.count(), 0)
        UserManagementView._sync_account_baseline()
        self.assertEqual(Account.objects.count(), 0)


class SqrPerformanceTrackingTests(TestCase):
    def setUp(self):
        self.engineer = User.objects.create_user(
            username="perf_engineer", password="pass12345", role=User.Roles.ENGINEER,
            email="perf.engineer@example.com",
        )
        self.pm = User.objects.create_user(
            username="perf_pm", password="pass12345", role=User.Roles.PM_ESG,
            email="perf.pm@example.com", first_name="Perf", last_name="Manager",
        )
        self.submission = SqrSubmission.objects.create(
            engineer=self.engineer,
            pm_esg_reviewer=self.pm,
            customer_name="Perf Account",
            project_title="Perf Service",
            project_details="Implementation",
            documentation_links="https://example.com/doc",
            delivery_actual_finish_date=date(2026, 9, 30),
        )

    def test_overall_health_logic(self):
        perf = SqrProjectPerformance(submission=self.submission)
        self.assertEqual(perf.overall_health, "green")
        perf.scope_health = SqrProjectPerformance.Health.AT_RISK
        self.assertEqual(perf.overall_health, "yellow")
        perf.budget_health = SqrProjectPerformance.Health.OVER
        self.assertEqual(perf.overall_health, "red")

    def test_retired_performance_write_does_not_create_rows_or_history(self):
        self.client.force_login(self.pm)
        before = SqrSubmissionHistory.objects.count()
        response = self.client.post(
            reverse("hub:sqr-performance-update", args=[self.submission.pk]),
            {"status": "ongoing", "percent_complete": "40", "schedule_health": "ok"},
        )
        self.assertEqual(response.status_code, 410)
        self.assertEqual(response.json()["error"], "Project performance is maintained in SQR Delivery > Progress.")
        self.assertFalse(SqrProjectPerformance.objects.exists())
        self.assertEqual(SqrSubmissionHistory.objects.count(), before)
        self.submission.refresh_from_db()
        self.assertIsNone(self.submission.delivery_progress)

    def test_retired_performance_write_keeps_existing_role_and_login_checks(self):
        url = reverse("hub:sqr-performance-update", args=[self.submission.pk])
        self.client.force_login(self.engineer)
        self.assertEqual(self.client.post(url, {"percent_complete": "100"}).status_code, 302)
        self.client.logout()
        response = self.client.post(url, {})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(parse_qs(urlparse(response.url).query).get("next"), [url])
        self.assertFalse(SqrProjectPerformance.objects.exists())

    def test_performance_shell_renders_for_pm_only(self):
        # PM receives a lazy shell, not a second server-rendered project list.
        self.client.force_login(self.pm)
        response = self.client.get(reverse("hub:sqr"))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("Project Performance Tracking", content)
        self.assertIn('data-sqr-nav-view="performance"', content)
        self.assertNotIn('data-sqr-view-button="performance"', content)
        self.assertIn('data-sqr-view-panel="performance"', content)
        self.assertIn('id="sqr-performance-dashboard"', content)
        self.assertIn('data-endpoint="' + reverse("hub:sqr-performance-data") + '"', content)
        self.assertIn('data-current-user-id="' + str(self.pm.pk) + '"', content)
        self.assertIn('data-default-mine="1"', content)
        self.assertIn('id="sqr-pm-filters"', content)
        self.assertIn(static("js/sqr-filter-controls.js"), content)
        self.assertIn('id="sqr-pm-content" hidden', content)
        self.assertIn('id="sqr-pm-empty" class="sqr-pm-empty" hidden', content)
        self.assertIn(static("js/sqr-performance.js") + "?v=", content)
        self.assertRegex(content, r'sqr-performance[^" ]*\?v=\d+" defer')
        self.assertNotIn("sqr-perf-grid", content)
        self.assertNotIn("sqr-perf-card", content)
        self.assertNotIn("applyPerfFilter", content)
        self.assertNotIn("sqr_performance_projects", response.context)
        self.assertNotIn("sqr_performance_summary", response.context)
        self.assertNotIn('id="sqr-pm-queue"', content)
        self.assertNotIn('id="sqr-pm-directory"', content)
        # Old complex drawer must stay retired.
        self.assertNotIn("sqr-perf-drawer", content)
        self.assertNotIn("sqr-perf-table", content)
        self.assertNotIn("sqr-perf-kpi", content)
        self.assertNotIn("sqr-perf-nav", content)
        self.assertNotIn("perf-status-chart-data", content)
        self.assertNotIn("perf-health-chart-data", content)
        self.assertNotIn("perf-dimension-chart-data", content)
        self.assertNotIn("initSqrPerfCharts", content)
        self.assertNotIn("sqr-export-perf-btn", content)
        self.assertNotIn("sqr_performance_dashboards", content)
        # SQR Tracker tab still renders for both roles.
        self.assertIn("SQR Tracker", content)
        # Engineer (non-PM) does not see the performance navigation or panel.
        self.client.force_login(self.engineer)
        eng_content = self.client.get(reverse("hub:sqr")).content.decode()
        self.assertIn("SQR Tracker", eng_content)
        self.assertNotIn('data-sqr-nav-view="performance"', eng_content)
        self.assertNotIn('data-sqr-view-button="performance"', eng_content)
        self.assertNotRegex(eng_content, r'<section\b[^>]*data-sqr-view-panel="performance"')
        self.assertNotIn('id="sqr-performance-dashboard"', eng_content)
        self.assertNotIn(static("js/sqr-performance.js"), eng_content)

    def test_performance_page_omits_standalone_rating_explanations(self):
        self.client.force_login(self.pm)
        response = self.client.get(reverse("hub:sqr"), {"view": "performance"})
        self.assertContains(response, "Project Performance Tracker")
        self.assertContains(response, '<summary>View chart values</summary>', count=2, html=True)
        self.assertContains(response, "OR within each filter; AND across filters.")
        content = response.content.decode()
        removed_copy = (
            "Ratings come only from SQR Delivery",
            "Assessed shows saved coverage out of three",
            "How ratings and statuses are calculated",
        )
        self.assertEqual([text for text in removed_copy if text in content], [])

    def test_performance_endpoint_preserves_saved_assessments_status_and_progress(self):
        other_pm = User.objects.create_user(
            username="perf_pm_other", password="pass12345", role=User.Roles.PM_ESG,
            email="perf.other@example.com", first_name="Other", last_name="PM",
        )
        self.submission.assigned_pm = self.pm
        self.submission.overall_status = SqrSubmission.OverallStatus.PLANNING
        self.submission.delivery_health = SqrSubmission.DeliveryHealth.OFF_TRACK
        self.submission.schedule_performance = "on_track"
        self.submission.quality_performance = "unmet"
        self.submission.delivery_progress = 25
        self.submission.delivery_target_finish_date = date(2026, 10, 31)
        self.submission.save()
        other_submission = SqrSubmission.objects.create(
            engineer=self.engineer,
            pm_esg_reviewer=other_pm,
            assigned_pm=other_pm,
            customer_name="Other Account",
            project_title="Other Service",
            project_details="Support",
            documentation_links="https://example.com/other",
            overall_status=SqrSubmission.OverallStatus.IN_PROGRESS,
            delivery_health=SqrSubmission.DeliveryHealth.ON_TRACK,
            delivery_progress=80,
            delivery_target_finish_date=date(2026, 11, 30),
        )
        self.client.force_login(self.pm)
        response = self.client.get(reverse("hub:sqr-performance-data"))
        self.assertEqual(response.status_code, 200)
        projects = {project["pk"]: project for project in response.json()["projects"]}
        project = projects[self.submission.pk]
        self.assertEqual(project["status_key"], "planning")
        self.assertEqual(project["status_label"], "Planning")
        self.assertEqual(project["schedule_performance"], "on_track")
        self.assertEqual(project["quality_performance"], "unmet")
        self.assertEqual(project["overall_rating"], "danger")
        self.assertEqual(project["assessed_count"], 2)
        self.assertEqual(project["progress"], 25)
        self.assertNotIn("health_key", project)
        self.assertNotIn("target_date", project)
        self.assertEqual(project["pm_id"], str(self.pm.pk))
        self.assertTrue(project["needs_attention"])
        other = projects[other_submission.pk]
        self.assertEqual(other["status_label"], "In Progress")
        self.assertEqual(other["schedule_performance"], "")
        self.assertEqual(other["overall_label"], "Not assessed")
        self.assertEqual(other["progress"], 80)
        self.assertEqual(other["pm_id"], str(other_pm.pk))

    def test_page_view_creates_no_performance_rows(self):
        self.client.force_login(self.pm)
        self.client.get(reverse("hub:sqr"))
        self.assertEqual(SqrProjectPerformance.objects.count(), 0)

    def test_esg_tracker_tab_is_hidden(self):
        self.client.force_login(self.pm)
        content = self.client.get(reverse("hub:sqr")).content.decode()
        self.assertNotIn('data-sqr-view-button="esg"', content)
        self.assertNotIn('data-sqr-view-panel="esg"', content)
        self.assertNotIn("sqr-esg-content", content)
        self.assertNotIn("ESG Performance Tracker", content)
        self.assertNotIn("sqr-export-esg-btn", content)

    def test_perf_sqr_mismatches(self):
        from hub.views import _perf_sqr_mismatches
        perf = SqrProjectPerformance.objects.create(
            submission=self.submission, project_manager=self.pm,
            status=SqrProjectPerformance.ProjectStatus.ONGOING,
            start_date=date(2026, 9, 1),
            finish_date=date(2026, 10, 31),
            percent_complete=50,
            folder_link="https://example.com/other",
        )
        self.submission.delivery_start_date = date(2026, 9, 1)
        self.submission.delivery_actual_finish_date = date(2026, 9, 30)
        self.submission.delivery_progress = 55
        self.submission.assigned_pm = self.pm
        self.submission.sqr_folder_link = "https://example.com/sqr"
        self.submission.save()
        fields = {m["field"] for m in _perf_sqr_mismatches(self.submission)}
        # PM matches by ID, start matches, progress within tolerance.
        self.assertEqual(fields, {"finish_date", "folder_link"})
        # Aligned rows verify clean.
        perf.finish_date = date(2026, 9, 30)
        perf.folder_link = "https://example.com/sqr"
        perf.save()
        self.submission.refresh_from_db()
        self.assertEqual(_perf_sqr_mismatches(self.submission), [])

    def test_retired_performance_write_preserves_legacy_rows_and_history(self):
        perf = SqrProjectPerformance.objects.create(
            submission=self.submission, project_manager=self.pm, percent_complete=25,
            next_action_remarks="Historical update", scope_health="at_risk",
        )
        history = SqrSubmissionHistory.objects.create(
            submission=self.submission, actor=self.pm, action=SqrSubmissionHistory.Action.UPDATED,
            field="performance", old_values={}, new_values={"percent_complete": 25},
            summary="Historical performance update", source="sqr-performance-update",
        )
        before = SqrSubmissionHistory.objects.count()
        self.client.force_login(self.pm)
        response = self.client.post(
            reverse("hub:sqr-performance-update", args=[self.submission.pk]),
            {"status": "at_risk", "percent_complete": "65", "schedule_health": "at_risk"},
        )
        self.assertEqual(response.status_code, 410)
        perf.refresh_from_db()
        history.refresh_from_db()
        self.assertEqual(perf.percent_complete, 25)
        self.assertEqual(perf.next_action_remarks, "Historical update")
        self.assertEqual(history.new_values, {"percent_complete": 25})
        self.assertEqual(SqrProjectPerformance.objects.count(), 1)
        self.assertEqual(SqrSubmissionHistory.objects.count(), before)

    def test_performance_endpoint_preserves_full_titles_without_initial_cards(self):
        long_title = "VeryLongProjectNameWithoutAnySpaces" * 4
        self.submission.project_title = long_title
        self.submission.customer_name = "ExtremelyLongAccountNameWithoutSpaces" * 3
        self.submission.assigned_pm = self.pm
        self.submission.save()
        self.client.force_login(self.pm)
        content = self.client.get(reverse("hub:sqr")).content.decode()
        self.assertIn('id="sqr-pm-status-rows"', content)
        self.assertNotIn('class="sqr-pm-project"', content)
        self.assertNotIn("sqr-perf-title", content)
        response = self.client.get(reverse("hub:sqr-performance-data"))
        self.assertEqual(response.status_code, 200)
        project = next(item for item in response.json()["projects"] if item["pk"] == self.submission.pk)
        self.assertEqual(project["project_name"], long_title)
        self.assertEqual(project["customer_name"], self.submission.customer_name)

    def test_performance_shell_controller_contract(self):
        from html.parser import HTMLParser

        class ShellParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.ids = {}
                self.metrics = set()
                self.filters = set()
                self.options = {}
                self.select_id = None
                self.performance_link = None

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                element_id = attrs.get("id")
                if element_id:
                    self.ids.setdefault(element_id, []).append(attrs)
                if "data-pm-metric" in attrs:
                    self.metrics.add(attrs["data-pm-metric"])
                if "data-pm-filter" in attrs:
                    self.filters.add(attrs["data-pm-filter"])
                if tag == "a" and attrs.get("data-sqr-nav-view") == "performance":
                    self.performance_link = attrs
                if tag == "select":
                    self.select_id = element_id
                if tag == "option" and self.select_id:
                    self.options.setdefault(self.select_id, set()).add(attrs.get("value", ""))

            def handle_endtag(self, tag):
                if tag == "select":
                    self.select_id = None

        self.client.force_login(self.pm)
        content = self.client.get(reverse("hub:sqr")).content.decode()
        parser = ShellParser()
        parser.feed(content)
        for suffix in (
            "search", "filters", "filter-notice", "message", "content", "empty",
            "prev", "next", "page",
            "as-of", "closed-coverage", "rated-coverage",
            "manager-chart", "status-queue", "rating-queue", "indicator-chart",
            "status-rows", "indicator-rows",
        ):
            self.assertEqual(len(parser.ids.get("sqr-pm-" + suffix, [])), 1, suffix)
        for suffix in ("count", "refresh", "snapshot", "scope", "manager", "health", "status", "attention", "mine", "reset", "portfolio", "rating"):
            self.assertFalse(parser.ids.get("sqr-pm-" + suffix), suffix)
        self.assertIn("hidden", parser.ids["sqr-performance-dashboard"][0])
        self.assertEqual(parser.ids["sqr-pm-message"][0]["role"], "status")
        self.assertEqual(parser.metrics, {
            "total", "attention",
            "closed", "ongoing", "pipeline", "removed", "closed_percent",
            "rating_good", "rating_warning", "rating_danger", "rating_unknown",
        })
        self.assertIsNotNone(parser.performance_link)
        self.assertEqual(parser.performance_link["href"], reverse("hub:sqr") + "?view=performance")
        self.assertEqual(parser.filters, set())
        self.assertLess(content.index(static("js/sqr-filter-core.js")), content.index(static("js/sqr-filter-controls.js")))
        self.assertLess(content.index(static("js/sqr-filter-controls.js")), content.index(static("js/sqr-performance.js")))
        self.assertIn("Schedule", content)
        self.assertIn("Budget/Effort", content)
        self.assertIn("Quality", content)
        self.assertNotIn("Target / finish", content)
        self.assertIn("window.setSqrView = setView", content)
        self.assertIn("window.focusSqrTrackerProject", content)
        self.assertIn("sqr:performance-view", content)
        self.assertIn("sqr:performance-invalidated", content)
        self.assertIn("rowProjectPk(row) === focusedProjectPk", content)
        self.assertIn("Dismiss focus &amp; restore filters", content)

    def test_performance_shell_admin_defaults_and_reports_remain_separate(self):
        admin = User.objects.create_user(username="perf_shell_admin", password="pass12345", role=User.Roles.ADMIN)
        self.client.force_login(admin)
        content = self.client.get(reverse("hub:sqr")).content.decode()
        self.assertIn('data-default-mine="0"', content)
        self.assertNotIn('id="sqr-pm-mine" class="form-check-input" checked', content)
        reports = self.client.get(reverse("hub:sqr") + "?tab=reports").content.decode()
        self.assertNotIn('id="sqr-performance-dashboard"', reports)
        self.assertNotIn(static("js/sqr-performance.js"), reports)

    def test_performance_export_headers(self):
        self.client.force_login(self.pm)
        response = self.client.get(f"{reverse('hub:sqr-export')}?report=performance")
        self.assertEqual(response.status_code, 200)
        workbook = load_workbook(io.BytesIO(response.content), data_only=True)
        sheet = workbook.active
        assert sheet is not None
        self.assertEqual(sheet.title, "Project Performance Tracking")
        self.assertEqual([cell.value for cell in sheet[1]], [
            "SQR ID", "Description", "Project Manager", "Start Date", "Finish Date",
            "Status", "% Complete", "Key Updates / Risks", "Folder link",
            "Schedule Performance", "Budget/Effort Performance", "Quality Performance",
            "Overall Performance", "Assessed Dimensions", "Last Updated Date",
        ])

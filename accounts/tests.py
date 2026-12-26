import re
from datetime import date
from pathlib import Path
from typing import ClassVar
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import aauthenticate
from django.templatetags.static import static
from django.test import Client, RequestFactory, TestCase
from django.urls import resolve, reverse

from accounts.forms import LOGIN_FAILURE_MESSAGE
from accounts.login_throttle import LOGIN_THROTTLE_LIMIT
from accounts.models import User
from accounts.themes import contrast_ratio, custom_theme_vars


class LoginPageTests(TestCase):
    def test_login_renders_accessible_liquid_glass_contract(self):
        response = self.client.get(reverse("login"))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "accounts/login.html")
        self.assertContains(response, 'class="login-card login-card--glass lg-surface lg-enter"')
        self.assertContains(response, 'id="lg-edge-refraction"')
        self.assertContains(response, "feDisplacementMap")
        self.assertContains(response, '<span class="login-card__lens" aria-hidden="true"></span>', html=True)
        self.assertContains(response, '<span class="login-card__rim" aria-hidden="true"></span>', html=True)
        self.assertContains(response, '<span class="login-card__sheen" aria-hidden="true"></span>', html=True)

    def test_login_preserves_form_and_theme_contracts(self):
        response = self.client.get(reverse("login"))
        content = response.content.decode()

        self.assertContains(response, "csrfmiddlewaretoken")
        self.assertEqual(content.count('id="theme-checkbox"'), 1)
        self.assertContains(response, "var useDark = savedTheme === 'dark';")
        self.assertContains(response, "const startsDark = currentTheme === 'dark';")
        self.assertContains(response, "document.documentElement.style.colorScheme")
        self.assertContains(response, "const THEME_REVEAL_DURATION = 620;")
        self.assertContains(response, "body.classList.contains('pref-reduce-motion')")
        self.assertContains(response, "body.classList.contains('pref-reduce-effects')")
        self.assertContains(response, "activeTransition.skipTransition()")
        self.assertContains(response, "typeof overlay.animate !== 'function'")
        self.assertNotContains(response, "themeTransitionInFlight")
        self.assertNotContains(response, "brightness(1.08) saturate(0.9)")
        self.assertNotContains(response, "!savedTheme && window.matchMedia('(prefers-color-scheme: dark)').matches")
        self.assertEqual(response.context["form"].fields["username"].widget.attrs["placeholder"], " ")
        self.assertEqual(response.context["form"].fields["password"].widget.attrs["placeholder"], " ")

    def test_login_includes_progressive_page_transition_contract(self):
        response = self.client.get(reverse("login"))

        self.assertContains(response, 'id="request-hub-page"')
        self.assertContains(response, 'class="request-hub-page"')
        self.assertContains(response, static("css/app.css") + "?v=")
        self.assertContains(response, "/static/js/page-transitions.")
        self.assertContains(response, "js?v=1")
        self.assertContains(response, "reqHubPageTransitionDirection")
        self.assertContains(response, "dataset.pageTransitionDirection")

    def test_login_includes_adaptive_navbar_contrast_contract(self):
        response = self.client.get(reverse("login"))

        self.assertContains(response, 'data-nav-surface="light"')
        self.assertContains(response, 'data-nav-default-surface="light"')
        self.assertContains(response, "/static/js/navbar-contrast.")
        self.assertContains(response, "js?v=1")
        self.assertContains(response, "navbar.dataset.navSurface = surface;")
        self.assertContains(response, "navbar.dataset.navDefaultSurface = surface;")
        self.assertContains(response, "requesthub:theme-changed")

    def test_login_loads_shared_semantic_theme_stylesheet(self):
        response = self.client.get(reverse("login"))

        self.assertContains(response, static("css/liquid-glass.css") + "?v=")

    def test_anonymous_homepage_renders_login_without_redirect(self):
        response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "accounts/login.html")

    def test_authenticated_homepage_redirects_to_dashboard(self):
        user = User.objects.create_user(
            username="home_user", password="x-Strong-Pass-123", role=User.Roles.ADMIN,
            must_change_password=False,
        )
        self.client.force_login(user)

        response = self.client.get("/")

        self.assertRedirects(response, reverse("hub:dashboard"), fetch_redirect_response=False)

    def test_login_page_does_not_expose_credentials(self):
        response = self.client.get(reverse("login"))
        html = response.content.decode()

        self.assertNotIn("@Password", html)
        self.assertNotIn("Default login", html)
        self.assertNotIn("default_password", html)


class LoginRoutingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username="login-routing-user", password="routing-test-password",
            role=User.Roles.ADMIN, must_change_password=False,
        )

    def test_login_links_use_root(self):
        self.assertEqual(reverse("login"), "/")
        self.assertEqual(reverse("landing"), "/")
        self.assertEqual(resolve("/").view_name, "login")

    def test_anonymous_protected_page_redirects_to_root(self):
        response = self.client.get("/accounts/profile/")

        self.assertRedirects(response, "/?next=/accounts/profile/")

    def test_logout_redirects_to_root(self):
        self.client.force_login(self.user)

        response = self.client.post(reverse("logout"))

        self.assertRedirects(response, "/")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_legacy_login_redirects_to_root(self):
        response = self.client.get("/accounts/login/")

        self.assertRedirects(response, "/")
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_legacy_login_preserves_query_string(self):
        response = self.client.get(
            "/accounts/login/?next=%2Faccounts%2Fprofile%2F%3Ftab%3Dsettings&role=admin&role=engineer"
        )

        self.assertRedirects(
            response, "/?next=%2Faccounts%2Fprofile%2F%3Ftab%3Dsettings&role=admin&role=engineer",
        )

    def test_legacy_head_redirects_to_root(self):
        response = self.client.head("/accounts/login/?next=%2Fdashboard%2F")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/?next=%2Fdashboard%2F")
        self.assertEqual(response.content, b"")

    def test_legacy_post_preserves_method_without_credentials_in_url(self):
        response = self.client.post(
            "/accounts/login/?next=%2Faccounts%2Fprofile%2F",
            {"username": self.user.username, "password": "routing-test-password"},
        )

        self.assertEqual(response.status_code, 307)
        self.assertEqual(response.url, "/?next=%2Faccounts%2Fprofile%2F")
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_root_and_legacy_login_preserve_successful_sign_in(self):
        for path in ("/", "/accounts/login/"):
            with self.subTest(path=path):
                self.client.logout()
                response = self.client.post(
                    path + "?next=%2Faccounts%2Fprofile%2F",
                    {"username": self.user.username, "password": "routing-test-password"},
                    follow=True,
                )

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.request["PATH_INFO"], "/accounts/profile/")
                self.assertEqual(self.client.session["_auth_user_id"], str(self.user.pk))
                if path == "/accounts/login/":
                    self.assertEqual(response.redirect_chain[0], ("/?next=%2Faccounts%2Fprofile%2F", 307))

    def test_login_animation_script_only_loads_with_welcome_overlay(self):
        self.user.show_login_banner = True
        self.user.save(update_fields=["show_login_banner"])
        destination = reverse("accounts:update")
        result = self.client.post(
            reverse("login"), {"username": self.user.username, "password": "routing-test-password", "next": destination},
            follow=True,
        )
        self.assertContains(result, "data-login-success-overlay")
        self.assertContains(result, static("js/login-success.js"))
        ordinary = self.client.get(destination)
        self.assertNotContains(ordinary, "data-login-success-overlay")
        self.assertNotContains(ordinary, static("js/login-success.js"))

    def test_legacy_invalid_credentials_render_validation_at_root(self):
        response = self.client.post(
            "/accounts/login/", {"username": self.user.username, "password": "incorrect-password"},
            follow=True,
        )

        self.assertEqual(response.redirect_chain, [("/", 307)])
        self.assertEqual(response.request["PATH_INFO"], "/")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].errors)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_legacy_post_keeps_csrf_protection(self):
        client = Client(enforce_csrf_checks=True)
        client.get("/")
        credentials = {"username": self.user.username, "password": "routing-test-password"}

        self.assertEqual(client.post("/accounts/login/", credentials).status_code, 403)
        response = client.post(
            "/accounts/login/?next=%2Faccounts%2Fprofile%2F",
            {**credentials, "csrfmiddlewaretoken": client.cookies["csrftoken"].value},
            follow=True,
        )

        self.assertEqual(response.redirect_chain[0], ("/?next=%2Faccounts%2Fprofile%2F", 307))
        self.assertEqual(client.session["_auth_user_id"], str(self.user.pk))

    def test_legacy_login_preserves_next_destination(self):
        response = self.client.post(
            "/accounts/login/?next=%2Faccounts%2Fprofile%2F",
            {"username": self.user.username, "password": "routing-test-password"},
            follow=True,
        )

        self.assertEqual(response.request["PATH_INFO"], "/accounts/profile/")
        self.assertEqual(response.redirect_chain, [("/?next=%2Faccounts%2Fprofile%2F", 307), ("/accounts/profile/", 302)])

    def test_legacy_login_rejects_external_next_destination(self):
        credentials = {"username": self.user.username, "password": "routing-test-password"}
        response = self.client.post(
            "/accounts/login/?next=https%3A%2F%2Fexample.com%2F", credentials,
        )

        self.assertEqual(response.status_code, 307)
        response = self.client.post(response.url, credentials)

        self.assertRedirects(response, "/dashboard/", fetch_redirect_response=False)
        self.assertEqual(self.client.session["_auth_user_id"], str(self.user.pk))

    def test_login_throttle_is_shared_with_legacy_route(self):
        for _ in range(LOGIN_THROTTLE_LIMIT):
            self.client.post(
                "/accounts/login/", {"username": self.user.username, "password": "incorrect-password"},
                follow=True,
            )

        response = self.client.post(
            "/", {"username": self.user.username, "password": "routing-test-password"},
        )

        self.assertContains(response, LOGIN_FAILURE_MESSAGE)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_authenticated_legacy_login_redirects_through_root(self):
        self.client.force_login(self.user)

        response = self.client.get("/accounts/login/")

        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertRedirects(self.client.get(response.url), "/dashboard/", fetch_redirect_response=False)
        self.assertEqual(self.client.session["_auth_user_id"], str(self.user.pk))

    def test_password_change_required_still_reaches_profile_from_both_routes(self):
        self.user.must_change_password = True
        self.user.save(update_fields=["must_change_password"])
        self.client.force_login(self.user)

        for path in ("/", "/accounts/login/"):
            with self.subTest(path=path):
                response = self.client.get(path, follow=True)

                self.assertEqual(response.request["PATH_INFO"], "/accounts/profile/")
                self.assertEqual(self.client.session["_auth_user_id"], str(self.user.pk))


class SharedLoginPolicyTests(TestCase):
    password = "Synthetic-login-fixture-937!"

    @classmethod
    def setUpTestData(cls):
        cls.staff, _ = User.objects.update_or_create(
            username="Admin1",
            defaults={"role": User.Roles.ADMIN, "is_staff": True, "is_active": True, "must_change_password": False},
        )
        cls.staff.set_password(cls.password)
        cls.staff.save(update_fields=["password"])

    def sign_in(self, route, username, password, **extra):
        return self.client.post(reverse(route), {"username": username, "password": password}, **extra)

    def test_app_case_aliases_and_admin_share_the_pre_hash_quota(self):
        for attempt, route in enumerate(("login", "admin:login", "login", "login", "admin:login"), 1):
            self.sign_in(route, " aDmIn1 ", "incorrect", REMOTE_ADDR=f"192.0.2.{attempt}")

        with patch.object(User, "check_password", autospec=True, side_effect=User.check_password) as check:
            denied = self.sign_in("admin:login", "Admin1", self.password, REMOTE_ADDR="192.0.2.20")
        self.assertEqual(denied.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)
        check.assert_not_called()

    def test_app_alias_and_admin_exact_case_preserve_identity_selection(self):
        duplicate = User.objects.create_user(
            username="admin1", password="Alternate-synthetic-fixture-844!", is_staff=True,
        )
        self.assertEqual(self.sign_in("login", "admin1", self.password).status_code, 302)
        self.assertEqual(self.client.session["_auth_user_id"], str(self.staff.pk))
        self.client.logout()
        self.assertEqual(self.sign_in("admin:login", "admin1", "Alternate-synthetic-fixture-844!").status_code, 302)
        self.assertEqual(self.client.session["_auth_user_id"], str(duplicate.pk))

    def test_successful_staff_login_preserves_next_even_for_a_non_admin_role(self):
        self.staff.role = User.Roles.ENGINEER
        self.staff.save(update_fields=["role"])
        destination = reverse("admin:password_change")
        response = self.client.post(reverse("admin:login"), {
            "username": "aDmIn1", "password": self.password, "next": destination,
        })
        self.assertRedirects(response, destination, fetch_redirect_response=False)
        self.assertEqual(self.client.session["_auth_user_id"], str(self.staff.pk))

    def test_admin_nonstaff_failure_matches_unknown_identity(self):
        self.staff.is_staff = False
        self.staff.save(update_fields=["is_staff"])
        rejected = self.sign_in("admin:login", "Admin1", self.password)
        unknown = self.sign_in("admin:login", "synthetic-absent", self.password)
        app_unknown = self.sign_in("login", "synthetic-absent", self.password)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertEqual(rejected.context["form"].non_field_errors(), unknown.context["form"].non_field_errors())
        self.assertEqual(unknown.context["form"].non_field_errors(), app_unknown.context["form"].non_field_errors())

    def test_temporary_password_requires_profile_change_before_admin_access(self):
        self.staff.must_change_password = True
        self.staff.save(update_fields=["must_change_password"])
        self.assertRedirects(
            self.client.post(reverse("admin:login"), {
                "username": "Admin1", "password": self.password, "next": reverse("admin:index"),
            }), reverse("admin:index"),
            fetch_redirect_response=False,
        )
        profile_url = reverse("accounts:update")
        for name in ("admin:index", "admin:accounts_user_changelist", "admin:password_change"):
            with self.subTest(name=name):
                self.assertRedirects(self.client.get(reverse(name)), profile_url, fetch_redirect_response=False)

        self.assertRedirects(self.client.post(reverse("admin:logout")), reverse("login"))
        self.assertNotIn("_auth_user_id", self.client.session)
        self.sign_in("admin:login", "Admin1", self.password)

        profile = self.client.get(profile_url)
        self.assertEqual(profile.status_code, 200)
        profile_fields = {
            "_form_version": profile.context["form"].initial["_form_version"],
            "banner_gradient": "default", "current_password": self.password, "save_password": "1",
        }
        unchanged = self.client.post(profile_url, {
            **profile_fields, "new_password1": self.password, "new_password2": self.password,
        })
        self.assertEqual(unchanged.status_code, 200)
        self.assertTrue(unchanged.context["form"].errors.get("new_password1"))

        new_password = "Different-Synthetic-fixture-621!"
        response = self.client.post(profile_url, {
            **profile_fields, "new_password1": new_password, "new_password2": new_password,
        })
        self.assertRedirects(response, profile_url)
        self.staff.refresh_from_db()
        self.assertFalse(self.staff.must_change_password)
        self.assertTrue(self.staff.check_password(new_password))
        self.assertEqual(self.client.get(reverse("admin:index")).status_code, 200)

    async def test_async_authentication_preserves_case_insensitivity_and_reserves_quota(self):
        request = RequestFactory().get("/", REMOTE_ADDR="192.0.2.27")
        user = await aauthenticate(request, username="aDmIn1", password=self.password)
        self.assertEqual(getattr(user, "pk", None), self.staff.pk)
        for _ in range(5):
            self.assertIsNone(await aauthenticate(request, username="Admin1", password="incorrect"))
        with patch.object(User, "check_password", autospec=True, side_effect=User.check_password) as check:
            self.assertIsNone(await aauthenticate(request, username="Admin1", password=self.password))
        check.assert_not_called()


class AccountSettingsTests(TestCase):
    def test_new_users_have_chatbot_disabled_by_default(self):
        user = User.objects.create_user(username="chatbot_default_user", password="TestPass123!")

        self.assertFalse(user.show_chatbot)


class ProfileSmokeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="smoke-profile", password="Example-password-937!",
            role=User.Roles.ADMIN, must_change_password=False,
        )
        self.client.force_login(self.user)

    def test_saved_profile_renders_for_every_role(self):
        for role in User.Roles.values:
            with self.subTest(role=role):
                self.user.role = role
                self.user.save(update_fields=["role"])
                response = self.client.get(reverse("accounts:update"))
                self.assertEqual(response.status_code, 200)
                self.assertTemplateUsed(response, "accounts/profile_form.html")
                self.assertIs(type(response.context["form"].instance), User)

    def test_saved_profile_post_and_reopen(self):
        opened = self.client.get(reverse("accounts:update"))
        response = self.client.post(reverse("accounts:update"), {
            "first_name": "Smoke", "last_name": "Profile", "email": "smoke@example.com",
            "phone_number": "", "department": "ESS", "banner_gradient": "blue",
            "_form_version": opened.context["form"].initial["_form_version"],
        })
        self.assertRedirects(response, reverse("accounts:update"))
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, "Smoke")
        self.assertEqual(self.user.department, "ESS")

    def test_profile_password_change_uses_login_throttle(self):
        url = reverse("accounts:update")
        opened = self.client.get(url)
        form_version = opened.context["form"].initial["_form_version"]
        for _ in range(6):
            response = self.client.post(url, {
                "first_name": "Smoke",
                "banner_gradient": "default",
                "current_password": "wrong-password",
                "new_password1": "Replacement-Synthetic-921!",
                "new_password2": "Replacement-Synthetic-921!",
                "_form_version": form_version,
            })
        self.assertEqual(response.status_code, 200)
        self.assertIn("current_password", response.context["form"].errors)
        self.user.refresh_from_db()
        self.assertFalse(self.user.check_password("Replacement-Synthetic-921!"))

    def test_non_admin_profile_save_keeps_the_stored_department(self):
        self.user.role = User.Roles.ENGINEER
        self.user.department = "HP"
        self.user.is_staff = True
        self.user.save(update_fields=["role", "department", "is_staff"])
        url = reverse("accounts:update")
        opened = self.client.get(url)
        response = self.client.post(url, {
            "first_name": "Profile", "department": "ESS", "banner_gradient": "default",
            "_form_version": opened.context["form"].initial["_form_version"],
        })
        self.assertRedirects(response, url)
        self.user.refresh_from_db()
        self.assertEqual(self.user.department, "HP")
        self.assertEqual(self.user.first_name, "Profile")

    def test_profile_settings_persist(self):
        response = self.client.post(reverse("accounts:update"), {
            "save_settings": "1", "pref_reduce_motion": "1", "pref_compact_tables": "1",
        })
        self.assertRedirects(response, reverse("accounts:update") + "#settings")
        self.user.refresh_from_db()
        self.assertTrue(self.user.pref_reduce_motion)
        self.assertTrue(self.user.pref_compact_tables)

    def test_settings_json_save_persists_only_preferences(self):
        names = ["pref_compact_tables", "pref_large_text", "pref_reduce_effects",
                 "pref_reduce_motion", "show_chatbot", "show_login_banner", "idle_timeout_enabled"]
        for enabled in [True, False]:
            with self.subTest(enabled=enabled):
                data = {"save_settings": "1", "first_name": "Unchanged", "banner_gradient": "rose"}
                if enabled:
                    data.update({name: "1" for name in names})
                response = self.client.post(reverse("accounts:update"), data, HTTP_ACCEPT="application/json")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {
                    "message": "Settings saved.", "idle_timeout_enabled": enabled,
                })
                self.user.refresh_from_db()
                for name in names:
                    self.assertEqual(getattr(self.user, name), enabled)
                self.assertEqual(self.user.first_name, "")
                self.assertEqual(self.user.banner_gradient, "default")

    def test_settings_have_labels_and_separate_admin_tools(self):
        response = self.client.get(reverse("accounts:update"))
        for name in ["pref_compact_tables", "pref_large_text", "pref_reduce_effects",
                     "pref_reduce_motion", "show_chatbot", "show_login_banner"]:
            self.assertContains(response, f'for="toggle_{name}"')
            self.assertContains(response, f'aria-describedby="toggle_{name}-help"')
        self.assertContains(response, 'id="settings-discard-btn"')
        self.assertContains(response, "This device only")
        self.assertContains(response, "Recovery Center")
        self.assertContains(response, "Validate &amp; Preview")
        self.user.role = User.Roles.REQUESTOR
        self.user.save(update_fields=["role"])
        response = self.client.get(reverse("accounts:update"))
        self.assertNotContains(response, 'id="restore-form"')
        self.assertNotContains(response, 'id="profile-panel-backup"')

    @staticmethod
    def _body_tag(response):
        return re.search(r"<body[^>]*>", response.content.decode()).group(0)

    def test_themes_persist_for_every_role_without_changing_profile(self):
        other = User.objects.create_user(username="other-theme", banner_gradient="blue")
        for index, (theme, _) in enumerate(User.BANNER_GRADIENT_CHOICES):
            role = User.Roles.values[index % len(User.Roles.values)]
            with self.subTest(role=role, theme=theme):
                self.user.role = role
                self.user.save(update_fields=["role"])
                response = self.client.post(reverse("accounts:update"), {
                    "save_theme": "1", "banner_gradient": theme,
                    "custom_theme_primary": "#2563EB", "custom_theme_secondary": "#7c3aed",
                    "custom_theme_tertiary": "#06b6d4",
                    "first_name": "Must not change", "show_chatbot": "1",
                })
                self.assertRedirects(response, reverse("accounts:update") + "#themes")
                self.user.refresh_from_db()
                self.assertEqual(self.user.banner_gradient, theme)
                self.assertEqual(self.user.first_name, "")
                self.assertFalse(self.user.profile_completed)
                self.assertFalse(self.user.show_chatbot)
                reopened = self.client.get(reverse("accounts:update"))
                self.assertIn(f'data-account-theme="{theme}"', self._body_tag(reopened))
                self.assertContains(reopened, "Apply Theme")
                self.assertEqual("account-themed" in self._body_tag(reopened), theme != "default")
                from django.templatetags.static import static
                self.assertContains(reopened, static("css/account-themes.css"))
        other.refresh_from_db()
        self.assertEqual(other.banner_gradient, "blue")

    @patch("accounts.models.timezone.localdate", new=lambda **kwargs: date(2027, 1, 1))
    def test_christmas_theme_can_be_selected_and_saved_outside_the_season(self):
        page = self.client.get(reverse("accounts:update"))
        self.assertContains(page, 'type="radio" name="banner_gradient" value="christmas"', count=1)
        self.assertContains(page, 'id="christmas-effects-toggle"')
        from django.templatetags.static import static
        self.assertContains(page, static('css/christmas-theme.css'))
        self.assertContains(page, static('js/christmas-theme.js'))
        self.assertContains(page, static('css/christmas-lights.css'))
        self.assertContains(page, static('js/christmas-lights.js'))
        self.assertContains(page, 'data-seasonal-lights-theme="christmas"')
        self.assertRegex(page.content.decode(), r'<nav\b[^>]*class="(?:[^"]*\s)?seasonal-lights(?=[\s"])')
        response = self.client.post(reverse("accounts:update"), {
            "save_theme": "1", "banner_gradient": "christmas",
        })
        self.assertRedirects(response, reverse("accounts:update") + "#themes")
        self.user.refresh_from_db()
        self.assertEqual(self.user.account_theme, "christmas")
        self.assertFalse(self.user.profile_completed)
        reopened = self.client.get(reverse("accounts:update"))
        self.assertIn('data-account-theme="christmas"', self._body_tag(reopened))
        self.assertContains(reopened, 'name="banner_gradient" value="christmas" checked')
        self.assertContains(reopened, "Cancel preview")

    @patch("accounts.models.timezone.localdate", new=lambda **kwargs: date(2027, 1, 1))
    def test_new_accounts_start_on_default_theme_outside_the_christmas_window(self):
        self.assertEqual(self.user.banner_gradient, "default")
        response = self.client.get(reverse("accounts:update"))
        self.assertContains(response, '<body data-account-theme="default"')
        self.assertNotIn("account-themed", self._body_tag(response))

    def test_custom_palette_saves_normalizes_and_styles_body(self):
        response = self.client.post(reverse("accounts:update"), {
            "save_theme": "1", "banner_gradient": "custom",
            "custom_theme_primary": "#FACC15", "custom_theme_secondary": "#7C3AED",
            "custom_theme_tertiary": "#06B6D4",
        })
        self.assertRedirects(response, reverse("accounts:update") + "#themes")
        self.user.refresh_from_db()
        self.assertEqual(self.user.custom_theme_colors, ("#facc15", "#7c3aed", "#06b6d4"))
        page = self.client.get(reverse("accounts:update"))
        self.assertContains(page, 'data-account-theme="custom"')
        self.assertContains(page, "--account-c1: #facc15")
        self.assertIn("account-themed", self._body_tag(page))
        # A light primary is darkened so white button text stays readable.
        accent = custom_theme_vars(*self.user.custom_theme_colors)["--account-accent"]
        self.assertGreaterEqual(contrast_ratio(accent, "#ffffff"), 4.5)

    def test_custom_palette_requires_three_valid_colors(self):
        for data in [
            {},
            {"custom_theme_primary": "#2563eb", "custom_theme_secondary": "#7c3aed"},
            {"custom_theme_primary": "red", "custom_theme_secondary": "#7c3aed", "custom_theme_tertiary": "#06b6d4"},
            {"custom_theme_primary": "#2563eb", "custom_theme_secondary": "#7c3aed", "custom_theme_tertiary": "url(x)"},
        ]:
            with self.subTest(data=data):
                response = self.client.post(reverse("accounts:update"), {"save_theme": "1", "banner_gradient": "custom", **data})
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context["theme_form"].errors)
                self.assertContains(response, 'id="theme-errors"')
                self.user.refresh_from_db()
                self.assertEqual(self.user.banner_gradient, "default")
                self.assertEqual(self.user.custom_theme_colors, ("", "", ""))

    def test_switching_away_from_custom_keeps_saved_palette(self):
        palette = {"custom_theme_primary": "#2563eb", "custom_theme_secondary": "#7c3aed", "custom_theme_tertiary": "#06b6d4"}
        self.client.post(reverse("accounts:update"), {"save_theme": "1", "banner_gradient": "custom", **palette})
        self.client.post(reverse("accounts:update"), {
            "save_theme": "1", "banner_gradient": "teal",
            "custom_theme_primary": "#000000", "custom_theme_secondary": "#000000", "custom_theme_tertiary": "#000000",
        })
        self.user.refresh_from_db()
        self.assertEqual(self.user.banner_gradient, "teal")
        self.assertEqual(self.user.custom_theme_colors, ("#2563eb", "#7c3aed", "#06b6d4"))

    @patch("accounts.models.timezone.localdate", new=lambda **kwargs: date(2027, 1, 1))
    def test_incomplete_custom_theme_falls_back_to_default(self):
        User.objects.filter(pk=self.user.pk).update(banner_gradient="custom")
        response = self.client.get(reverse("accounts:update"))
        self.assertContains(response, 'data-account-theme="default"')

    def test_theme_validation_retains_saved_theme(self):
        for value in ["invalid", "", "<script>"]:
            with self.subTest(value=value):
                response = self.client.post(reverse("accounts:update"), {
                    "save_theme": "1", "banner_gradient": value,
                })
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context["theme_form"].errors)
                self.assertContains(response, 'id="theme-errors"')
                self.user.refresh_from_db()
                self.assertEqual(self.user.banner_gradient, "default")

    def test_legacy_banner_save_uses_account_theme(self):
        response = self.client.post(reverse("accounts:update"), {
            "save_banner": "1", "banner_gradient": "teal",
        })
        self.assertRedirects(response, reverse("accounts:update") + "#themes")
        self.user.refresh_from_db()
        self.assertEqual(self.user.banner_gradient, "teal")

    def test_theme_picker_only_offers_current_presets_and_preserves_retired_theme(self):
        User.objects.filter(pk=self.user.pk).update(banner_gradient="forest", christmas_default_overridden=True)
        response = self.client.get(reverse("accounts:update"))
        radios = re.findall(r'type="radio" name="banner_gradient" value="([^"]+)"', response.content.decode())
        self.assertEqual(radios, ["default", "blue", "teal", "violet", "amber", "oled", "christmas"])
        self.assertIn('data-account-theme="forest"', self._body_tag(response))
        self.user.refresh_from_db()
        self.assertEqual(self.user.banner_gradient, "forest")
        self.assertNotContains(response, "Edit Banner")
        self.assertNotContains(response, "Save Banner")

    def test_anonymous_profile_redirects_to_login(self):
        self.client.logout()
        response = self.client.get(reverse("accounts:update"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response.url)


class SecretHygieneTests(TestCase):
    root = Path(__file__).resolve().parents[1]
    secret_keys: ClassVar[set[str]] = {
        "DJANGO_SECRET_KEY",
        "DB_USER",
        "DB_PASSWORD",
        "ACS_EMAIL_CONNECTION_STRING",
        "ACS_EMAIL_SENDER",
        "PHILDATA_TENANT_ID",
        "PHILDATA_CLIENT_ID",
        "PHILDATA_CLIENT_SECRET",
    }

    def test_landing_template_does_not_document_default_login(self):
        landing = (self.root / "templates" / "landing.html").read_text(encoding="utf-8")

        self.assertNotIn("Default login", landing)
        self.assertNotIn("default_password", landing)
        self.assertNotIn("default_username", landing)

    def test_settings_do_not_ship_a_shared_user_password(self):
        self.assertFalse(hasattr(settings, "DEFAULT_USER_PASSWORD"))

    def test_env_files_are_ignored_and_example_has_no_secret_values(self):
        gitignore = (self.root / ".gitignore").read_text(encoding="utf-8")
        dockerignore = (self.root / ".dockerignore").read_text(encoding="utf-8")
        example = (self.root / ".env.example").read_text(encoding="utf-8")

        self.assertIn(".env", gitignore)
        self.assertIn(".env.*", gitignore)
        self.assertIn("!.env.example", gitignore)
        self.assertIn(".env", dockerignore)
        self.assertIn(".env.*", dockerignore)
        self.assertNotIn("DJANGO_DEFAULT_USER_PASSWORD", example)

        for line in example.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, _, value = stripped.partition("=")
            if key in self.secret_keys:
                self.assertEqual(value, "", msg=f"{key} must be empty in .env.example")
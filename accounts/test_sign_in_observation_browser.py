"""Optional Chromium tests: RUN_SIGN_IN_OBSERVATION_BROWSER_TESTS=1."""

import os
from contextlib import contextmanager
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.cache import cache
from django.test import RequestFactory, override_settings

from accounts.models import SignInLog, User
from accounts.observation_proof import generate_keypair
from accounts.observer import OBSERVATION_PATH, observe

ISSUER = 'https://observer.example'


@skipUnless(os.getenv('RUN_SIGN_IN_OBSERVATION_BROWSER_TESTS') == '1', 'Optional Playwright checks')
class SignInObservationBrowserTests(StaticLiveServerTestCase):
    host = '127.0.0.1'

    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            username='synthetic-observer', password='synthetic-pass', role=User.Roles.ENGINEER,
            email='fixture@example.com', phone_number='1234567890', profile_photo='profile_photos/sample.png',
            profile_completed=True, must_change_password=False,
        )
        private, public = generate_keypair()
        self.enterContext(override_settings(
            DEBUG=True, CHRISTMAS_LOGIN_THEME_ENABLED=False, TRUSTED_PROXY_CIDRS=[],
            SIGN_IN_F5_ENABLED=True, SIGN_IN_F5_ORIGIN=self.live_server_url,
            SIGN_IN_F5_OBSERVER_URL=ISSUER, SIGN_IN_F5_PUBLIC_KEY=public, PUBLIC_BASE_URL=ISSUER,
            SIGN_IN_OBSERVER_PRIVATE_KEY=private, SIGN_IN_OBSERVER_ORIGINS=(self.live_server_url,),
        ))
        self.enterContext(patch('accounts.observer.approximate_location', return_value='Example City'))
        self.observations = []
        self.local_posts = []
        self.allow_cors = True

    def route(self, route):
        req = route.request
        if req.url.startswith(self.live_server_url + '/'):
            if req.url.endswith('/profile_photos/sample.png'):
                return route.fulfill(status=204)
            if OBSERVATION_PATH in req.url:
                self.local_posts.append(req.url)
            return route.continue_()
        if req.url != ISSUER + OBSERVATION_PATH:
            return route.abort()
        headers = req.all_headers()
        peer = '8.8.8.8' if not self.observations else '1.1.1.1'
        if req.method == 'GET':
            self.observations.append(headers)
        request = RequestFactory().generic(
            req.method, OBSERVATION_PATH, REMOTE_ADDR=peer, HTTP_ORIGIN=headers.get('origin', ''),
            HTTP_X_OBSERVATION_CHALLENGE=headers.get('x-observation-challenge', ''),
        )
        response = observe(request)
        if not self.allow_cors:
            response['Access-Control-Allow-Origin'] = 'https://different.example'
        route.fulfill(status=response.status_code, headers=dict(response.items()), body=response.content)

    @contextmanager
    def pages(self, **options):
        from playwright.sync_api import sync_playwright

        # Close Playwright's event loop before calling the synchronous ORM.
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = browser.new_context(reduced_motion='reduce', **options)
                context.set_default_timeout(6000)
                context.route('**/*', self.route)
                yield context
            finally:
                browser.close()

    def submit(self, page, *, success=False, consent=False):
        page.goto(self.live_server_url + '/')
        if consent:
            checkbox = page.get_by_role('checkbox', name='Include my browser')
            self.assertFalse(checkbox.is_checked())
            checkbox.check()
        page.fill('[name=username]', self.user.username)
        page.fill('[name=password]', 'synthetic-pass' if success else 'wrong')
        page.click('form.login-form button[type=submit]')

    def test_two_tabs_save_separate_estimates_for_failure_and_success(self):
        with self.pages() as context:
            for width, success in ((375, False), (1340, True)):
                page = context.new_page()
                page.set_viewport_size({'width': width, 'height': 900})
                with page.expect_response(self.live_server_url + OBSERVATION_PATH + 'complete/') as saved:
                    self.submit(page, success=success, consent=True)
                self.assertEqual(saved.value.status, 204)
                if not success:
                    self.assertFalse(page.locator('[name=include_browser_ip]').is_checked())
                    self.assertIn(ISSUER, page.locator('#observation-notice').inner_text())
                    self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), width)
        self.assertEqual(len(self.observations), 2)
        for headers in self.observations:
            self.assertEqual(headers['origin'], self.live_server_url)
            self.assertRegex(headers['x-observation-challenge'], r'^[a-zA-Z0-9_-]{43}$')
            self.assertFalse({'cookie', 'authorization', 'referer', 'x-csrftoken'} & headers.keys())
        for outcome, ip in [('failed', '8.8.8.8'), ('signed_in', '1.1.1.1')]:
            log = SignInLog.objects.get(outcome=outcome)
            self.assertEqual((log.ip_address, log.ip_source, log.ip_location), ('127.0.0.1', 'peer', ''))
            self.assertEqual((log.browser_public_ip, log.browser_ip_location), (ip, 'Example City'))

    def test_no_traffic_without_consent_or_javascript(self):
        for javascript in (True, False):
            with self.pages(java_script_enabled=javascript) as context:
                page = context.new_page()
                self.submit(page, success=not javascript)
                page.wait_for_load_state('networkidle')
        self.assertEqual(self.local_posts, [])
        self.assertEqual(self.observations, [])
        self.assertEqual(SignInLog.objects.filter(browser_public_ip='').count(), 2)

    def test_invalid_form_resets_consent_without_contacting_observer(self):
        with self.pages() as context:
            page = context.new_page()
            page.goto(self.live_server_url + '/')
            checkbox = page.locator('[name=include_browser_ip]')
            checkbox.check()
            page.click('form.login-form button[type=submit]')
            page.wait_for_load_state('networkidle')
            self.assertFalse(checkbox.is_checked())
        self.assertFalse(self.observations)
        self.assertFalse(SignInLog.objects.exists())

    def test_closing_the_result_tab_with_an_unanswered_request_leaves_the_log_intact(self):
        with self.pages() as context:
            page = context.new_page()
            page.route(ISSUER + OBSERVATION_PATH, lambda route: None)
            with page.expect_request(ISSUER + OBSERVATION_PATH):
                self.submit(page, success=True, consent=True)
            self.assertIn('/dashboard/', page.url)
            page.close()
        self.assertEqual(SignInLog.objects.get(outcome='signed_in').browser_public_ip, '')

    def test_observer_timeout_does_not_hold_login_open_or_retry(self):
        with self.pages() as context:
            page = context.new_page()
            delayed = []
            page.route(ISSUER + OBSERVATION_PATH, lambda route: delayed.append(route))
            with page.expect_event('requestfailed', predicate=lambda req: req.url == ISSUER + OBSERVATION_PATH,
                                   timeout=10000):
                self.submit(page, success=True, consent=True)
                page.wait_for_url('**/dashboard/', wait_until='domcontentloaded')
            self.assertEqual(len(delayed), 1)
            delayed[0].abort()
            self.assertEqual(self.local_posts, [self.live_server_url + OBSERVATION_PATH + 'challenge/'])
        self.assertEqual(SignInLog.objects.get(outcome='signed_in').browser_public_ip, '')

    def test_blocked_observation_never_changes_sign_in(self):
        self.allow_cors = False
        with self.pages() as context:
            page = context.new_page()
            self.submit(page, consent=True, success=True)
            page.wait_for_load_state('networkidle')
        self.assertEqual(len(self.observations), 1)
        self.assertEqual(len(self.local_posts), 1)
        self.assertEqual(SignInLog.objects.get(outcome='signed_in').browser_public_ip, '')

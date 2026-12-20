"""Run with RUN_DEVICE_LOCATION_BROWSER_TESTS=1 and isolated Chromium."""

import os
from tempfile import TemporaryDirectory
from unittest import skipUnless

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse

from accounts.models import User
from hub.test_offline_location import create_synthetic_packs


@skipUnless(os.getenv('RUN_DEVICE_LOCATION_BROWSER_TESTS') == '1', 'Optional Playwright checks')
@override_settings(
    DEBUG=True, SIGN_IN_DEVICE_LOCATION_ENABLED=True, CHRISTMAS_LOGIN_THEME_ENABLED=False,
    STORAGES={
        'default': {'BACKEND': 'django.core.files.storage.InMemoryStorage'},
        'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
    },
)
class DeviceLocationBrowserTests(StaticLiveServerTestCase):
    host = '127.0.0.1'

    def setUp(self):
        from playwright.sync_api import sync_playwright

        cache.clear()
        self.user = User.objects.create_user(
            username='sample-admin', password='example-pass', role=User.Roles.ADMIN,
            profile_completed=True, must_change_password=False, show_login_banner=False,
            email='sample@example.com', phone_number='1234567890', profile_photo='profile_photos/sample.png',
        )
        pack = create_synthetic_packs(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(SIGN_IN_PLACE_DB=pack['place_db'], SIGN_IN_MAP_MBTILES=pack['map_db']))
        self.complete = self.live_server_url + reverse('accounts:device-location-complete')
        self.activity = self.live_server_url + reverse('hub:management') + '?tab=activity'
        playwright = self.enterContext(sync_playwright())
        self.browser = playwright.chromium.launch()
        self.addCleanup(self.browser.close)
        self.errors = []
        self.requests = []

    def page(self, width=1280, **options):
        page = self.browser.new_page(viewport={'width': width, 'height': 900}, reduced_motion='reduce', **options)
        page.set_default_timeout(6000)
        page.on('pageerror', lambda error: self.errors.append(str(error)))
        page.on('request', lambda request: self.requests.append(request.url))
        page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(self.live_server_url + '/')
                   else route.fulfill(status=204))
        page.route('**/profile_photos/sample.png', lambda route: route.fulfill(status=204))
        page.add_init_script('''
            window.positionCalls = 0;
            navigator.geolocation.getCurrentPosition = (success, failure, opts) => {
                window.positionCalls++;
                if (window.denyPosition) return failure({code: 1});
                if (opts.maximumAge !== 0 || opts.timeout !== 15000) throw Error('Bad reading options');
                success({coords: {latitude: 14.5, longitude: 120.5, accuracy: 7000}, timestamp: Date.now()});
            };
        ''')
        return page

    def login(self, page, password='example-pass', *, disable_transition=False):
        page.goto(self.live_server_url + '/')
        if disable_transition:
            # Chromium can reveal the dashboard before its transition stylesheet loads.
            page.add_style_tag(content='@view-transition { navigation: none; }')
        page.fill('[name=username]', self.user.username)
        page.fill('[name=password]', password)
        page.click('form.login-form button[type=submit]')

    def test_failed_sign_in_never_requests_a_position(self):
        page = self.page()
        self.login(page, 'incorrect')
        page.wait_for_load_state('networkidle')
        self.assertEqual(page.locator('#device-location-offer').count(), 0)
        self.assertEqual(page.evaluate('positionCalls'), 0)
        self.assertFalse(any('/device-location/' in url for url in self.requests))

    @override_settings(SIGN_IN_PLACE_DB='', SIGN_IN_MAP_MBTILES='')
    def test_coordinates_only_consent_and_saved_detail(self):
        page = self.page(375)
        self.login(page, disable_transition=True)
        share = page.get_by_role('button', name='Share', exact=True)
        share.wait_for()
        notice = page.locator('#location-terms').inner_text()
        self.assertIn('coordinates, accuracy radius and capture time', notice)
        self.assertIn('Sign-In Logs', notice)
        self.assertIn('indefinitely', notice)
        self.assertNotRegex(notice.lower(), r'\b(map|place)\b')
        self.assertEqual(page.evaluate('positionCalls'), 0)
        with page.expect_response(self.complete) as saved:
            share.click()
        self.assertEqual(saved.value.status, 204)
        self.assertEqual(page.evaluate('positionCalls'), 1)
        page.goto(self.activity, wait_until='networkidle')
        self.assertFalse(share.is_visible())
        self.requests.clear()
        page.locator('.mgmt-network-toggle').first.click()
        panel = page.locator('.mgmt-device').first
        panel.get_by_text('7000 m accuracy radius', exact=False).wait_for()
        detail = panel.inner_text()
        self.assertIn('14.5, 120.5', detail)
        self.assertIn('PHT', detail)
        self.assertNotRegex(detail.lower(), r'\b(map|place)\b|sign_in_')
        self.assertEqual(panel.locator('img').count(), 0)
        self.assertTrue(all(url.startswith(self.live_server_url + '/') for url in self.requests))
        self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), 375)
        self.assertEqual(self.errors, [])

    def test_one_reading_then_on_demand_map(self):
        page = self.page(375)
        self.login(page, disable_transition=True)
        share = page.get_by_role('button', name='Share', exact=True)
        share.wait_for()
        notice = page.locator('#location-terms').inner_text()
        self.assertIn('place name', notice)
        self.assertIn('map pin', notice)
        self.assertEqual(page.evaluate('positionCalls'), 0)
        self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), 375)
        with page.expect_response(self.complete) as saved:
            share.press('Enter')
        self.assertEqual(saved.value.status, 204)
        self.assertEqual(page.evaluate('positionCalls'), 1)
        page.get_by_text('One location reading was shared', exact=False).wait_for()
        page.reload(wait_until='networkidle')
        self.assertFalse(share.is_visible())
        page.goto(self.activity)
        self.assertFalse(any('/management/activity/' in url for url in self.requests))
        self.requests.clear()
        toggle = page.locator('.mgmt-network-toggle').first
        toggle.press('Enter')
        panel = page.locator('.mgmt-device').first
        panel.locator('img').wait_for()
        self.assertIn('Sample City, Sample Province, Philippines', panel.inner_text())
        self.assertIn('7000 m accuracy radius', panel.inner_text())
        self.assertTrue(panel.locator('img').evaluate('(img) => img.naturalWidth > 0'))
        self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), 375)
        self.assertTrue(all(url.startswith(self.live_server_url + '/') for url in self.requests))
        self.assertFalse(any('14.5' in url or '120.5' in url for url in self.requests))
        toggle.press('Space')
        self.assertEqual(panel.locator('img').count(), 0)
        self.assertEqual(self.errors, [])

    def test_landing_on_activity_updates_the_current_row_without_a_reload(self):
        page = self.page()
        page.goto(self.live_server_url + '/?next=/management/%3Ftab%3Dactivity')
        page.fill('[name=username]', self.user.username)
        page.fill('[name=password]', 'example-pass')
        page.click('form.login-form button[type=submit]')
        page.get_by_role('button', name='Share', exact=True).click()
        toggle = page.locator('.mgmt-network-toggle').first
        toggle.get_by_text('Device location shared').wait_for()
        self.assertFalse(any('/management/activity/' in url for url in self.requests))
        toggle.click()
        page.locator('.mgmt-device img').wait_for()

    def test_not_now_and_browser_denial_never_retry(self):
        for action, calls, label in [('Not now', 0, 'Not shared'), ('Share', 1, 'Permission denied')]:
            with self.subTest(action=action):
                page = self.page()
                self.login(page)
                page.evaluate('window.denyPosition = true')
                with page.expect_response(self.complete) as saved:
                    page.get_by_role('button', name=action, exact=True).click()
                self.assertEqual(saved.value.status, 204)
                self.assertEqual(page.evaluate('positionCalls'), calls)
                page.goto(self.activity)
                self.assertFalse(page.locator('#device-location-offer').is_visible())
                page.locator('.mgmt-network-toggle').first.click()
                self.assertIn(label, page.locator('.mgmt-device').first.inner_text())
                page.close()
        self.assertFalse(any('/management/activity/' in url for url in self.requests))

    def test_javascript_disabled_leaves_login_usable(self):
        page = self.page(java_script_enabled=False)
        self.login(page)
        page.goto(self.activity)
        self.assertTrue(page.locator('#activity-pane').is_visible())
        self.assertFalse(page.locator('#device-location-offer').is_visible())
        self.assertNotIn(self.complete, self.requests)

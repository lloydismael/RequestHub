import base64
import itertools
import os
import re
from datetime import UTC, date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest import skipUnless
from unittest.mock import patch
from urllib.parse import urlsplit

from django import forms
from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.core.paginator import Paginator
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, override_settings

from accounts.forms import ProfileForm, RoleAuthenticationForm, ThemeForm
from accounts.models import User
from request_hub.test_html_helpers import extract_scripts, omit_script_elements

if TYPE_CHECKING:
    from playwright.sync_api import Page, Route


class MobileTemplateTests(SimpleTestCase):
    def test_sqr_refresh_script_fixtures_handle_html_tag_variations(self):
        html = (
            '<p>Before</p><SCRIPT>window.refreshSqrReports = true;</SCRIPT >'
            "<script TYPE='application/json'>{\"value\": 1}</script >"
            '<script type="application/json" src="/external.js"></script><p>After</p>'
        )
        self.assertEqual(
            omit_script_elements(html, keep_json_data=True),
            '<p>Before</p><script TYPE=\'application/json\'>{"value": 1}</script ><p>After</p>',
        )
        self.assertEqual(
            [script for attrs, script in extract_scripts(html) if not attrs],
            ['window.refreshSqrReports = true;'],
        )

    def test_mobile_styles_follow_page_specific_styles(self):
        base = (settings.BASE_DIR / 'templates' / 'base.html').read_text(encoding='utf-8')
        self.assertTrue('css/mobile.css' in base, 'Shared mobile stylesheet is missing')
        self.assertGreater(base.index('css/mobile.css'), base.index('{% block extra_head %}'))

    def test_profile_uses_shared_phone_breakpoint(self):
        profile = (settings.BASE_DIR / 'templates' / 'accounts' / 'profile_form.html').read_text(encoding='utf-8')
        self.assertTrue("window.matchMedia('(max-width: 767.98px)')" in profile,
                        'Profile breakpoint must match the shared phone breakpoint')


@skipUnless(os.environ.get('RUN_MOBILE_BROWSER_TESTS') == '1',
            'Set RUN_MOBILE_BROWSER_TESTS=1 with Playwright/Chromium for layout regressions')
@override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class MobileBrowserTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        definitions = patch('hub.form_editor.get_definition', return_value=None)
        definitions.start()
        cls.addClassCleanup(definitions.stop)
        from playwright.sync_api import sync_playwright
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch()
        cls.bootstrap = Path(os.environ['MOBILE_BOOTSTRAP_CSS']).read_text(encoding='utf-8')
        base = (settings.BASE_DIR / 'templates' / 'base.html').read_text(encoding='utf-8')
        cls.mode_script = next(script for attrs, script in extract_scripts(base)
                               if 'src' not in attrs and 'function syncViewMode' in script)
        cls.navbar_script = next(script for attrs, script in extract_scripts(base)
                                 if 'src' not in attrs and '// Nav avatar dropdown' in script)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()
        super().tearDownClass()

    def context(self, anonymous=False):
        request = RequestFactory().get('/dashboard/')
        request.user = AnonymousUser() if anonymous else User(username='mobile-fixture', role=User.Roles.ADMIN)
        return {'request': request, 'user': request.user, 'requests': [], 'role': 'admin',
                'page_obj': Paginator(range(60), 50).page(1), 'page_size': 50,
                'pagination_next': '?page=2', 'active_sqr_tab': 'proposal',
                'form': RoleAuthenticationForm() if anonymous else ProfileForm(instance=request.user),
                'theme_form': None if anonymous else ThemeForm(instance=request.user)}

    def page(self, width=390, height=844, template=None, dark=False, fixture=None, scripts=None, *, mobile=True):
        context = self.browser.new_context(viewport={'width': width, 'height': height},
                                           is_mobile=mobile, has_touch=mobile)
        self.addCleanup(context.close)
        page = context.new_page()
        page.set_default_timeout(3000)
        page.route('**/*', lambda route: route.abort())
        html = render_to_string(template, fixture or self.context(anonymous=template == 'accounts/login.html')) if template else (
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<main class="container"></main>')
        # Retain inert chart data only for fixtures that opt into local scripts.
        html = omit_script_elements(html, keep_json_data=scripts is not None)

        def inline_styles(match):
            href = re.search(r'href="([^"]+)"', match.group())
            if not href:
                return ''
            url = href[1].split('?')[0]
            if 'bootstrap.min.css' in url:
                return '<style>' + self.bootstrap + '</style>'
            if url.startswith(settings.STATIC_URL) and url.endswith('.css'):
                path = settings.BASE_DIR / 'static' / url[len(settings.STATIC_URL):]
                if path.is_file():
                    return '<style>' + path.read_text(encoding='utf-8') + '</style>'
            return ''

        html = re.sub(r'<link\b[^>]*>', inline_styles, html)
        page.set_content(html)
        if not template:
            page.add_style_tag(content=self.bootstrap)
            for name in ('app', 'liquid-glass', 'liquid-glass-dashboard', 'liquid-glass-ambient', 'mobile'):
                path = settings.BASE_DIR / 'static' / 'css' / (name + '.css')
                if path.exists():
                    page.add_style_tag(content=path.read_text(encoding='utf-8'))
        page.evaluate("document.body.classList.add('lg-enter-ready')")
        page.evaluate(self.mode_script)
        if dark:
            page.evaluate("document.body.classList.add('dark-mode')")
        for script in scripts or ():
            if script.is_file():
                page.add_script_tag(content=script.read_text(encoding='utf-8'))
        return page

    def admin_profile_page(self, *, dark=False, native_dialog=True, theme=None):
        fixture = {**self.context(), 'show_classic_sqr_tracker': True, 'backup_max_bytes': 25 * 1024 * 1024}
        if theme:
            user = fixture['user']
            user.christmas_default_overridden = True
            user.banner_gradient = theme
            if theme == 'custom':
                user.custom_theme_primary, user.custom_theme_secondary, user.custom_theme_tertiary = (
                    '#2563eb', '#7c3aed', '#06b6d4')
            fixture['theme_form'] = ThemeForm(instance=user)
        template = 'accounts/profile_form.html'
        page = self.page(width=320, template=template, dark=dark, fixture=fixture, scripts=())
        if not native_dialog:
            page.evaluate('HTMLDialogElement.prototype.showModal = undefined')
        script = next(script for attrs, script in extract_scripts(render_to_string(template, fixture))
                      if not attrs and '// Tab switching' in script)
        page.add_script_tag(content=script)
        page.add_script_tag(path=settings.BASE_DIR / 'static' / 'js' / 'sqr-classic-visibility.js')
        page.get_by_role('button', name='Themes' if theme else 'Personalization', exact=True).first.click()
        return page

    def test_theme_keyboard_preview_reflows_and_respects_appearance(self):
        from playwright.sync_api import expect

        page = self.admin_profile_page(theme='default')
        page.emulate_media(reduced_motion='reduce')
        base = (settings.BASE_DIR / 'templates' / 'base.html').read_text(encoding='utf-8')
        page.add_script_tag(content=next(script for _, script in extract_scripts(base) if 'const safelyReadTheme' in script))
        form = page.locator('#profile-theme-form')
        apply = form.get_by_role('button', name='Apply Theme')
        expect(apply).to_be_disabled()
        page.add_script_tag(path=settings.BASE_DIR / 'static' / 'js' / 'christmas-theme.js')
        form.get_by_role('radio', name='Default').press('ArrowLeft')
        christmas = form.get_by_role('radio', name='Christmas')
        expect(christmas).to_be_checked()
        expect(form.locator('#christmas-controls')).to_be_visible()
        christmas.press('ArrowLeft')
        expect(form.locator('#christmas-controls')).to_be_hidden()
        expect(form.get_by_role('radio', name='Black OLED')).to_be_checked()
        expect(form.locator('.account-theme-option:has(:focus-visible)')).to_have_css('outline-style', 'solid')
        expect(apply).to_be_enabled()
        black = 'rgb(0, 0, 0)'
        body = page.locator('body')
        expect(body).not_to_have_css('background-color', black)
        toggle = page.locator('label[for="theme-checkbox"]')
        toggle.click()
        for surface in (body, page.locator('.navbar'), form.locator('.profile-card')):
            expect(surface).to_have_css('background-color', black)
            expect(surface).to_have_css('background-image', 'none')
        page.add_style_tag(content='html { font-size: 20px !important; }')
        for width, height in ((320, 640), (375, 812), (812, 375), (1440, 960)):
            with self.subTest(width=width):
                page.set_viewport_size({'width': width, 'height': height})
                self.assertTrue(form.locator('.account-theme-option').evaluate_all('''async options => {
                    await document.fonts.ready;
                    return options.every(option => {
                        const box = option.getBoundingClientRect();
                        return box.left >= 0 && box.right <= innerWidth && box.height >= 44
                            && option.scrollWidth <= option.clientWidth;
                    });
                }'''))
        toggle.click()
        expect(body).not_to_have_css('background-color', black)
        expect(body).to_have_attribute('data-account-theme', 'oled')
        form.get_by_role('button', name='Cancel preview').click()
        expect(form.get_by_role('radio', name='Default')).to_be_checked()
        expect(body).to_have_attribute('data-account-theme', 'default')
        expect(apply).to_be_disabled()

    def test_saved_theme_survives_cancel_and_preference_edits(self):
        from playwright.sync_api import expect

        for theme in ('forest', 'custom', 'christmas'):
            with self.subTest(theme=theme):
                page = self.admin_profile_page(theme=theme, dark=True)
                if theme == 'christmas':
                    page.add_script_tag(path=settings.BASE_DIR / 'static' / 'js' / 'christmas-theme.js')
                form = page.locator('#profile-theme-form')
                selected = form.locator('input[name="banner_gradient"]:checked')
                expected = 1 if theme == 'christmas' else 0
                expect(selected).to_have_count(expected)
                form.get_by_role('radio', name='Blue').check()
                form.get_by_role('button', name='Cancel preview').click()
                expect(page.locator('body')).to_have_attribute('data-account-theme', theme)
                expect(selected).to_have_count(expected)
                if theme == 'custom':
                    form.locator('#custom-hex-primary').fill('#123456')
                if theme == 'christmas':
                    form.locator('#christmas-effects-toggle').click()
                if theme != 'forest':
                    expect(form.get_by_role('button', name='Apply Theme')).to_be_enabled()
                self.assertEqual(form.evaluate("el => new FormData(el).getAll('banner_gradient')"), [theme])

    def test_profile_sections_fit_phone_and_expose_active_button(self):
        from playwright.sync_api import expect

        page = self.admin_profile_page()
        tabs = page.locator('.profile-tabs button')
        for button in tabs.all():
            button.press('Enter')
            expect(button).to_have_attribute('aria-pressed', 'true')
            expect(page.locator('.profile-tabs [aria-pressed="true"]')).to_have_count(1)
            panel = page.locator('#' + button.get_attribute('aria-controls'))
            expect(panel).to_be_visible()
            self.assertTrue(panel.evaluate('el => el.scrollWidth <= el.clientWidth'))
        self.assertEqual(tabs.nth(0).bounding_box()['x'], tabs.nth(2).bounding_box()['x'])
        self.assertGreater(tabs.nth(2).bounding_box()['y'], tabs.nth(0).bounding_box()['y'])

    def test_admin_recovery_keeps_warnings_visible_and_secondary_actions_collapsed(self):
        from playwright.sync_api import expect

        page = self.admin_profile_page(dark=True)
        recovery = page.locator('#profile-panel-backup')
        expect(recovery.locator('summary').filter(has_text='Keep an off-host copy')).to_be_visible()
        expect(recovery.locator('#backup_file')).to_be_hidden()
        expect(recovery.locator('#deleted-search')).to_be_hidden()
        for label in ('Backup history', 'Deleted requests', 'Recovery activity'):
            expect(recovery.locator('summary').get_by_text(label, exact=True)).to_be_visible()
        preview = recovery.locator('summary').filter(has_text='Restore preview')
        preview.focus()
        page.keyboard.press('Enter')
        expect(recovery.locator('#backup_file')).to_be_visible()
        self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))

        page.get_by_role('button', name='Personal Info').click()
        page.evaluate('location.hash = "#backup"')
        expect(recovery).to_be_visible()

    def test_admin_create_backup_dialog_restores_keyboard_focus(self) -> None:
        """Return focus to the backup trigger after closing the keyboard-operated dialog."""
        from playwright.sync_api import expect

        page = self.admin_profile_page()
        opener = page.get_by_role('button', name=re.compile('^create backup$', re.IGNORECASE))
        opener.press('Enter')
        dialog = page.get_by_role('dialog', name='Create backup')
        note = dialog.get_by_role('textbox', name=re.compile('note', re.IGNORECASE))
        expect(dialog).to_be_visible()
        expect(note).to_be_focused()
        note.fill('Before import')
        self.assertEqual(dialog.locator('form').get_attribute('method'), 'post')
        page.keyboard.press('Escape')
        expect(dialog).to_be_hidden()
        expect(opener).to_be_focused()

    def test_admin_can_open_backup_form_without_native_dialog(self):
        from playwright.sync_api import expect

        page = self.admin_profile_page(native_dialog=False)
        recovery = page.locator('#profile-panel-backup')
        note = recovery.locator('#backup-reason')
        expect(note).to_be_hidden()
        recovery.locator('summary').filter(has_text='Create backup').click()
        expect(note).to_be_visible()
        expect(recovery.get_by_role('button', name='Create backup')).to_be_visible()

    def test_admin_sqr_badge_tracks_saved_visibility_and_failed_save(self):
        from playwright.sync_api import expect

        page = self.admin_profile_page()
        page.evaluate('''() => {
            window.fetch = () => new Promise(resolve => {
                window.finishSave = (payload, status) => resolve(new Response(JSON.stringify(payload), {status}));
            });
        }''')
        root = page.locator('#sqr-classic-setting')
        switch = root.get_by_role('switch', name='Show SQR Tracker (Classic)')
        visible = root.get_by_text('Visible', exact=True)
        hidden = root.get_by_text('Hidden', exact=True)
        expect(visible).to_be_visible()
        switch.click()
        expect(switch).to_be_disabled()
        expect(visible).to_be_visible()
        page.evaluate('finishSave({ok: true, show_classic_sqr_tracker: false}, 200)')
        expect(hidden).to_be_visible()
        expect(switch).not_to_be_checked()

        switch.click()
        page.evaluate('finishSave({ok: false}, 500)')
        expect(switch).to_be_enabled()
        expect(switch).not_to_be_checked()
        expect(hidden).to_be_visible()
        expect(root.get_by_role('status')).to_contain_text('Try again', ignore_case=True)

    def test_monitoring_renders_metrics_and_stops_when_session_ends(self) -> None:
        """Render monitoring data and stop refreshing it once authentication expires."""
        from datetime import datetime, timedelta

        current = datetime.now(UTC).replace(microsecond=0)
        older = (current - timedelta(minutes=2)).isoformat()
        latest = (current - timedelta(minutes=1)).isoformat()
        tick = current.isoformat()
        fixture = {**self.context(), 'active_tab': 'monitoring', 'total_users': 5, 'total_accounts': 3}
        page = self.page(width=375, template='hub/management.html', dark=True, fixture=fixture)
        page.evaluate('''({live, platform}) => {
            let fetchCount = {live: 0, platform: 0};
            window.monitoringTest = {fetchCount, live, platform, deny: false};
            window.fetch = async url => {
                const name = url.endsWith('/live/') ? 'live' : 'platform';
                fetchCount[name] += 1;
                const test = window.monitoringTest;
                return {status: test.deny ? 401 : 200, ok: !test.deny, json: async () => test[name]};
            };
        }''', {
            'live': {
                'app': {'worker': 'fixture', 'sampled_at': tick, 'p95_ms': 35, 'average_ms': 17, 'requests': 56, 'errors': 0},
                'database': {'status': 'reachable', 'sampled_at': tick, 'latency_ms': 3, 'size_bytes': 1024,
                             'connections': 3, 'transactions': 90, 'lock_waits': 0, 'cache_hit_percent': 96},
            },
            'platform': {
                'postgres': {'status': 'partial', 'metrics': {
                    'cpu_percent': {'value': 0, 'sampled_at': older, 'history': [[older, 0]], 'status': 'current'},
                    'storage_used': {'value': 1073741824, 'sampled_at': older, 'status': 'current'},
                    'storage_free': {'value': 0, 'sampled_at': latest, 'status': 'current'},
                    'storage_percent': {'value': 100, 'sampled_at': latest, 'status': 'current'},
                    'memory_percent': {'value': 41, 'sampled_at': older, 'status': 'current'},
                }},
                'web_app': {'status': 'unconfigured', 'metrics': {}},
            },
        })
        script = settings.BASE_DIR / 'static' / 'hub' / 'monitoring.js'
        page.on('pageerror', lambda error: errors.append(str(error)))
        errors = []
        page.add_script_tag(content=script.read_text(encoding='utf-8'))
        self.assertEqual(page.locator('[data-mon="app-p95"]').text_content(), '35 ms')
        self.assertEqual(page.locator('[data-mon="cpu_percent"]').text_content(), '0%')
        app_service = page.get_by_role('region', name='App Service', exact=True)
        server = page.get_by_role('region', name='PostgreSQL Flexible Server')
        storage = page.get_by_role('article', name='Database server storage')
        self.assertEqual(app_service.locator('[data-mon="site-status"]').text_content(), 'Not configured')
        self.assertTrue(app_service.get_by_text('AZURE_MONITOR_WEB_APP_RESOURCE_ID', exact=True).is_visible())
        self.assertFalse(app_service.get_by_text('Memory working set').is_visible())
        self.assertTrue(server.get_by_text('41%', exact=True).is_visible())
        self.assertTrue(storage.get_by_text('1 GiB', exact=True).is_visible())
        self.assertTrue(storage.get_by_text('0 B', exact=True).is_visible())
        self.assertTrue(storage.get_by_text('100%', exact=True).is_visible())
        self.assertIn('logical database size', storage.inner_text().lower())
        self.assertTrue(storage.get_by_text('1 KiB', exact=True).is_visible())
        self.assertNotEqual(storage.locator('[data-mon="storage_used-sample"]').text_content(),
                            storage.locator('[data-mon="storage_free-sample"]').text_content())
        self.assertEqual(storage.get_by_role('meter').get_attribute('value'), '100')
        page.get_by_role('link', name='Connection setup').click()
        self.assertTrue(page.get_by_text('az login', exact=True).is_visible())
        self.assertTrue(page.get_by_text('System assigned', exact=True).is_visible())
        summary = page.get_by_text('View utilization readings')
        summary.focus()
        page.keyboard.press('Enter')
        self.assertIn('0%', page.get_by_role('table', name='Database utilization samples in percent').inner_text())
        self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), 375)
        page.get_by_role('button', name='Pause updates').click()
        page.evaluate('''() => {
            window.monitoringTest.live.database.status = 'unreachable';
            window.monitoringTest.live.database.latency_ms = null;
        }''')
        page.get_by_role('button', name='Refresh now').click()
        self.assertEqual(page.locator('[data-mon="poll-status"]').text_content(), 'Updates paused')
        self.assertEqual(page.locator('[data-mon="db-status"]').text_content(), 'Unreachable')
        self.assertEqual(page.locator('[data-mon="db-latency"]').text_content(), '—')
        page.evaluate('window.monitoringTest.deny = true')
        page.get_by_role('button', name='Resume updates').click()
        self.assertTrue(page.get_by_role('button', name='Refresh now').is_disabled())
        self.assertEqual(page.locator('[data-mon="poll-status"]').text_content(), 'Session ended or access changed')
        self.assertNotIn('35 ms', page.locator('#monitoring-pane').inner_text())
        self.assertEqual(errors, [])

    def test_monitoring_keeps_sample_times_and_values_during_refresh_failures(self):
        fixture = {**self.context(), 'active_tab': 'monitoring', 'total_users': 5, 'total_accounts': 3}
        page = self.page(template='hub/management.html', fixture=fixture)
        page.evaluate('''() => {
            const sampled_at = new Date().toISOString();
            window.monitorTest = {liveAvailable: false, platformStatus: 'partial'};
            window.fetch = async url => {
                if (url.endsWith('/live/')) {
                    if (!window.monitorTest.liveAvailable) return {status: 503, ok: false};
                    return {status: 200, ok: true, json: async () => ({
                        app: {worker: 'fixture', sampled_at, requests: 100, p95_ms: 10000,
                              p95_is_lower_bound: true, average_ms: 10250, errors: 0},
                        database: {status: 'reachable', sampled_at, latency_ms: 3},
                    })};
                }
                const status = window.monitorTest.platformStatus;
                const metrics = status === 'partial' ? {
                    cpu_percent: {value: 0, status: 'current', sampled_at, history: [[sampled_at, 0]]},
                    storage_used: {value: 536870912, status: 'current', sampled_at},
                } : {};
                return {status: 200, ok: true, json: async () => ({
                    postgres: {status, metrics},
                    web_app: {status: 'partial', metrics: {Requests: {value: 29, status: 'current', sampled_at}}},
                })};
            };
        }''')
        page.add_script_tag(content=(settings.BASE_DIR / 'static' / 'hub' / 'monitoring.js').read_text(encoding='utf-8'))
        app_sample = page.locator('[data-mon="app-sample"]')
        db_sample = page.locator('[data-mon="db-sample"]')
        self.assertEqual(app_sample.text_content(), 'No sample yet')
        self.assertEqual(db_sample.text_content(), 'No sample yet')
        page.get_by_role('button', name='Pause updates').click()
        refresh = page.get_by_role('button', name='Refresh now')
        page.evaluate('window.monitorTest.liveAvailable = true')
        refresh.click()
        last_app_time = app_sample.text_content().removeprefix('Sampled ')
        last_db_time = db_sample.text_content().removeprefix('Reachable · checked ')
        self.assertRegex(last_app_time, r'\d+:\d+')
        self.assertRegex(last_db_time, r'\d+:\d+')
        self.assertRegex(page.locator('[data-mon="app-p95"]').text_content(), r'^>10[,. ]?000 ms$')
        page.get_by_text('View latency readings').click()
        self.assertIn('>', page.get_by_role('table', name='Worker latency samples in milliseconds').inner_text())
        page.evaluate('''() => {
            window.monitorTest.liveAvailable = false;
            window.monitorTest.platformStatus = 'unavailable';
        }''')
        refresh.click()
        self.assertEqual(app_sample.text_content(), 'Last sampled ' + last_app_time)
        self.assertEqual(db_sample.text_content(), 'Last checked ' + last_db_time)
        cpu = page.locator('[data-mon="cpu_percent"]')
        self.assertEqual(cpu.text_content(), '0%')
        self.assertTrue(page.locator('[data-mon="cpu_percent-sample"]').text_content().startswith('Delayed '))
        storage = page.get_by_role('article', name='Database server storage')
        self.assertTrue(storage.get_by_text('512 MiB', exact=True).is_visible())
        self.assertFalse(storage.get_by_role('meter').is_visible())
        self.assertIn('No samples', storage.locator('[data-mon="storage_free-sample"]').text_content())
        server = page.get_by_role('region', name='PostgreSQL Flexible Server')
        app_service = page.get_by_role('region', name='App Service', exact=True)
        for status, guidance in (
            ('access_denied', 'Monitoring Reader'),
            ('credential_unavailable', 'az login'),
            ('unconfigured', 'AZURE_MONITOR_POSTGRES_RESOURCE_ID'),
        ):
            with self.subTest(status=status):
                page.evaluate("window.monitorTest.platformStatus = 'partial'")
                refresh.click()
                self.assertEqual(cpu.text_content(), '0%')
                page.evaluate('status => { window.monitorTest.platformStatus = status; }', status)
                refresh.click()
                self.assertEqual(cpu.text_content(), '—')
                self.assertFalse(storage.get_by_text('512 MiB', exact=True).is_visible())
                self.assertTrue(server.get_by_text(guidance, exact=False).is_visible())
                self.assertFalse(server.get_by_text('Backup storage used').is_visible())
                self.assertTrue(app_service.get_by_text('29', exact=True).is_visible())
        page.evaluate("window.monitorTest.platformStatus = 'partial'")
        refresh.click()
        self.assertEqual(cpu.text_content(), '0%')
        page.evaluate('''() => {
            window.monitorTest.platformStatus = 'unavailable';
            const future = Date.now() + 16 * 60 * 1000;
            Date.now = () => future;
        }''')
        refresh.click()
        self.assertEqual(page.locator('[data-mon="cpu_percent"]').text_content(), '—')

    def test_fixture_retains_only_opted_in_chart_data(self):
        fixture = (
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<main class="container"><p>Before &amp; after</p>'
            "<SCRIPT TYPE='application/json' id='chart-data'>{\"label\": \"example\"}</SCRIPT >"
            '<script type="text/plain">Test notes</script><p>Still present</p></main>'
        )
        for keep_data in (False, True):
            with self.subTest(keep_data=keep_data):
                with patch('hub.test_mobile_ui.render_to_string', return_value=fixture):
                    page = self.page(template='hub/dashboard.html', scripts=() if keep_data else None)
                self.assertEqual(page.locator('script').count(), int(keep_data))
                if keep_data:
                    self.assertEqual(page.locator('#chart-data').text_content(), '{"label": "example"}')
                self.assertEqual(page.locator('main p').all_text_contents(), ['Before & after', 'Still present'])

    def report_fixture(self):
        return {
            **self.context(), 'report_view': 'operational', 'request_trend_has_data': True, 'engineer_stats': [{'name': 'North Operations'}],
            'request_trend_chart': {'labels': ['<North>', 'July', 'August'], 'created': [0, None, 4], 'completed': [0, 1, 3]},
            'engineer_chart': {'labels': ['North Operations and Shared Infrastructure', 'Others'],
                               'completed': [8, 0], 'ongoing': [2, 2], 'totals': [10, 2]},
            'engineer_chart_full': {
                'labels': ['North Operations and Shared Infrastructure', *[f'Engineer {n}' for n in range(2, 13)]],
                'completed': [8, *[0] * 11], 'ongoing': [2, *[1] * 11], 'totals': [10, *[1] * 11],
            },
        }

    def activity_report_fixture(self):
        log = SimpleNamespace(
            pk=1, request_date=date(2026, 8, 15), engineer=self.context()['user'],
            account=SimpleNamespace(name='North Operations and Shared Infrastructure'),
            actual_hours=Decimal('2.50'), details='Quarterly readiness review', is_billable=True,
            get_activity_type_display=lambda: 'Support', get_location_display=lambda: 'Office',
        )
        return {
            **self.context(), 'report_view': 'activity', 'activity_logs': [log],
            'activity_logs_page_obj': Paginator([log], 50).page(1),
            'activity_totals': {'entries': 1, 'total_hours': Decimal('2.50')},
            'period_label': 'August 2026', 'activity_month_filter_label': 'August 2026',
        }

    def test_report_filter_and_actions_reflow_at_phone_width(self):
        fixture = {**self.report_fixture(), 'period_label': 'August 2026 to September 2026'}
        page = self.page(320, template='hub/report.html', fixture=fixture)
        page.add_style_tag(content='html { font-size: 20px !important; }')
        summary = page.locator('summary').filter(has_text='Filters')
        self.assertTrue(summary.get_by_text('Created: August 2026 to September 2026').is_visible())
        self.assertFalse(page.get_by_label('Start month').is_visible())
        summary.focus()
        page.keyboard.press('Enter')
        for control in (page.get_by_label('Start month'), page.get_by_label('End month'),
                        page.get_by_role('link', name='Export CSV')):
            self.assertTrue(control.is_visible())
            self.assertLessEqual(control.bounding_box()['x'] + control.bounding_box()['width'], 320)
        self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))

    def test_operational_chart_and_attention_reflow_without_dropping_requests(self):
        fixture = {**self.report_fixture(), 'attention_requests': [{
            'reference': 'REQ-01000', 'account': 'North Operations', 'engineer': 'Report Engineer',
            'priority': 'Medium', 'due_date': date(2026, 8, 15), 'is_overdue': True, 'days': 3,
            'url': '/requests/1000/',
        }]}
        for width in (390, 1280):
            with self.subTest(width=width):
                page = self.page(width, template='hub/report.html', fixture=fixture)
                trend = page.get_by_role('heading', name='Requests Created vs Completed').bounding_box()
                panel = page.get_by_role('heading', name='Needs Attention').bounding_box()
                if width == 390:
                    self.assertLess(trend['y'], panel['y'])
                    self.assertTrue(page.get_by_text('Monthly intake against closures', exact=True).is_visible())
                else:
                    self.assertLess(trend['x'], panel['x'])
                    self.assertAlmostEqual(trend['y'], panel['y'], delta=3)
                self.assertEqual(page.get_by_role('link', name='REQ-01000').get_attribute('href'), '/requests/1000/')
                self.assertTrue(page.get_by_text('3 days overdue').is_visible())

    def test_reports_kpis_are_equal_and_use_ppt_summary_scale(self):
        ppt = self.page(1440, template='hub/sqr.html', fixture={**self.context(), 'is_pm': True})
        ppt.locator('#sqr-performance-dashboard, #sqr-pm-content').evaluate_all(
            'elements => elements.forEach(el => el.hidden = false)')
        style = '''el => {
            const tile = getComputedStyle(el);
            const value = getComputedStyle(el.children[1]);
            return [tile.paddingTop, tile.borderTopWidth, tile.rowGap, value.fontSize];
        }'''
        reference = ppt.locator('.sqr-pm-summary').first.evaluate(style)
        for fixture in (self.report_fixture(), self.activity_report_fixture()):
            with self.subTest(view=fixture['report_view']):
                page = self.page(1440, template='hub/report.html', fixture=fixture)
                tiles = page.locator('.rpt2-kpi')
                self.assertEqual(tiles.count(), 4)
                self.assertEqual(page.locator('.rpt-strip dt').count(), 3)
                self.assertEqual(tiles.first.evaluate(style), reference)
                for width in (1440, 320):
                    page.set_viewport_size({'width': width, 'height': 900})
                    if width == 320:
                        page.add_style_tag(content='html { font-size: 20px !important; }')
                    boxes = tiles.evaluate_all('els => els.map(el => [el.offsetWidth, el.offsetHeight])')
                    self.assertLessEqual(max(w for w, _ in boxes) - min(w for w, _ in boxes), 1)
                    self.assertEqual(len({h for _, h in boxes}), 1)
                    self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))

    def ppt_tracker_page(self, width):
        page = self.page(width, template='hub/sqr.html', dark=True,
                         fixture={**self.context(), 'is_pm': True},
                         scripts=self.chart_scripts('smooth-scroll.js', chart=False))
        page.evaluate('''() => {
            document.querySelector('#sqr-performance-dashboard').hidden = false;
            document.querySelector('#sqr-pm-content').hidden = false;
            for (const body of document.querySelectorAll('#sqr-pm-status-rows, #sqr-pm-indicator-rows')) {
                const columns = body.parentElement.tHead.rows[0].cells.length;
                for (let i = 0; i < 24; i++) {
                    const row = body.insertRow();
                    for (let j = 0; j < columns; j++) {
                        row.insertCell().textContent = j === 1 ? `Synthetic project ${i + 1}` : 'Ongoing';
                    }
                }
            }
        }''')
        return page

    def test_ppt_vertical_wheel_scrolls_the_page_over_tracker_rows(self):
        for width in (1420, 390):
            for name in ('Project status tracker', 'Project performance tracker'):
                with self.subTest(width=width, table=name):
                    page = self.ppt_tracker_page(width)
                    table = page.get_by_role('region', name=name, exact=True)
                    table.evaluate('el => el.scrollIntoView({block: "start", behavior: "instant"})')
                    box = table.bounding_box()
                    page.mouse.move(box['x'] + 80, box['y'] + 220)
                    start = page.evaluate('scrollY')
                    page.mouse.wheel(0, 160)
                    page.wait_for_function('start => scrollY > start', arg=start, timeout=1500)
                    page.mouse.wheel(0, -160)
                    page.wait_for_function('start => scrollY <= start', arg=start, timeout=1500)
                    self.assertEqual(table.evaluate('el => el.scrollTop'), 0)
                    if width == 390:
                        table.focus()
                        page.keyboard.press('ArrowRight')
                        table.wait_for(state='visible')
                        page.wait_for_function('el => el.scrollLeft > 0', arg=table.element_handle())
                        self.assertEqual(page.evaluate('scrollX'), 0)

    def report_chart_grid_fixture(self):
        fixture = self.report_fixture()
        fixture.update(engagement_chart_has_data=True, engagement_chart={
            'labels': ['Support'], 'completed': [7], 'ongoing': [2],
        })
        fixture['engineer_chart'] = {
            'labels': [f'Engineer {n}' for n in range(1, 11)] + ['Others'],
            'completed': [2] * 11, 'ongoing': [1] * 11,
        }
        return fixture

    def test_report_breakdown_cards_match_with_short_long_and_empty_charts(self):
        scripts = self.chart_scripts('chart-values.js', 'chart-theme.js', 'report-charts.js')
        activity = self.activity_report_fixture()
        activity.update(activity_billable_chart={'labels': ['Billable', 'Not Billable'], 'totals': [2.5, 0]},
                        activity_location_chart={'labels': ['Office', 'Remote'], 'totals': [2, .5]})
        for fixture in (self.report_chart_grid_fixture(), activity):
            with self.subTest(view=fixture['report_view']):
                page = self.page(1280, template='hub/report.html', fixture=fixture, scripts=scripts)
                cards = page.locator('.rpt-chart-grid article')
                boxes = cards.evaluate_all('els => els.map(el => [el.offsetWidth, el.offsetHeight])')
                self.assertEqual(len({h for _, h in boxes}), 1, boxes)
                self.assertLessEqual(max(w for w, _ in boxes) - min(w for w, _ in boxes), 1)
                page.set_viewport_size({'width': 390, 'height': 844})
                self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))

    def test_reports_show_five_ranked_bars_and_load_the_full_chart(self):
        fixture = self.report_fixture()
        fixture.update(
            product_chart_has_data=True,
            product_chart={'labels': list('ABCDEFG'), 'completed': [1, 5, 7, 3, 2, 6, 4], 'ongoing': [0] * 7},
            product_stats=[{'name': name, 'completed': n, 'total': n, 'ongoing': 0}
                           for name, n in zip('CFBGDEA', range(7, 0, -1))],
            engagement_chart_has_data=True,
            engagement_chart={'labels': list('VWXYZ'), 'completed': [1, 2, 3, 4, 5], 'ongoing': [0] * 5},
        )
        page = self.page(390, template='hub/report.html', fixture=fixture,
                         scripts=self.chart_scripts('report-details.js', 'chart-values.js', 'chart-theme.js', 'report-charts.js'))
        card = page.locator('article').filter(has=page.locator('#productChart'))
        card.get_by_role('button', name='Table', exact=True).click()
        self.assertEqual(card.get_by_role('rowheader').all_inner_texts(), list('CFBGD'))
        card.get_by_role('button', name='Load more').click()
        self.assertEqual(page.get_by_role('dialog').get_by_role('rowheader').all_inner_texts(), list('CFBGDEA'))
        page.keyboard.press('Escape')
        card.get_by_role('button', name='Bars', exact=True).click()
        self.assertGreater(card.locator('canvas').evaluate('el => Chart.getChart(el).width'), 0)
        chart_labels = "id => Chart.getChart(id).data.labels"
        self.assertEqual(page.evaluate(chart_labels, 'productChart'), list('CFBGD'))
        self.assertEqual(page.evaluate(chart_labels, 'engineerChart'), fixture['engineer_chart_full']['labels'][:5])
        self.assertEqual(page.evaluate(chart_labels, 'engagementChart'), list('ZYXWV'))
        self.assertFalse(page.locator('article').filter(has=page.locator('#engagementChart'))
                         .get_by_role('button', name='Load more').count())
        self.assertTrue(card.locator('canvas').evaluate('el => el.offsetHeight <= el.parentElement.parentElement.clientHeight'))
        sizes = 'els => els.map(el => el.offsetHeight)'
        cards = page.locator('.rpt-chart-grid article')
        before = cards.evaluate_all(sizes)
        button = card.get_by_role('button', name='Load more', exact=True)
        button.focus()
        page.keyboard.press('Enter')
        modal = page.get_by_role('dialog', name='Requests by Product Category')
        self.assertTrue(modal.is_visible())
        self.assertEqual(page.evaluate(chart_labels, 'rptModalCanvas'), list('CFBGDEA'))
        self.assertTrue(modal.get_by_role('button', name='Download expanded chart as PNG').is_enabled())
        self.assertEqual(cards.evaluate_all(sizes), before)
        page.keyboard.press('Escape')
        self.assertTrue(button.evaluate('el => el === document.activeElement'))
        card.locator('summary').click()
        self.assertEqual(card.locator('.rpt-bars tbody th').all_inner_texts(), list('CFBGD'))

    def test_five_wrapped_ranking_labels_fit_the_phone_preview(self):
        fixture = self.report_chart_grid_fixture()
        fixture.update(product_chart_has_data=True, product_chart={
            'labels': [f'Network Infrastructure Division {n}' for n in range(7)],
            'completed': list(range(7)), 'ongoing': [0] * 7,
        })
        page = self.page(320, template='hub/report.html', fixture=fixture,
                         scripts=self.chart_scripts('chart-values.js', 'chart-theme.js', 'report-charts.js'))
        for large in (False, True):
            with self.subTest(large=large):
                page.evaluate('''large => {
                    document.body.classList.toggle('pref-large-text', large);
                    window.dispatchEvent(new Event('requesthub:theme-changed'));
                }''', large)
                page.wait_for_function('''() => {
                    const chart = Chart.getChart('productChart');
                    return chart.height === chart.canvas.parentElement.clientHeight;
                }''')
                data = page.evaluate('''() => {
                    const axis = Chart.getChart('productChart').scales.y;
                    return [axis.ticks.length, axis.getPixelForTick(1) - axis.getPixelForTick(0),
                            Math.max(...axis.getLabelItems().map(({label, font}) => label.length * font.lineHeight))];
                }''')
                self.assertEqual(data[0], 5)
                self.assertGreaterEqual(data[1], data[2], data)
                self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))

    def test_report_table_details_keep_cards_equal_and_restore_focus(self):
        fixture = self.activity_report_fixture()
        record = {'name': 'North Ops', 'label': 'Support', 'entries': 1,
                  'total_hours': 2.5, 'billable_hours': 2.5, 'non_billable_hours': 0}
        names = [f'Engineer {n}' for n in range(1, 8)]
        fixture.update(activity_engineer_table=[{**record, 'name': name} for name in names],
                       activity_engineer_chart={'labels': names, 'billable': [2.5] * 7, 'non_billable': [0] * 7})
        page = self.page(320, template='hub/report.html', fixture=fixture,
                         scripts=self.chart_scripts('report-details.js', chart=False))
        page.add_style_tag(content='html { font-size: 20px !important; }')
        table = page.get_by_role('region', name='Engineer Hour Breakdown', exact=True)
        toggle = page.get_by_role('button', name='Table', exact=True)
        self.assertFalse(table.is_visible())
        toggle.press('Enter')
        self.assertEqual(toggle.get_attribute('aria-pressed'), 'true')
        self.assertFalse(page.locator('#activityEngineerChart').is_visible())
        self.assertEqual(table.get_by_role('rowheader', name='Engineer 5', exact=True).count(), 1)
        self.assertEqual(table.get_by_role('row').count(), 6)
        self.assertEqual(page.get_by_role('button', name='Load more', exact=True).count(), 1)
        cards = page.locator('.rpt-chart-grid article')
        sizes = 'els => els.map(el => el.offsetHeight)'
        before = cards.evaluate_all(sizes)
        self.assertEqual(len(set(before)), 1)
        button = page.get_by_role('button', name='Load more', exact=True)
        button.focus()
        page.keyboard.press('Enter')
        modal = page.get_by_role('dialog', name='Engineer Hour Breakdown')
        self.assertEqual(modal.get_by_role('row').count(), 8)
        self.assertTrue(modal.evaluate('el => el.getBoundingClientRect().right <= innerWidth'))
        self.assertEqual(cards.evaluate_all(sizes), before)
        page.keyboard.press('Escape')
        self.assertTrue(button.evaluate('el => el === document.activeElement'))
        self.assertEqual(table.get_by_role('row').count(), 6)
        page.get_by_role('button', name='Bars', exact=True).click()
        self.assertFalse(table.is_visible())
        self.assertFalse(button.is_visible())
        self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))

        without_script = self.page(320, template='hub/report.html', fixture=fixture)
        table = without_script.get_by_role('region', name='Engineer Hour Breakdown', exact=True)
        self.assertEqual(table.get_by_role('row').count(), 8)
        self.assertEqual(without_script.get_by_role('button', name='Load more').count(), 0)

    def test_report_attention_load_more_keeps_links_in_priority_order(self):
        fixture = self.report_fixture()
        fixture['attention_requests'] = [
            {'reference': f'REQ-{n:05}', 'account': 'North Ops', 'engineer': 'Report Engineer',
             'priority': 'High', 'due_date': date(2026, 8, 15), 'is_overdue': True, 'days': 3,
             'url': f'/requests/{n}/'} for n in range(1, 8)
        ]
        page = self.page(1280, template='hub/report.html', fixture=fixture,
                         scripts=self.chart_scripts('report-details.js', chart=False))
        card = page.get_by_role('article', name='Needs Attention')
        self.assertEqual(card.get_by_role('link').all_inner_texts(), [f'REQ-{n:05}' for n in range(1, 6)])
        card.get_by_role('button', name='Load more').click()
        dialog = page.get_by_role('dialog', name='Needs Attention')
        self.assertEqual(dialog.get_by_role('link').all_inner_texts(), [f'REQ-{n:05}' for n in range(1, 8)])
        self.assertEqual(dialog.get_by_role('link', name='REQ-00007').get_attribute('href'), '/requests/7/')

    def test_reports_page_wheel_is_native_outside_charts(self):
        page = self.page(390, template='hub/report.html', fixture=self.report_fixture(),
                         scripts=self.chart_scripts('smooth-scroll.js', chart=False))
        target = page.get_by_role('heading', name='Delivery overview')
        wheel_kept_native = target.evaluate('''el => el.dispatchEvent(new WheelEvent('wheel', {
            deltaY: 140, bubbles: true, cancelable: true,
        }))''')
        self.assertTrue(wheel_kept_native, 'Reports must not cancel the browser’s page wheel scrolling')
        target.hover()
        start = page.evaluate('scrollY')
        page.mouse.wheel(0, 140)
        page.wait_for_function('start => scrollY > start', arg=start)
        self.assertEqual(page.evaluate('scrollX'), 0)

    def test_activity_table_scrolls_to_edit_actions_at_phone_width(self):
        page = self.page(320, template='hub/report.html', fixture=self.activity_report_fixture())
        page.add_style_tag(content='html { font-size: 20px !important; }')
        table = page.get_by_role('region', name='Recent Engineer Activity', exact=True).filter(has=page.get_by_role('table'))
        self.assertTrue(table.evaluate('el => el.tabIndex === 0 && el.scrollWidth > el.clientWidth'))
        self.assertEqual(table.get_by_role('columnheader').all_text_contents(),
                         ['#', 'Date', 'Engineer', 'Account', 'Activity', 'Hrs', 'Location', 'Billable', 'Actions'])
        table.focus()
        page.keyboard.press('ArrowRight')
        page.wait_for_function('document.activeElement.scrollLeft > 0')
        self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth && scrollX === 0'))
        page.keyboard.press('Tab')
        edit = table.get_by_role('link', name='Edit entry 1 for mobile-fixture')
        self.assertTrue(edit.evaluate('el => el === document.activeElement'))
        self.assertIn('edit_activity=1', edit.get_attribute('href'))

    def chart_scripts(self, *names, chart=True):
        scripts = [Path(os.environ['MOBILE_CHART_JS'])] if chart else []
        if chart:
            self.assertTrue(scripts[0].is_file(), 'MOBILE_CHART_JS must point to local Chart.js 4.4.0')
        return scripts + [settings.BASE_DIR / 'static' / 'js' / name for name in names]

    def test_reports_chart_values_survive_unavailable_renderer(self):
        page = self.page(320, template='hub/report.html', fixture=self.report_fixture(), scripts=self.chart_scripts(
            'chart-theme.js', 'chart-values.js', 'report-charts.js', chart=False))
        card = page.locator('article').filter(has=page.locator('#requestTrendChart'))
        card.locator('summary').focus()
        page.keyboard.press('Enter')
        self.assertEqual(card.locator('tbody tr').all_inner_texts(), ['<North>\t0\t0', 'July\t—\t1', 'August\t4\t3'])
        self.assertTrue(card.get_by_text('Chart unavailable. Exact values are available below.').is_visible())
        ranking = page.locator('article').filter(has=page.locator('#engineerChart'))
        ranking.get_by_role('button', name='Load more', exact=True).click()
        dialog = page.get_by_role('dialog', name='Requests by Engineer')
        self.assertFalse(dialog.get_by_role('button', name='Download expanded chart as PNG').is_enabled())
        dialog.locator('summary').click()
        self.assertEqual(dialog.locator('tbody th').all_inner_texts(), self.report_fixture()['engineer_chart_full']['labels'])

    def test_reports_rankings_and_expanded_chart_share_values_after_theme_change(self):
        page = self.page(390, template='hub/report.html', fixture=self.report_fixture(), scripts=self.chart_scripts(
            'chart-theme.js', 'chart-values.js', 'report-charts.js'))
        card = page.locator('article').filter(has=page.locator('#engineerChart'))
        button = card.get_by_role('button', name='Load more', exact=True)
        button.click()
        page.wait_for_function("Chart.getChart('rptModalCanvas')")
        self.assertEqual(page.evaluate("Chart.getChart('engineerChart').options.indexAxis"), 'y')
        page.locator('#rptChartModal summary').click()
        self.assertEqual(page.locator('#rptChartModal tbody tr').count(), 12)
        self.assertEqual(page.locator('#rptChartModal tbody th').first.inner_text(), 'North Operations and Shared Infrastructure')
        page.evaluate("""() => {
            window.expandedChart = Chart.getChart('rptModalCanvas');
            document.body.classList.add('dark-mode');
            window.dispatchEvent(new Event('requesthub:theme-changed'));
        }""")
        self.assertTrue(page.evaluate("window.expandedChart === Chart.getChart('rptModalCanvas')"))
        self.assertTrue(page.locator('#rptChartModal details').evaluate('el => el.open'))
        self.assertTrue(page.evaluate("""() => {
            const c = Chart.getChart('rptModalCanvas');
            return c.ctx.getImageData(0, 0, 1, 1).data[3] === 255;
        }"""))
        with page.expect_download() as png:
            page.locator('#rptChartModalPng').click()
        self.assertEqual(png.value.path().read_bytes()[:8], b'\x89PNG\r\n\x1a\n')
        page.keyboard.press('Escape')
        self.assertTrue(button.evaluate('el => el === document.activeElement'))

    def test_expanded_chart_controls_fit_phone_and_leave_tab_order_on_close(self):
        page = self.page(320, template='hub/report.html', fixture=self.report_fixture(), scripts=self.chart_scripts(
            'chart-values.js', 'chart-theme.js', 'report-charts.js'))
        card = page.locator('article').filter(has=page.locator('#engineerChart'))
        card.get_by_role('button', name='Load more', exact=True).click()
        inner = page.locator('#rptChartModal .rpt-chart-modal__inner')
        self.assertTrue(inner.evaluate('el => el.scrollWidth <= el.clientWidth'))
        page.keyboard.press('Escape')
        self.assertTrue(page.locator('#rptChartModal').evaluate('el => { el.querySelector("button").focus(); return !el.contains(document.activeElement); }'))

    def test_png_draws_series_key_and_narrow_axis_distinguishes_years(self):
        fixture = self.report_fixture()
        fixture['request_trend_chart']['labels'] = ['Jan 2025', 'Jul 2025', 'Jan 2026']
        page = self.page(375, template='hub/report.html', fixture=fixture, scripts=self.chart_scripts(
            'chart-values.js', 'chart-theme.js', 'report-charts.js'))
        page.get_by_role('button', name='Expand Requests Created vs Completed chart').click()
        page.evaluate('''() => {
            const ctx = Chart.getChart('rptModalCanvas').ctx;
            const draw = ctx.fillText.bind(ctx);
            window.pngText = [];
            ctx.fillText = (...args) => { window.pngText.push(args[0]); draw(...args); };
        }''')
        with page.expect_download():
            page.locator('#rptChartModalPng').click()
        self.assertEqual(page.evaluate("window.pngText.includes('Created') && window.pngText.includes('Completed')"), True)
        ticks = page.evaluate("Chart.getChart('rptModalCanvas').scales.x.ticks.map(t => t.label)")
        self.assertNotIn('Jan', ticks)

    def test_chart_initialization_without_context_keeps_exact_values(self):
        page = self.page(375, template='hub/report.html', fixture=self.report_fixture(), scripts=self.chart_scripts(
            'chart-values.js', 'chart-theme.js'))
        page.evaluate("HTMLCanvasElement.prototype.getContext = () => null")
        page.add_script_tag(content=self.chart_scripts('report-charts.js', chart=False)[0].read_text(encoding='utf-8'))
        card = page.locator('.rh-chart-card').filter(has=page.locator('#requestTrendChart'))
        self.assertTrue(card.get_by_text('Chart unavailable. Exact values are available below.').is_visible())
        card.locator('summary').click()
        self.assertEqual(card.locator('tbody tr').count(), 3)

    def graph_fixture(self, dashboard):
        context = self.context()
        data = {
            'request_status': {'labels': ['Ongoing', 'Completed'], 'values': [2, 7 if dashboard else 5]},
            'request_priority': {'labels': ['High', 'Normal'], 'values': [1, 6]},
            'request_engagement': {'labels': ['Consulting'], 'values': [2]},
            'request_monthly': {'labels': ['Jul 2026'], 'values': [3]},
            'activity_type': {'labels': ['Design'], 'values': [2]},
            'monthly': {'labels': ['Jul 2026'], 'hours': [2.75]},
        }
        return {**context, 'role': 'requestor', 'is_requestor_ui': True, 'metrics': {'ongoing': 2, 'completed': 7},
                'request_report_data' if dashboard else 'activity_report_data': data}

    def tab_scripts(self, *names):
        return [Path(os.environ['MOBILE_BOOTSTRAP_JS']), *self.chart_scripts(*names)]

    def test_engineer_log_insights_stack_and_open_full_reports(self):
        fixture = self.graph_fixture(False)
        log = self.activity_report_fixture()['activity_logs'][0]
        fixture.update(logs=[log], logs_total_count=1, logs_page_obj=Paginator([log], 50).page(1),
                       hours_summary={'total': 2.5, 'billable': 2.5, 'non_billable': 0})
        scripts = self.tab_scripts('chart-values.js', 'chart-theme.js', 'request-graphs.js', 'activity-logs.js')
        for width in (375, 1280):
            with self.subTest(width=width):
                page = self.page(width, template='hub/activity_logs.html', fixture=fixture, scripts=scripts,
                                 mobile=width == 375, dark=width == 375)
                entry = page.locator('.worklog-entry').bounding_box()
                insights = page.locator('.worklog-insights').bounding_box()
                if width == 375:
                    self.assertGreaterEqual(insights['y'], entry['y'] + entry['height'])
                else:
                    self.assertGreaterEqual(insights['x'], entry['x'] + entry['width'])
                self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
                self.assertIn('100% billable', page.locator('.worklog-summary').inner_text())
                self.assertIn('2.75', page.locator('#worklog-months').inner_text())
                self.assertIn('2 entries', page.locator('#worklog-types').inner_text())
                page.locator('#worklog-reports').click()
                self.assertTrue(page.locator('#activity-graph-pane').is_visible())
                self.assertTrue(page.evaluate('Chart.getChart("activity-monthly-chart")?.width > 0'))

    def test_engineer_edit_keeps_billable_selection_and_separate_delete(self):
        class BillingForm(forms.Form):
            is_billable = forms.ChoiceField(choices=[('false', 'Not Billable'), ('true', 'Billable')])

        fixture = self.graph_fixture(False)
        fixture.update(editing_log=SimpleNamespace(pk=7, is_billable=True), form=BillingForm(initial={'is_billable': True}))
        page = self.page(375, template='hub/activity_logs.html', fixture=fixture,
                         scripts=self.chart_scripts('chart-theme.js', 'activity-logs.js', chart=False))
        dialog = page.get_by_role('dialog', name='Edit Activity Report')
        self.assertTrue(dialog.is_visible())
        self.assertEqual(dialog.locator('#id_is_billable').input_value(), 'true')
        delete = dialog.get_by_role('button', name='Delete')
        page.once('dialog', lambda confirmation: confirmation.dismiss())
        delete.click()
        self.assertTrue(dialog.is_visible())
        self.assertEqual(delete.evaluate('el => el.form.method'), 'post')
        self.assertNotEqual(delete.evaluate('el => el.form.id'), 'activity-log-form')

    def test_graph_tabs_mount_when_shown_and_retheme_without_reset(self):
        for dashboard, path, button, chart_id, value in (
            (False, 'activity_logs', 'activity-graph-tab', 'request-status-chart', 5),
            (True, 'dashboard', 'request-report-graph-tab', 'requestor-status-chart', 7),
        ):
            with self.subTest(view=path):
                page = self.page(320, template=f'hub/{path}.html', fixture=self.graph_fixture(dashboard),
                                 scripts=self.tab_scripts('chart-values.js', 'chart-theme.js', 'request-graphs.js'))
                page.evaluate("window.dispatchEvent(new Event('requesthub:theme-changed'))")
                self.assertFalse(page.evaluate('(id) => !!Chart.getChart(id)', chart_id))
                page.locator('#' + button).click()
                card = page.locator('.rh-chart-card').filter(has=page.locator('#' + chart_id))
                self.assertTrue(page.evaluate('(id) => Chart.getChart(id)?.width > 0', chart_id))
                card.locator('summary').click()
                self.assertEqual(card.locator('tbody tr').all_inner_texts(), [f'Completed\t{value}', 'Ongoing\t2'])
                page.evaluate('''id => {
                    window.shownChart = Chart.getChart(id);
                    window.lightBars = window.shownChart.data.datasets[0].backgroundColor;
                    document.body.classList.add('dark-mode', 'pref-reduce-motion');
                    window.dispatchEvent(new Event('requesthub:theme-changed'));
                }''', chart_id)
                self.assertTrue(page.evaluate('''id => window.shownChart === Chart.getChart(id) &&
                    window.lightBars[0] !== window.shownChart.data.datasets[0].backgroundColor[0]''', chart_id))
                self.assertTrue(card.locator('details').evaluate('el => el.open'))

    def sqr_chart_fixture(self):
        return {**self.context(), 'is_pm': True, 'active_sqr_tab': 'reports', 'sqr_reports_summary': {'off_track_count': 0},
                'sqr_reports_funnel_chart': {'labels': ['Total SQR', 'Approved'], 'totals': [6, 2]},
                'sqr_reports_deal_chart': {'labels': ['Open', 'Closed Won'], 'totals': [4, 2]},
                'sqr_reports_group_chart': {'labels': ['North', 'Central'], 'totals': [2, 4]},
                'sqr_reports_monthly_chart': {'labels': ['Jul 2026', 'Sep 2026'], 'totals': [4, 2]},
                'sqr_reports_revenue_chart': {'labels': ['Closed Won'], 'totals': [12345.67]}}

    def test_sqr_report_breakdowns_match_reports_sizing_without_losing_chart_values(self):
        scripts = self.chart_scripts('chart-values.js', 'chart-theme.js', 'sqr-report-charts.js')
        labels = [f'Northern Infrastructure and Shared Operations Division {n}' for n in range(8)]
        fixture = {**self.sqr_chart_fixture(), 'sqr_reports_group_chart': {'labels': labels, 'totals': list(range(8))},
                   'sqr_reports_deal_chart': {'labels': [], 'totals': []}}
        surface_style = '''el => {
            const { paddingTop, borderRadius } = getComputedStyle(el);
            return [paddingTop, borderRadius];
        }'''
        for width in (1280, 320):
            with self.subTest(width=width):
                report = self.page(width, template='hub/report.html', fixture=self.report_chart_grid_fixture(),
                                   scripts=self.chart_scripts('chart-values.js', 'chart-theme.js', 'report-charts.js'))
                page = self.page(width, template='hub/sqr.html', fixture=fixture, dark=width == 320, scripts=scripts)
                charts = page.locator('#sqr-reports-root .rh-chart-card')
                self.assertEqual(charts.count(), 5)
                sizes = charts.evaluate_all('els => els.map(el => [el.offsetWidth, el.offsetHeight])')
                self.assertLessEqual(max(w for w, _ in sizes) - min(w for w, _ in sizes), 1, sizes)
                self.assertEqual(len({h for _, h in sizes}), 1, sizes)
                self.assertEqual(charts.first.evaluate(surface_style),
                                 report.locator('.rpt-chart-grid article').first.evaluate(surface_style))
                self.assertEqual(page.locator('#sqrFunnelChart').evaluate('el => el.parentElement.clientHeight'),
                                 report.locator('#engagementChart').evaluate('el => el.parentElement.clientHeight'))
                self.assertTrue(page.get_by_text('No data available for this chart.', exact=True).is_visible())
                self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
                ranking = charts.filter(has=page.locator('#sqrGroupDistributionChart'))
                tick_spacing, max_label_height = ranking.evaluate('''el => {
                    const axis = Chart.getChart(el.querySelector('canvas')).scales.y;
                    return [axis.getPixelForTick(1) - axis.getPixelForTick(0),
                            Math.max(...axis.getLabelItems().map(({label, font}) => label.length * font.lineHeight))];
                }''')
                self.assertGreaterEqual(tick_spacing, max_label_height)
                summary = ranking.locator('summary')
                summary.focus()
                page.keyboard.press('Enter')
                self.assertEqual(ranking.locator('tbody th').all_text_contents(), labels)
                self.assertAlmostEqual(charts.nth(2).bounding_box()['height'], sizes[2][1], delta=1)

    def test_sqr_report_metric_tiles_use_reports_spacing_and_reflow_at_phone_width(self):
        fixture = self.sqr_chart_fixture()
        style = '''el => {
            const { paddingTop, borderTopWidth, rowGap } = getComputedStyle(el);
            return [paddingTop, borderTopWidth, rowGap];
        }'''
        for width in (1280, 390, 320):
            with self.subTest(width=width):
                value = '₱1,234,567,890.00' if width == 320 else '₱1,568,950.00'
                fixture['sqr_reports_summary']['won_discounted_total_label'] = value
                page = self.page(width, template='hub/sqr.html', fixture=fixture)
                report = self.page(width, template='hub/report.html', fixture=self.report_fixture())
                if width == 320:
                    for view in (report, page):
                        view.add_style_tag(content='html { font-size: 20px !important; }')
                summary = page.get_by_role('region', name='Sales performance')
                tiles = summary.get_by_text('Won Value', exact=True).locator('..')
                self.assertEqual(tiles.evaluate(style), report.locator('.rpt2-kpi').first.evaluate(style))
                for name, count in (('Sales performance', 6), ('Pipeline actions', 4)):
                    grid = page.get_by_role('region', name=name)
                    sizes = grid.evaluate('''el => [...el.querySelectorAll('strong')].map(({parentElement: tile}) => {
                        const { x, y, width, height } = tile.getBoundingClientRect();
                        return [x, y, Math.round(width), Math.round(height)];
                    })''')
                    self.assertEqual(len(sizes), count)
                    self.assertEqual(len({(w, h) for _, _, w, h in sizes}), 1, sizes)
                    self.assertEqual(sizes[0][1], sizes[1][1])
                    if width < 768:
                        self.assertNotEqual(sizes[1][1], sizes[2][1])
                self.assertTrue(page.get_by_text('Delivery Watchlist').evaluate('el => el.scrollWidth <= el.clientWidth'))
                self.assertTrue(page.get_by_text(value, exact=True).evaluate('''(el, singleLine) => {
                    const range = document.createRange();
                    range.selectNodeContents(el);
                    return el.scrollWidth <= el.clientWidth && (!singleLine || range.getClientRects().length === 1);
                }''', width > 320))
                self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))

    def test_sqr_report_live_refresh_preserves_chart_values_focus(self):
        fixture = self.sqr_chart_fixture()
        page = self.page(390, template='hub/sqr.html', fixture=fixture, scripts=self.chart_scripts('chart-values.js', 'chart-theme.js'))
        refresh_url = 'http://request-hub.test/sqr/?tab=reports'
        page.route(refresh_url, lambda route: route.fulfill(body='<html></html>', content_type='text/html'))
        html = page.content()
        page.goto(refresh_url)
        html = omit_script_elements(html, keep_json_data=True)
        page.set_content(html)
        updated = render_to_string('hub/partials/sqr_reports.html', {
            **fixture, 'sqr_reports_revenue_chart': {'labels': ['Closed Won'], 'totals': [12345.68]},
            'sqr_reports_funnel_chart': {'labels': [f'Stage {n}' for n in range(12)], 'totals': list(range(12, 0, -1))},
        })
        page.evaluate('''html => {
            window.fetch = () => Promise.resolve({json: () => Promise.resolve({ok: true, html})});
        }''', updated)
        scripts = self.chart_scripts('chart-values.js', 'chart-theme.js', 'sqr-report-charts.js')
        for script in scripts:
            if script.is_file():
                page.add_script_tag(content=script.read_text(encoding='utf-8'))
        if not scripts[-1].is_file():
            original = render_to_string('hub/sqr.html', fixture)
            for attrs, script in extract_scripts(original):
                if attrs:
                    continue
                if 'window.initSqrReportsCharts =' in script or 'window.refreshSqrReports =' in script:
                    page.add_script_tag(content=script)
        self.assertEqual(page.evaluate("Chart.getChart('sqrMonthlyTrendChart').data.datasets[0].data"), [4, None, 2])
        self.assertEqual(page.locator('[data-chart-values="sqrMonthlyTrendChart"] tbody th').all_text_contents(), ['Jul 2026', 'Sep 2026'])
        card = page.locator('.rh-chart-card').filter(has=page.locator('#sqrRevenueOverviewChart'))
        summary = card.locator('summary')
        summary.focus()
        page.keyboard.press('Enter')
        self.assertEqual(card.locator('tbody td').inner_text(), '₱12,345.67')
        page.evaluate('window.refreshSqrReports()')
        page.wait_for_function("document.querySelector('[data-chart-values=sqrRevenueOverviewChart] tbody td')?.textContent.includes('345.68')")
        restored = summary.evaluate('''el => {
            const { top, bottom } = el.getBoundingClientRect();
            return { focused: document.activeElement === el, open: el.parentElement.open, top, bottom, height: innerHeight };
        }''')
        self.assertTrue(restored['focused'] and restored['open'] and
                        0 <= restored['top'] <= restored['bottom'] <= restored['height'], restored)
        page.evaluate("window.liveRevenue = Chart.getChart('sqrRevenueOverviewChart')")
        page.evaluate('window.refreshSqrReports()')
        self.assertTrue(page.evaluate("window.liveRevenue === Chart.getChart('sqrRevenueOverviewChart') && Object.keys(Chart.instances).length === 5"))

    def test_phone_detection_survives_blocked_storage_and_resize(self):
        page = self.page()
        page.evaluate("Object.defineProperty(window, 'localStorage', {get() {throw new Error('blocked')}})")
        page.evaluate(self.mode_script)
        for width in (320, 390, 520, 600, 767):
            page.set_viewport_size({'width': width, 'height': 844})
            page.wait_for_function("document.body.classList.contains('view-mobile')")
            self.assertFalse(page.evaluate("document.body.classList.contains('view-mobile-preview')"))
        page.set_viewport_size({'width': 768, 'height': 844})
        page.wait_for_function("!document.body.classList.contains('view-mobile')")

    def test_explicit_preview_only_on_desktop(self):
        page = self.page(1280)
        page.evaluate("Object.defineProperty(window, 'localStorage', {value: {getItem: () => 'mobile'}})")
        page.evaluate(self.mode_script)
        self.assertTrue(page.evaluate("document.body.classList.contains('view-mobile-preview')"))
        page.set_viewport_size({'width': 600, 'height': 844})
        page.wait_for_function("!document.body.classList.contains('view-mobile-preview')")
        self.assertTrue(page.evaluate("document.body.classList.contains('view-mobile')"))

    def test_phone_rows_preserve_container_gutters(self):
        page = self.page(320)
        page.locator('main').evaluate("el => el.innerHTML = '<div class=\"row g-4\"><div class=\"col-12\">Content</div></div>'")
        boxes = page.evaluate("""() => {
            const main = document.querySelector('main').getBoundingClientRect();
            const col = document.querySelector('.col-12').getBoundingClientRect();
            return {left: col.left - main.left, right: main.right - col.right};
        }""")
        self.assertGreaterEqual(boxes['left'], 10)
        self.assertGreaterEqual(boxes['right'], 10)

    def test_phone_controls_are_readable_and_touch_sized(self):
        page = self.page()
        page.locator('main').evaluate("""el => el.innerHTML = '<p>Readable text</p><label>Account</label>' +
            '<input class="mgmt-search-input"><button class="btn-close" aria-label="Close"></button>' +
            '<a class="nav-link" href="#">Reports</a>'""")
        for selector in ('.mgmt-search-input',):
            self.assertGreaterEqual(page.locator(selector).evaluate('el => parseFloat(getComputedStyle(el).fontSize)'), 16)
        for selector in ('.btn-close', '.nav-link'):
            box = page.locator(selector).bounding_box()
            self.assertGreaterEqual(box['height'], 44)
            self.assertGreaterEqual(box['width'], 44)
        self.assertGreaterEqual(page.locator('p').evaluate('el => parseFloat(getComputedStyle(el).fontSize)'), 14)

    def bind_dashboard_search(self, page):
        html = page.content()
        page.route('**/dashboard/?*', lambda route: route.fulfill(content_type='text/html', body=html))
        page.goto('http://localhost/dashboard/?sort=account&page=2')
        calls = []

        def respond(route):
            calls.append(urlsplit(route.request.url).query)
            data = {'ok': True, 'html_rows': '', 'total_count': 3, 'search_query': 'ac'}
            if 'suggest=1' in calls[-1]:
                data['suggestions'] = [{'value': 'Acme Systems', 'source': 'Account'},
                                       {'value': 'Access review', 'source': 'Teams topic'},
                                       {'value': 'Network access <test>', 'source': 'Description'}]
            route.fulfill(json=data)

        page.route('**/dashboard/live/**', respond)
        rendered = render_to_string('hub/dashboard.html', self.context())
        script = next(code for _, code in extract_scripts(rendered) if 'function runSearch()' in code)
        page.add_script_tag(content=script)
        page.evaluate('window.initDashboardRequestSearch()')
        return calls

    def test_dashboard_autocomplete(self):
        for width, mobile in ((1280, False), (375, True)):
            with self.subTest(width=width):
                page = self.page(width, template='hub/dashboard.html', dark=mobile, mobile=mobile)
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                calls = self.bind_dashboard_search(page)
                search = page.get_by_role('combobox', name='Search requests')
                search.fill('ac')
                option = page.get_by_role('option').first
                option.wait_for()
                self.assertEqual(calls, ['sort=account&q=ac&suggest=1'])
                self.assertIn('<test>', page.get_by_role('option').last.inner_text())
                self.assertLessEqual(page.get_by_role('listbox').evaluate('el => el.getBoundingClientRect().right'), width)
                search.press('ArrowUp')
                search.press('ArrowDown')
                self.assertEqual(search.get_attribute('aria-activedescendant'), option.get_attribute('id'))
                if mobile:
                    option.tap()
                else:
                    search.press('Enter')
                page.wait_for_url('**/?sort=account&q=Acme+Systems')
                self.assertEqual(search.input_value(), 'Acme Systems')
                self.assertEqual(search.get_attribute('aria-expanded'), 'false')
                self.assertEqual(calls[1:], ['sort=account&q=Acme+Systems'])
                search.fill('ac')
                search.press('Escape')
                page.wait_for_url('**/?sort=account&q=ac')
                self.assertTrue(option.is_hidden())
                search.fill('free text')
                search.press('Enter')
                page.wait_for_url('**/?sort=account&q=free+text')
                self.assertFalse(errors)

    def test_dashboard_suggestion_dismissal_and_late_responses(self):
        page = self.page(812, 375, template='hub/dashboard.html')
        self.bind_dashboard_search(page)
        search = page.get_by_role('combobox', name='Search requests')
        menu = page.get_by_role('listbox', name='Search suggestions')
        pending = []

        def hold_suggestions(route):
            if 'suggest=1' in route.request.url:
                pending.append(route)
            else:
                route.fulfill(json={'ok': True, 'html_rows': '', 'total_count': 4, 'search_query': 'a'})

        page.route('**/dashboard/live/**', hold_suggestions)
        result = {'ok': True, 'html_rows': '', 'total_count': 2, 'search_query': 'ac',
                  'suggestions': [{'value': 'Acme', 'source': 'Account'}]}
        with page.expect_request('**/dashboard/live/**'):
            search.fill('ac')
        search.press('Escape')
        pending.pop().fulfill(json=result)
        page.wait_for_url('**/?sort=account&q=ac')
        self.assertTrue(menu.is_hidden())
        with page.expect_request('**/dashboard/live/**'):
            search.fill('acm')
        with page.expect_request('**/dashboard/live/**') as request:
            search.fill('a')
            pending.pop().fulfill(json=result)
        self.assertNotIn('suggest=', request.value.url)
        page.wait_for_url('**/?sort=account&q=a')
        self.assertTrue(menu.is_hidden())
        search.dispatch_event('compositionstart')
        search.fill('abc')
        search.press('Enter')
        self.assertEqual(page.url.split('?')[1], 'sort=account&q=a')
        with page.expect_request('**/dashboard/live/**'):
            search.dispatch_event('compositionend')
        search.focus()
        pending.pop().fulfill(json=result)
        menu.wait_for()
        search.press('Tab')
        self.assertTrue(menu.is_hidden())

    def test_oled_dashboard_preserves_alerts_on_hover(self):
        from playwright.sync_api import expect

        fixture = self.context()
        fixture['user'].christmas_default_overridden = True
        fixture['user'].banner_gradient = 'oled'
        page = self.page(1280, template='hub/dashboard.html', fixture=fixture, dark=True, mobile=False)
        rows = page.locator('.dashboard-table-wrapper tbody').first
        rows.evaluate('''body => {
            body.innerHTML = `<tr><td>Normal</td></tr>
                <tr class="table-danger"><td>Overdue</td></tr>
                <tr><td class="table-warning">Warning</td></tr>`;
        }''')
        colors = set()
        for label in ('Normal', 'Overdue', 'Warning'):
            cell = rows.get_by_text(label, exact=True)
            color = cell.evaluate('el => getComputedStyle(el).backgroundColor')
            colors.add(color)
            cell.hover()
            if label == 'Normal':
                expect(cell).not_to_have_css('background-color', color)
            else:
                expect(cell).to_have_css('background-color', color)
        self.assertEqual(len(colors), 3)

    def test_admin_request_toolbar_keeps_search_and_actions_visible(self):
        from playwright.sync_api import expect

        fixture = {**self.context(), 'can_create_request': True, 'dashboard_search_query': 'sample',
                   'requests_total_count': 12345, 'filter_toggle_link': '?filters=1'}
        fixture['user'].christmas_default_overridden = True
        fixture['user'].banner_gradient = 'slate'
        for width, dark in ((320, True), (1280, False), (1280, True)):
            with self.subTest(width=width, dark=dark):
                page = self.page(width, template='hub/dashboard.html', fixture=fixture, dark=dark, mobile=width < 768)
                toolbar = page.locator('.dashboard-toolbar')
                search = toolbar.get_by_role('combobox', name='Search requests')
                count = toolbar.get_by_text('12345 matches')
                self.assertLessEqual(search.bounding_box()['x'] + search.bounding_box()['width'], count.bounding_box()['x'])
                self.assertLessEqual(toolbar.evaluate('el => el.scrollWidth - el.clientWidth'), 1)
                if dark:
                    for element in (toolbar.locator('..'), toolbar, count, toolbar.get_by_role('link', name='Toggle filters')):
                        expect(element).to_have_css('background-color', 'rgba(0, 0, 0, 0)')
                search.focus()
                page.keyboard.press('Tab')
                self.assertTrue(toolbar.get_by_role('button', name='New Request').evaluate(
                    "el => el.matches(':focus-visible') && getComputedStyle(el).outlineStyle !== 'none'"))

    def test_engineer_queue_keeps_selected_actions_when_switching_layouts(self):
        from playwright.sync_api import expect

        items = [SimpleNamespace(
            pk=pk, reference_code=f'REQ-{pk}', account=SimpleNamespace(name=f'Account {pk}'),
            queue_requestor='Example requestor', priority=priority, status='ongoing',
            teams_chat_url='available', teams_limit_reached=pk == 2,
        ) for pk, priority in [(1, 'high'), (2, 'medium')]]
        fixture = {**self.context(), 'role': 'engineer', 'active_tab': 'backup', 'requests': items,
                   'requests_total_count': 2, 'active_metric_filter': 'ongoing'}
        page = self.page(1024, template='hub/dashboard.html', fixture=fixture, mobile=False, dark=True,
                         scripts=[settings.BASE_DIR / 'static' / 'js' / 'engineer-queue.js'])
        rows = page.locator('[data-queue-row]')
        rows.nth(1).press('Space')
        panel = page.get_by_role('complementary', name='Selected request')
        expect(panel.get_by_role('link', name='Manage')).to_have_attribute('href', '/requests/2/manage/collab/')
        expect(panel.get_by_role('button', name='Teams')).to_be_disabled()
        page.set_viewport_size({'width': 375, 'height': 812})
        rows.first.press('Enter')
        dialog = page.get_by_role('dialog', name='Request details')
        expect(dialog.get_by_role('link', name='Manage')).to_have_attribute('href', '/requests/1/manage/collab/')
        expect(dialog.get_by_role('button', name='Teams')).to_be_enabled()
        page.keyboard.press('Escape')
        expect(rows.first).to_be_focused()
        page.set_viewport_size({'width': 1024, 'height': 812})
        expect(panel.get_by_role('link', name='Manage')).to_have_attribute('href', '/requests/1/manage/collab/')

    def test_dashboard_and_sqr_contain_scrolling_tables(self):
        for template in ('hub/dashboard.html', 'hub/sqr.html'):
            for width in (320, 390, 520, 600, 767, 768, 1280):
                with self.subTest(template=template, width=width):
                    page = self.page(width, template=template)
                    self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), width)
                    wrapper = page.locator('.table-responsive').first
                    if wrapper.count():
                        wrapper.evaluate("el => {el.querySelector('table').style.minWidth = '2000px'; el.scrollLeft = 80}")
                        self.assertGreater(wrapper.evaluate('el => el.scrollLeft'), 0)
                        self.assertLessEqual(wrapper.bounding_box()['width'], width)

    def test_ppt_hides_sqr_header_from_view_and_keyboard(self):
        template = (settings.BASE_DIR / 'templates' / 'hub' / 'sqr.html').read_text(encoding='utf-8')
        view_script = next(script for attrs, script in extract_scripts(template)
                           if 'src' not in attrs and '// ── SQR table view toggle' in script)
        for width, dark in ((375, False), (375, True), (1280, False), (1280, True)):
            with self.subTest(width=width, dark=dark):
                page = self.page(width, template='hub/sqr.html', dark=dark,
                                 fixture={**self.context(), 'show_classic_sqr_tracker': True})
                page.locator('main').evaluate("el => el.insertAdjacentHTML('beforeend', '<section data-sqr-view-panel=\"performance\" hidden></section>')")
                page.evaluate(view_script)
                page.evaluate("window.setSqrView('performance')")
                header = page.locator('[data-sqr-header]')
                button = header.locator('[data-sqr-view-button="tracker"]')
                heading = page.get_by_role('heading', name='Service Quotation Request', exact=True)
                self.assertFalse(header.is_visible())
                self.assertEqual(heading.count(), 0)
                self.assertFalse(button.evaluate("el => { el.focus(); return document.activeElement === el; }"))
                page.evaluate("window.setSqrView('tracker')")
                self.assertTrue(header.is_visible())
                self.assertEqual(heading.count(), 1)
                self.assertTrue(button.evaluate("el => { el.focus(); return document.activeElement === el; }"))

    def test_unified_sqr_header_popover_preserves_applied_filters_when_reopened(self):
        from playwright.sync_api import expect

        template = 'hub/sqr.html'
        fixture = {**self.context(), 'active_sqr_view': 'prototype', 'show_classic_sqr_tracker': False}
        view_script = next(script for attrs, script in extract_scripts(render_to_string(template, fixture))
                           if 'src' not in attrs and '// ── SQR table view toggle' in script)
        static_js = settings.BASE_DIR / 'static' / 'js'
        for width, dark in ((375, True), (1280, False)):
            with self.subTest(width=width, dark=dark):
                page = self.page(width, template=template, dark=dark, fixture=fixture, scripts=(
                    static_js / 'sqr-filter-core.js', static_js / 'sqr-filter-controls.js',
                ))
                page.evaluate(view_script)
                page.evaluate('''() => {
                    window.fetch = async () => new Response(JSON.stringify({
                        viewer: {pk: 1, is_pm: true, is_engineer: false}, options: {},
                        schema: {fields: [], stages: [['opportunity', 'Opportunity'], ['delivery', 'Delivery']]},
                        records: ['opportunity', 'delivery'].map((stage, index) => ({
                            pk: index + 1, ref: `SQR-DEMO-${index + 1}`, account: `Demo customer ${index + 1}`,
                            service: 'Synthetic project', stage, attention: [], status: 'reviewed',
                            created_at: '2026-01-01', total: '100', perms: {}, urls: {}
                        }))
                    }), {headers: {'Content-Type': 'application/json'}});
                }''')
                page.add_script_tag(path=static_js / 'sqr-tracker-prototype.js')
                tracker = page.get_by_role('region', name='SQR Tracker', exact=True)
                cards = tracker.locator('.sqr-proto__card')
                expect(cards).to_have_count(2)
                header = page.locator('[data-sqr-header]')
                toggle = header.get_by_role('button', name=re.compile('^Filters'))
                panel = page.get_by_role('dialog', name='Filters')
                stage = panel.get_by_role('button', name='Stage', exact=True)
                expect(header.get_by_role('combobox', name='Sort SQRs')).to_be_visible()
                expect(panel).to_be_hidden()
                toggle.focus()
                top = tracker.evaluate('el => el.offsetTop')
                page.keyboard.press('Enter')
                expect(panel).to_be_visible()
                self.assertEqual(tracker.evaluate('el => el.offsetTop'), top)
                self.assertTrue(panel.evaluate('''el => {
                    const rect = el.getBoundingClientRect();
                    return rect.left >= 0 && rect.right <= innerWidth && rect.top >= 0 && rect.bottom <= innerHeight;
                }'''))
                expect(panel.locator('#sqr-proto-filters button:visible')).to_have_text([
                    'Project Manager', 'SSE', 'My Assigned', 'Clear all', 'Show 2 SQRs',
                ])
                page.keyboard.press('Tab')
                expect(panel.get_by_role('button', name='Project Manager')).to_be_focused()
                page.keyboard.press('Enter')
                page.keyboard.press('Escape')
                expect(panel).to_be_visible()
                expect(panel.get_by_role('button', name='Project Manager')).to_have_attribute('aria-expanded', 'false')
                panel.get_by_text('More filters').click()
                stage.click()
                panel.get_by_role('checkbox', name='Delivery (1)').check()
                panel.get_by_role('button', name='Apply Stage', exact=True).click()
                expect(cards).to_have_count(1)
                expect(cards.first).to_contain_text('Demo customer 2')
                badge = toggle.locator('#sqr-proto-filter-badge')
                expect(badge).to_have_text('1')
                expect(badge).to_be_visible()
                expect(header.locator('#sqr-proto-match-count')).to_have_text('1 SQR')
                panel.get_by_role('button', name='Show 1 SQR', exact=True).click()
                expect(panel).to_be_hidden()
                expect(toggle).to_be_focused()
                header.get_by_role('button', name='Table', exact=True).click()
                expect(tracker.locator('tr[data-pk]')).to_have_count(1)
                header.get_by_role('button', name='List', exact=True).click()
                toggle.click()
                expect(panel.get_by_role('button', name='Remove Stage: Delivery')).to_be_visible()
                self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), width)
                panel.get_by_role('button', name='Clear all', exact=True).click()
                expect(cards).to_have_count(2)
                expect(badge).to_be_hidden()
                expect(header.locator('#sqr-proto-match-count')).to_have_text('2 SQRs')
                page.keyboard.press('Escape')
                expect(panel).to_be_hidden()
                expect(toggle).to_be_focused()

    def unified_sqr_scroll_page(self, *, mobile=False):
        template = 'hub/sqr.html'
        fixture = {**self.context(), 'active_sqr_view': 'prototype', 'show_classic_sqr_tracker': False,
                   'csrf_token': '0' * 32}
        view_script = next(script for attrs, script in extract_scripts(render_to_string(template, fixture))
                           if 'src' not in attrs and '// ── SQR table view toggle' in script)
        static_js = settings.BASE_DIR / 'static' / 'js'
        page = self.page(390 if mobile else 1280, 620, template=template, fixture=fixture, mobile=mobile, scripts=(
            static_js / 'smooth-scroll.js', static_js / 'sqr-filter-core.js', static_js / 'sqr-filter-controls.js',
        ))
        page.evaluate(view_script)
        page.evaluate('''() => {
            window.fetch = async () => new Response(JSON.stringify({
                viewer: {pk: 1, is_pm: true, is_engineer: false}, options: {},
                schema: {fields: [], stages: [['delivery', 'Delivery']]},
                records: Array.from({length: 36}, (_, i) => ({
                    pk: i + 1, ref: `SQR-DEMO-${i + 1}`, account: `Demo customer ${i + 1}`,
                    service: 'Synthetic project', stage: 'delivery', attention: [], status: 'reviewed',
                    created_at: '2026-01-01', total: '100', perms: {}, urls: {}
                }))
            }), {headers: {'Content-Type': 'application/json'}});
        }''')
        page.add_script_tag(path=static_js / 'sqr-tracker-prototype.js')
        page.locator('.sqr-proto__card').first.wait_for()
        return page

    def test_unified_sqr_wheel_scrolls_the_page_at_list_edges(self):
        for edge, delta in (('top', -160), ('bottom', 160)):
            with self.subTest(edge=edge):
                page = self.unified_sqr_scroll_page()
                items = page.locator('#sqr-proto-items')
                if edge == 'top':
                    items.evaluate('''el => window.scrollTo({
                        top: scrollY + el.getBoundingClientRect().top - 185, behavior: 'instant'
                    })''')
                else:
                    items.evaluate('el => el.scrollTop = el.scrollHeight - el.clientHeight - 80')
                box = items.bounding_box()
                x, y = round(box['x'] + 80), round(box['y'] + 38)
                self.assertTrue(items.evaluate('(el, point) => el.contains(document.elementFromPoint(...point))', [x, y]))
                start = page.evaluate('scrollY')
                self.assertGreater(page.evaluate('''delta => delta < 0 ? scrollY :
                    document.scrollingElement.scrollHeight - innerHeight - scrollY''', delta), abs(delta))
                page.mouse.move(x, y)
                if edge == 'bottom':
                    # Reach the compositor's actual limit with a wheel gesture rather than rounding scrollTop.
                    page.mouse.wheel(0, 160)
                    page.wait_for_function('el => el.scrollHeight - el.clientHeight - el.scrollTop <= 1',
                                           arg=items.element_handle(), timeout=1500)
                    self.assertEqual(page.evaluate('scrollY'), start)
                inner = items.evaluate('el => el.scrollTop')
                page.mouse.wheel(0, delta)
                page.wait_for_function('([start, delta]) => (scrollY - start) * Math.sign(delta) > 40',
                                       arg=[start, delta], timeout=1500)
                self.assertAlmostEqual(items.evaluate('el => el.scrollTop'), inner, delta=1)

    def test_unified_sqr_touch_scrolls_results_and_hands_off_at_list_edge(self):
        for distance in (-160, 160):
            with self.subTest(distance=distance):
                page = self.unified_sqr_scroll_page(mobile=True)
                items = page.locator('#sqr-proto-items')
                items.evaluate('''el => window.scrollTo({
                    top: scrollY + el.getBoundingClientRect().top - 185, behavior: 'instant'
                })''')
                box = items.bounding_box()
                x, y = round(box['x'] + 80), round(box['y'] + 38)
                self.assertTrue(items.evaluate('(el, point) => el.contains(document.elementFromPoint(...point))', [x, y]))
                start = page.evaluate('scrollY')
                self.assertGreater(start, 160)
                cdp = page.context.new_cdp_session(page)
                cdp.send('Input.dispatchTouchEvent', {'type': 'touchStart', 'touchPoints': [{'x': x, 'y': y}]})
                for step in range(1, 9):
                    cdp.send('Input.dispatchTouchEvent', {
                        'type': 'touchMove', 'touchPoints': [{'x': x, 'y': y + distance * step // 8}],
                    })
                cdp.send('Input.dispatchTouchEvent', {'type': 'touchEnd', 'touchPoints': []})
                if distance < 0:
                    page.wait_for_function('el => el.scrollTop > 40', arg=items.element_handle(), timeout=1500)
                    self.assertEqual(page.evaluate('scrollY'), start)
                else:
                    page.wait_for_function('start => scrollY < start - 40', arg=start, timeout=1500)
                    self.assertEqual(items.evaluate('el => el.scrollTop'), 0)

    def test_navigation_remains_touch_and_keyboard_accessible(self):
        page = self.page(320, template='hub/dashboard.html')
        page.evaluate(self.navbar_script)
        self.assertEqual(page.locator('.navbar-toggler').count(), 0)
        dashboard = page.locator('#navbarNav').get_by_role('link', name='Dashboard')
        dashboard.tap(trial=True)
        avatar = page.locator('#nav-avatar-trigger')
        self.assertGreaterEqual(avatar.bounding_box()['width'], 44)
        avatar.focus()
        page.keyboard.press('Tab')
        self.assertTrue(dashboard.evaluate("el => el.matches(':focus-visible') && getComputedStyle(el).outlineStyle !== 'none'"))
        self.assertEqual(dashboard.locator('.nav-label').evaluate('el => getComputedStyle(el).opacity'), '1')
        avatar.focus()
        page.keyboard.press('Enter')
        menu = page.locator('#nav-avatar-menu')
        self.assertEqual(menu.get_attribute('aria-hidden'), 'false')
        box = menu.bounding_box()
        self.assertGreaterEqual(box['x'], 0)
        self.assertLessEqual(box['x'] + box['width'], 320)
        page.keyboard.press('Escape')
        self.assertEqual(menu.get_attribute('aria-hidden'), 'true')

    def page_with_pending_chart(self, template: str, fixture: dict, path: str) -> 'tuple[Page, Route]':
        """Serve a full rendered page with Chart.js held and all other assets local."""
        html = render_to_string(template, {**fixture, 'csrf_token': '0' * 32})
        page = self.browser.new_page(viewport={'width': 792, 'height': 912}, reduced_motion='reduce')
        self.addCleanup(page.close)
        page.set_default_timeout(3000)
        url = 'http://request-hub.test' + path
        pending = []

        def serve(route: 'Route') -> None:
            """Delay only Chart.js while serving synthetic fixtures offline."""
            request_url = route.request.url
            asset_path = urlsplit(request_url).path
            if request_url == url:
                route.fulfill(body=html, content_type='text/html')
            elif asset_path.endswith('/chart.umd.min.js'):
                pending.append(route)
            elif asset_path.endswith('/bootstrap.min.css'):
                route.fulfill(body=self.bootstrap, content_type='text/css')
            elif asset_path.endswith('/bootstrap.bundle.min.js'):
                route.fulfill(path=Path(os.environ['MOBILE_BOOTSTRAP_JS']))
            elif request_url.startswith('http://request-hub.test/') and asset_path.startswith(settings.STATIC_URL):
                asset = settings.BASE_DIR / 'static' / asset_path[len(settings.STATIC_URL):]
                if asset.is_file():
                    route.fulfill(path=asset)
                else:
                    route.abort()
            else:
                route.abort()

        page.route('**/*', serve)
        with page.expect_request('**/chart.umd.min.js'):
            page.goto(url, wait_until='commit')
        page.locator('script[src$="/chart.umd.min.js"]').wait_for(state='attached')
        self.assertEqual(len(pending), 1)
        return page, pending[0]

    def test_reports_shell_finishes_parsing_before_chart_cdn_responds(self) -> None:
        """Keep navigation and report details usable before charts load or fail."""
        from playwright.sync_api import expect

        fixture = self.report_fixture()
        fixture['attention_requests'] = [
            {'reference': f'REQ-{n:05}', 'account': 'North Ops', 'engineer': 'Report Engineer',
             'priority': 'High', 'due_date': date(2026, 8, 15), 'is_overdue': True, 'days': 3,
             'url': f'/requests/{n}/'} for n in range(1, 8)
        ]
        for cdn_available in (True, False):
            with self.subTest(cdn_available=cdn_available):
                page, chart = self.page_with_pending_chart('hub/report.html', fixture, '/reports/')
                page.wait_for_function('document.readyState === "interactive"')
                dashboard = page.locator('#navbarNav').get_by_role('link', name='Dashboard', exact=True)
                dashboard.click(trial=True)
                dashboard.hover()
                expect(dashboard.locator('.nav-label')).to_have_css('opacity', '1')

                attention = page.get_by_role('article', name='Needs Attention')
                attention.get_by_role('button', name='Load more').click()
                dialog = page.get_by_role('dialog', name='Needs Attention')
                expect(dialog.get_by_role('link', name='REQ-00007')).to_be_visible()
                page.keyboard.press('Escape')
                self.assertEqual(page.evaluate('document.readyState'), 'interactive')

                if cdn_available:
                    chart.fulfill(path=Path(os.environ['MOBILE_CHART_JS']), content_type='application/javascript')
                    page.wait_for_function('window.Chart?.getChart("requestTrendChart")')
                else:
                    chart.abort()
                card = page.locator('article').filter(has=page.locator('#requestTrendChart'))
                card.locator('summary').click()
                expect(card.locator('tbody td')).to_have_text(['0', '0', '—', '1', '4', '3'])
                fallback = card.get_by_text('Chart unavailable. Exact values are available below.')
                if cdn_available:
                    expect(fallback).to_be_hidden()
                else:
                    expect(fallback).to_be_visible()

    def test_requestor_can_select_an_account_before_chart_cdn_responds(self) -> None:
        """Enhance and open the request form without waiting for Chart.js."""
        from playwright.sync_api import expect

        class RequestFixtureForm(forms.Form):
            """Render an account field with the production autocomplete data hook."""

            account_name = forms.CharField(widget=forms.TextInput(attrs={'list': 'account-name-options'}))

        fixture = {**self.graph_fixture(True), 'form': RequestFixtureForm(),
                   'account_name_choices': ['North Operations', 'Other Account']}
        page, chart = self.page_with_pending_chart('hub/dashboard.html', fixture, '/dashboard/')
        page.get_by_role('button', name='New Request').click()
        dialog = page.get_by_role('dialog', name='Create Request')
        account = dialog.get_by_role('combobox', name='Account name', exact=True)
        account.fill('North')
        account.press('ArrowDown')
        account.press('Enter')
        expect(account).to_have_value('North Operations')
        self.assertEqual(page.evaluate('document.readyState'), 'interactive')

        graph = page.get_by_role('tab', name='Request Report Graph')
        page.get_by_role('button', name='Cancel', exact=True).click()
        graph.click()
        expect(graph).to_have_attribute('aria-selected', 'true')
        chart.fulfill(path=Path(os.environ['MOBILE_CHART_JS']), content_type='application/javascript')
        page.wait_for_function('window.Chart?.getChart("requestor-status-chart")')

    def management_page(self, tab, **fixture):
        html = render_to_string('hub/management.html', {**self.context(), 'active_tab': tab, **fixture})
        page = self.browser.new_page(viewport={'width': 375, 'height': 844}, reduced_motion='reduce')
        self.addCleanup(page.close)
        page.route('**/*', lambda route: route.abort())
        url = f'http://request-hub.test/management/?tab={tab}'
        page.route(url, lambda route: route.fulfill(body=html, content_type='text/html'))
        if tab == 'accounts':
            script = settings.BASE_DIR / 'static' / 'hub' / 'management-accounts.js'
            page.route('**/static/hub/management-accounts.js', lambda route: route.fulfill(path=script))
        page.goto(url)
        return page

    def test_failed_user_search_explains_stale_results_and_clears_on_recovery(self):
        from playwright.sync_api import expect

        def results(username):
            users = [User(pk=2, username=username, role=User.Roles.ENGINEER)]
            return {'users': users, 'users_page_obj': Paginator(users, 50).page(1)}

        page = self.management_page('users', **results('previous-user'))
        search = page.get_by_role('textbox', name='Search users')
        rows = page.locator('#users-tbody')
        status = page.locator('#users-pane').get_by_role('status')
        page.route('**/*user_q=offline-user', lambda route: route.fulfill(status=503))
        search.fill('offline-user')
        expect(status).to_contain_text('Showing previous results', timeout=3000)
        expect(rows).to_contain_text('previous-user')

        fragment = render_to_string('hub/management.html#user-results', {
            **results('recovered-user'), 'user_search_query': 'recovered-user',
        })
        page.route('**/*user_q=recovered-user', lambda route: route.fulfill(body=fragment, content_type='text/html'))
        search.fill('recovered-user')
        expect(rows).to_contain_text('recovered-user')
        expect(status).to_be_empty()

    def test_account_tab_navigation_only_warns_for_unsaved_edits(self):
        from playwright.sync_api import expect

        from hub.models import Account
        from hub.views import UserManagementView

        formset = UserManagementView.account_form_class(queryset=Account.objects.none())
        page = self.management_page('accounts', account_formset=formset, account_new_form=formset[0],
                                    account_list_url='?tab=accounts')
        accounts_url = page.url
        users = page.locator('#users-tab')
        save = page.get_by_role('button', name='Save Changes', include_hidden=True)
        dialogs = []

        def dismiss(dialog):
            dialogs.append(dialog.type)
            dialog.dismiss()

        page.on('dialog', dismiss)
        page.route('**/management/?tab=users', lambda route: route.fulfill(body='<h1>Users</h1>', content_type='text/html'))
        with self.subTest(state='filter only'):
            page.locator('#account-search').fill('name filter')
            expect(save).to_be_hidden(timeout=1000)
            users.click()
            page.get_by_role('heading', name='Users').wait_for(timeout=3000)
            self.assertEqual(dialogs, [])

        with self.subTest(state='unsaved edit'):
            page.goto(accounts_url)
            name = page.locator('#id_form-0-name')
            name.click()
            name.fill('Unsaved account')
            expect(save).to_be_visible(timeout=3000)
            users.click()
            self.assertEqual(dialogs, ['beforeunload'])
            expect(name).to_have_value('Unsaved account')

            page.route(accounts_url, lambda route: route.fulfill(body='<h1>Accounts saved</h1>', content_type='text/html'))
            with page.expect_request(lambda request: request.method == 'POST' and request.url == accounts_url):
                save.click()
            page.get_by_role('heading', name='Accounts saved').wait_for(timeout=3000)
            self.assertEqual(dialogs, ['beforeunload'])

    def test_stale_changelog_refresh_reloads_the_feed_at_the_release_heading(self):
        from django.urls import reverse
        from django.utils import timezone
        from playwright.sync_api import expect

        origin = 'http://request-hub.test'
        feed = f"{origin}{reverse('hub:notifications')}?tab=changelogs&page=2"
        back_url = f'{feed}#changelog-7-title'
        disclosure = render_to_string('hub/partials/changelog_deferred_comparison.html', {
            'entry': SimpleNamespace(pk=7, updated_at=timezone.now()),
            'section': 'visual', 'comparison_index': 2, 'comparison': {'title': 'Previous comparison'},
            'page_obj': SimpleNamespace(number=2),
        })
        stale = render_to_string('hub/changelog_preview.html#preview', {'stale': True, 'back_url': back_url})
        page = self.browser.new_page(viewport={'width': 375, 'height': 844})
        self.addCleanup(page.close)
        page.route('**/*', lambda route: route.abort())
        page.route(feed, lambda route: route.fulfill(
            body=f'<details><summary>Previous comparison</summary>{disclosure}</details>', content_type='text/html',
        ))
        page.goto(feed)
        detail = page.get_by_role('link', name='View comparison: Previous comparison', include_hidden=True)
        page.route(origin + detail.get_attribute('href'), lambda route: route.fulfill(
            status=409, body=stale, content_type='text/html',
        ))
        script = settings.BASE_DIR / 'static' / 'hub' / 'changelog-previews.js'
        page.add_script_tag(content=script.read_text(encoding='utf-8'))
        page.route(feed, lambda route: route.fulfill(
            body='<h1 id="changelog-7-title">Refreshed releases</h1>', content_type='text/html',
        ))

        page.locator('summary').click()
        expect(page.get_by_role('status')).to_contain_text('comparisons have changed', timeout=3000)
        page.get_by_role('link', name='Refresh published updates').click()
        expect(page.get_by_role('heading', name='Refreshed releases')).to_be_visible(timeout=3000)
        expect(page).to_have_url(back_url)

    def navigation_page(self, width, height=844, *, dark=False, seasonal=False, font_size=16, reduce_motion=True):
        fixture = {**self.report_fixture(), 'new_ticket_count': 128, 'csrf_token': '0' * 32}
        fixture['request'].user.christmas_default_overridden = True
        fixture['request'].user.banner_gradient = 'christmas' if seasonal else User.DEFAULT_THEME
        page = self.page(width, height, template='hub/report.html', fixture=fixture, dark=dark)
        assets = Path(os.environ['MOBILE_BOOTSTRAP_CSS']).parent
        icons = (assets / 'bootstrap-icons.css').read_text(encoding='utf-8')
        font = base64.b64encode((assets / 'bootstrap-icons.woff2').read_bytes()).decode('ascii')
        icons = re.sub(r'@font-face\s*\{[^}]+\}',
                       f'@font-face{{font-family:bootstrap-icons;src:url(data:font/woff2;base64,{font})}}', icons, count=1)
        page.emulate_media(reduced_motion='reduce' if reduce_motion else 'no-preference')
        page.add_style_tag(content=icons)
        page.evaluate('''([fontSize, dark, seasonal, reduceMotion]) => {
            document.documentElement.style.fontSize = `${fontSize}px`;
            document.body.classList.toggle('pref-reduce-motion', reduceMotion);
            const nav = document.querySelector('[data-nav-surface]');
            if (dark) nav.dataset.navSurface = 'dark';
            if (seasonal) nav.classList.add('seasonal-lights--active');
            return document.fonts.ready.then(() => undefined);
        }''', [font_size, dark, seasonal, reduce_motion])
        page.wait_for_function('size => getComputedStyle(document.documentElement).fontSize === `${size}px`', arg=font_size)
        page.evaluate(self.navbar_script)
        return page

    def test_phone_and_profile_preview_keep_header_and_fixed_navigation_in_reach(self):
        for width, font_size in ((320, 16), (320, 20), (375, 16), (390, 16), (1440, 16)):
            with self.subTest(width=width, font_size=font_size):
                page = self.navigation_page(width, font_size=font_size)
                if width == 1440:
                    page.evaluate("Object.defineProperty(window, 'localStorage', {value: {getItem: () => 'mobile'}})")
                    page.evaluate(self.mode_script)
                boxes = [page.locator(selector).bounding_box() for selector in (
                    '.navbar-brand', '.navbar .checkbox-label', '#nav-avatar-trigger',
                )]
                self.assertLessEqual(max(box['y'] for box in boxes), min(box['y'] + box['height'] for box in boxes))
                for left, right in itertools.pairwise(boxes):
                    self.assertLessEqual(left['x'] + left['width'], right['x'] + 1, boxes)
                for control in boxes[1:]:
                    self.assertGreaterEqual(min(control['height'], control['width']), 44)
                pages = page.locator('#navbarNav')
                dock = pages.bounding_box()
                self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), width)
                self.assertAlmostEqual(dock['y'] + dock['height'], page.viewport_size['height'], delta=12)
                self.assertLessEqual(dock['width'], min(width, 390))
                self.assertAlmostEqual(dock['x'] + dock['width'] / 2, width / 2, delta=1)
                links = pages.get_by_role('link').all()
                self.assertEqual(len(links), 6)
                for link in links:
                    box = link.bounding_box()
                    icon = link.locator('.nav-icon').bounding_box()
                    self.assertGreaterEqual(min(box['width'], box['height']), 44)
                    self.assertAlmostEqual(icon['x'] + icon['width'] / 2, box['x'] + box['width'] / 2, delta=1)
                    self.assertGreaterEqual(box['x'], dock['x'])
                    self.assertLessEqual(box['x'] + box['width'], dock['x'] + dock['width'])
                page.evaluate('window.scrollTo({top: document.body.scrollHeight, behavior: "instant"})')
                self.assertGreater(page.evaluate('scrollY'), 0)
                self.assertAlmostEqual(pages.bounding_box()['y'], dock['y'], delta=1)
                self.assertLessEqual(page.locator('#request-hub-page').evaluate('el => el.getBoundingClientRect().bottom'), dock['y'])

    def test_phone_dashboard_chat_does_not_cover_notifications(self):
        fixture = self.context()
        fixture['user'].show_chatbot = True
        page = self.page(390, template='hub/dashboard.html', fixture=fixture)
        dock = page.locator('#navbarNav')
        toggle = page.locator('#ai-chat-toggle-btn').bounding_box()
        self.assertLessEqual(toggle['y'] + toggle['height'], dock.bounding_box()['y'])
        page.evaluate('''() => {
            const base = document.createElement('base');
            base.href = 'http://testserver/';
            document.head.append(base);
        }''')
        page.route('http://testserver/notifications/', lambda route: route.fulfill(body='Notifications', content_type='text/html'))
        dock.get_by_role('link', name='Notifications').tap()
        page.wait_for_url('http://testserver/notifications/')

    def test_navigation_keeps_focus_across_breakpoints(self):
        page = self.navigation_page(640, 280, reduce_motion=False)
        reports = page.locator('#navbarNav').get_by_role('link', name='Reports')
        reports.focus()
        for width in (1440, 1259, 390):
            page.set_viewport_size({'width': width, 'height': 460})
            page.wait_for_function("mobile => document.body.classList.contains('view-mobile') === mobile", arg=width < 768)
            self.assertTrue(reports.evaluate('el => el === document.activeElement'))
            self.assertEqual(reports.bounding_box()['y'] > 350, width < 768)

    def test_christmas_navigation_keeps_rounded_panel_corners_in_compact_layouts(self):
        for width, preview in ((640, False), (1037, False), (1440, False), (1440, True)):
            with self.subTest(width=width, preview=preview):
                page = self.navigation_page(width, 460, dark=True, seasonal=True)
                if preview:
                    page.evaluate("document.body.classList.add('view-mobile', 'view-mobile-preview')")
                nav = page.get_by_role('navigation', name='Main navigation')
                radius = 'el => parseFloat(getComputedStyle(el).borderTopLeftRadius)'
                if width == 1440 and not preview:
                    self.assertGreaterEqual(nav.evaluate(radius), nav.bounding_box()['height'] / 2)
                    continue
                self.assertLess(nav.evaluate(radius), nav.bounding_box()['height'] / 2)
                self.assertTrue(page.locator('#navbarNav').get_by_role('link', name='Reports').is_visible())
                self.assertEqual(page.locator('#navbarNav').evaluate('el => el.getAnimations().length'), 0)

    def test_account_menu_scrolls_to_logout_on_short_viewports(self):
        page = self.navigation_page(320, 280, dark=True, seasonal=True, font_size=20)
        avatar = page.locator('#nav-avatar-trigger')
        avatar.focus()
        page.keyboard.press('Enter')
        menu = page.locator('#nav-avatar-menu')
        page.keyboard.press('Tab')
        self.assertTrue(menu.get_by_role('link', name='Settings').evaluate('el => el === document.activeElement'))
        page.keyboard.press('Tab')
        logout = menu.get_by_role('button', name='Log Out')
        self.assertTrue(logout.evaluate('el => el === document.activeElement'))
        self.assertEqual(page.evaluate('scrollY'), 0)
        self.assertGreater(menu.evaluate('el => el.scrollTop'), 0)
        box = logout.bounding_box()
        self.assertLessEqual(box['y'] + box['height'], page.locator('#navbarNav').bounding_box()['y'])
        page.keyboard.press('Escape')
        self.assertTrue(avatar.evaluate('el => el === document.activeElement'))
        self.assertEqual(avatar.get_attribute('aria-expanded'), 'false')
        self.assertEqual(menu.get_by_role('button', name='Log Out').count(), 0)

    def test_navigation_fits_at_tablet_and_desktop_widths(self):
        for width, font_size in ((768, 20), (992, 16), (1200, 20), (1259, 16), (1300, 16), (1300, 20), (1440, 20)):
            with self.subTest(width=width, font_size=font_size):
                page = self.navigation_page(width, font_size=font_size)
                pages = page.locator('#navbarNav')
                notifications = pages.get_by_role('link', name='Notifications')
                count = notifications.locator('[data-notification-count]')
                self.assertEqual(count.inner_text(), '128')
                self.assertTrue(count.is_visible())
                label = notifications.locator('.nav-label')
                self.assertEqual(label.evaluate('el => getComputedStyle(el).opacity'), '0' if width < 1300 else '1')
                links = [link.bounding_box() for link in pages.get_by_role('link').all()]
                self.assertEqual(len(links), 6)
                self.assertAlmostEqual(max(box['y'] for box in links), min(box['y'] for box in links), delta=1)
                brand = page.locator('.navbar-brand').bounding_box()
                controls = page.locator('.rh-primary-nav__controls').bounding_box()
                for left, right in itertools.pairwise([brand, *links, controls]):
                    self.assertLessEqual(left['x'] + left['width'], right['x'] + 1)
                self.assertLessEqual(controls['x'] + controls['width'], width)

    def test_short_landscape_navigation_reaches_every_link_without_scrolling(self):
        for width, height, seasonal in ((820, 260, False), (640, 280, True)):
            with self.subTest(width=width, height=height, seasonal=seasonal):
                page = self.navigation_page(width, height, dark=True, seasonal=seasonal)
                page.locator('#nav-avatar-trigger').focus()
                for name in ('Dashboard', 'PPT', 'SQR', 'Management', 'Reports', 'Notifications'):
                    page.keyboard.press('Tab')
                    link = page.locator('#navbarNav').get_by_role('link', name=name)
                    self.assertTrue(link.evaluate('el => document.activeElement === el'), name)
                    box = link.bounding_box()
                    self.assertGreaterEqual(box['y'], 0)
                    self.assertLessEqual(box['y'] + box['height'], height)
                self.assertEqual(page.evaluate('scrollY'), 0)

    def test_notification_filters_and_populated_rows_fit_in_both_themes(self):
        from django.utils import timezone

        from hub.models import Account, Notification, Request

        ticket = Request(pk=1, account=Account(name='Regional Services ' + 'A' * 65), reference_code='REQ-00421')
        mention = Notification(pk=1, related_request=ticket, event_type=Notification.EventType.MENTION,
                               created_at=timezone.now(), message='Please review the revised proposal.')
        notice = Notification(pk=2, is_read=True, created_at=timezone.now(), message='Maintenance complete')
        fixture = self.context()
        fixture.update(current_filter='all', unread_count=1, total_count=2, csrf_token='fixture',
                       grouped_notifications={'Today': [mention], 'Older': [notice]})
        user = fixture['user']
        user.christmas_default_overridden = True
        user.banner_gradient = 'forest'
        user.pref_large_text = user.pref_reduce_effects = user.pref_reduce_motion = True
        for width, dark in itertools.product((320, 768, 1280), (False, True)):
            with self.subTest(width=width, dark=dark):
                page = self.page(width, template='hub/notifications.html', dark=dark, fixture=fixture, mobile=width < 1000)
                status = page.get_by_role('group', name='Read status')
                self.assertEqual(status.get_by_role('link', name='All 2').get_attribute('aria-current'), 'true')
                categories = page.get_by_role('group', name='Category')
                self.assertTrue(categories.evaluate('el => el.scrollWidth <= el.clientWidth'))
                self.assertIn('filter=all', categories.get_by_role('link', name='Mentions').get_attribute('href'))
                self.assertEqual(categories.locator('[aria-current]').inner_text().strip(), 'All types')
                self.assertIn(notice.message, page.locator('#notif-2').inner_text())
                self.assertEqual(page.locator('#notif-2 a').count(), 0)
                for row in page.locator('.nq-item').all():
                    self.assertTrue(row.evaluate('''el => {
                        const boxes = [...el.querySelectorAll('.nq-item__account, .nq-item__type, .nq-item__meta, time, a, button')]
                            .map(node => node.getBoundingClientRect());
                        return el.scrollWidth <= el.clientWidth && boxes.every((a, i) => boxes.slice(i + 1).every(b =>
                            a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top));
                    }'''))

    def test_shared_pages_fit_phone_and_tablet_in_both_themes(self):
        for template in ('hub/management.html', 'hub/report.html', 'hub/notifications.html',
                         'accounts/profile_form.html', 'accounts/login.html'):
            for width, dark in ((320, False), (600, True), (768, False), (1280, True)):
                with self.subTest(template=template, width=width, dark=dark):
                    page = self.page(width, template=template, dark=dark)
                    self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), width)
                    folder = os.environ.get('MOBILE_SCREENSHOT_DIR')
                    if folder and width == 600:
                        page.screenshot(path=str(Path(folder) / (Path(template).stem + '-600.png')))

    def test_phone_dialog_fits_landscape_and_scrolls(self):
        page = self.page(600, 360)
        page.locator('main').evaluate("""el => el.innerHTML = '<div class="modal show" style="display:block">' +
            '<div class="modal-dialog"><div class="modal-content"><div class="modal-header">Title</div>' +
            '<div class="modal-body"><div style="height:1000px">Content</div></div>' +
            '<div class="modal-footer"><button class="btn btn-primary">Save</button></div></div></div></div>'""")
        box = page.locator('.modal-content').bounding_box()
        self.assertLessEqual(box['height'], 344)
        body = page.locator('.modal-body')
        body.evaluate('el => el.scrollTop = 80')
        self.assertGreater(body.evaluate('el => el.scrollTop'), 0)

    def test_phone_ambient_is_static_without_compositor_hints(self):
        for dark in (False, True):
            page = self.page(dark=dark)
            page.evaluate("document.body.insertAdjacentHTML('beforeend', '<div class=\"ambient-mesh\"><span class=\"ambient-mesh__orb ambient-mesh__orb--1\"></span></div>')")
            orb = page.locator('.ambient-mesh__orb')
            self.assertEqual(orb.evaluate('el => getComputedStyle(el).animationName'), 'none')
            self.assertEqual(orb.evaluate('el => getComputedStyle(el).willChange'), 'auto')

    def test_phone_login_does_not_subscribe_to_tilt_animation(self):
        page = self.page()
        page.evaluate("""() => {
            document.body.classList.add('page-login');
            document.querySelector('main').innerHTML = '<div class="login-card"><div class="login-card__lens"></div></div>';
            window.DeviceOrientationEvent = window.DeviceOrientationEvent || function () {};
            window.tiltSubscriptions = 0;
            const original = window.addEventListener.bind(window);
            window.addEventListener = (type, ...args) => {
                if (type === 'deviceorientation') window.tiltSubscriptions++;
                return original(type, ...args);
            };
        }""")
        page.evaluate((settings.BASE_DIR / 'static' / 'js' / 'liquid-glass.js').read_text(encoding='utf-8'))
        self.assertEqual(page.evaluate('window.tiltSubscriptions'), 0)

    def test_desktop_and_reduced_motion_remain_supported(self):
        page = self.page(1280)
        page.evaluate("document.body.insertAdjacentHTML('beforeend', '<div class=\"ambient-mesh\"><span class=\"ambient-mesh__orb ambient-mesh__orb--1\"></span></div>')")
        orb = page.locator('.ambient-mesh__orb')
        self.assertNotEqual(orb.evaluate('el => getComputedStyle(el).animationName'), 'none')
        page.emulate_media(reduced_motion='reduce')
        self.assertEqual(orb.evaluate('el => getComputedStyle(el).animationName'), 'none')
        self.assertEqual(orb.evaluate('el => getComputedStyle(el).willChange'), 'auto')

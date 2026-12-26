"""Exercise the request picker without a server or live SQR data."""

import json
import unittest
from pathlib import Path

from playwright.sync_api import sync_playwright


class RequestServiceBrowserTests(unittest.TestCase):
    def setUp(self):
        driver = sync_playwright().start()
        self.addCleanup(driver.stop)
        browser = driver.chromium.launch()
        self.addCleanup(browser.close)
        self.page = browser.new_page()
        self.page.route('https://example.test/', lambda route: route.fulfill(body='<html></html>', content_type='text/html'))
        self.page.goto('https://example.test/')
        self.page.set_default_timeout(3000)

    def load_picker(self, options, *, from_overview=False):
        action = ''
        if from_overview:
            dialog = Path(__file__).resolve().parents[2] / 'templates/hub/request_service_dialog.html'
            action = '<button data-service-open>Link to Existing SQR</button><textarea></textarea>' + dialog.read_text('utf8')
        self.page.set_content(f"""
            {action}
            <details {'' if from_overview else 'open'}><summary>Request Details</summary>
            <form class="rmf-service" data-original="" data-account="Harbor" data-tracker="https://example.test/sqr/">
              <input role="combobox"><input type="hidden" name="service_choice">
              <button type="button">Clear</button><input type="hidden" name="service_confirmation">
              {'<button type="button" data-service-open>Change link</button>' if from_overview else ''}
              <script type="application/json" id="service-data">{json.dumps(options)}</script>
              <div id="service-links"></div><div id="service-status"></div><div id="service-options"></div>
            </form></details>
        """)
        self.page.add_script_tag(path=Path(__file__).resolve().parents[2] / 'static/js/request-service.js')
        self.field = self.page.get_by_role('combobox')
        if not from_overview:
            self.field.focus()

    def test_dialog_search_and_confirmation_preserve_edits(self):
        self.load_picker([], from_overview=True)
        self.page.locator('textarea').fill('Unsaved request notes')
        related = dict(pk=7, name='Metro', reference_code='SQR-7', customer='Harbor', same_account=True, related=True)
        other = dict(pk=8, name='Fiber', reference_code='SQR-8', customer='Atlas', same_account=False, related=False)
        self.page.route('**/?service_search=*', lambda route: route.fulfill(json={
            'options': [other] if route.request.url.endswith('Atlas') else [related],
        }))
        self.page.get_by_text('Link to Existing SQR').first.click()
        dialog = self.page.get_by_role('dialog')
        dialog.get_by_text('Metro').click()
        self.assertEqual(self.field.input_value(), 'Metro')
        self.page.get_by_text('Change link').click()
        dialog.get_by_role('searchbox').fill('Atlas')
        dialog.get_by_role('button', name='SQR-8').click()
        dialog.get_by_text('Back to results').click()
        self.assertEqual(self.field.input_value(), 'Metro')
        dialog.get_by_role('button', name='SQR-8').click()
        dialog.get_by_text('Use as reference only').click()
        self.assertEqual(self.field.input_value(), 'Fiber')
        self.assertEqual(self.page.locator('[name=service_choice]').input_value(), '8')
        confirmation = self.page.locator('[name=service_confirmation]')
        self.assertEqual(confirmation.input_value(), '8:Atlas')
        self.assertEqual(self.page.locator('textarea').input_value(), 'Unsaved request notes')
        self.page.get_by_text('Clear').click()
        self.assertEqual(confirmation.input_value(), '')

    def test_empty_account_stays_empty_while_typing(self):
        self.load_picker([])
        self.field.fill('test')
        self.assertIn('No SQRs available', self.page.locator('#service-status').inner_text())

    def test_partial_number_duplicate_titles_and_clear(self):
        self.load_picker([{'pk': i, 'name': 'Metro Ethernet', 'reference_code': f'SQR-2026-000{i}'}
                          for i in (1, 2)])
        rows = self.page.get_by_role('option')
        self.assertEqual(rows.count(), 2)
        self.field.fill('unknown')
        self.assertIn('No matches', self.page.locator('#service-status').inner_text())
        self.field.fill('met')
        self.assertEqual(rows.count(), 2)
        self.field.fill('sqr20260002')
        self.assertEqual(rows.count(), 1)
        self.field.press('ArrowDown')
        self.field.press('Enter')
        self.field.press('Escape')
        self.assertEqual(rows.count(), 0)
        self.assertEqual(self.field.input_value(), 'Metro Ethernet')
        self.assertEqual(self.page.get_by_role('link').inner_text(), 'SQR-2026-0002')
        self.page.get_by_role('button').click()
        self.assertEqual(self.field.input_value(), '')
        self.assertEqual(self.page.get_by_role('link').count(), 0)
        self.assertEqual(rows.count(), 2)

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

    def load_picker(self, options):
        self.page.set_content(f"""
            <form class="rmf-service" data-original="" data-tracker="https://example.test/sqr/">
              <input role="combobox"><input type="hidden" name="service_choice">
              <button type="button">Clear</button>
              <script type="application/json" id="service-data">{json.dumps(options)}</script>
              <div id="service-links"></div><div id="service-status"></div><div id="service-options"></div>
            </form>
        """)
        self.page.add_script_tag(path=Path(__file__).resolve().parents[2] / 'static/js/request-service.js')
        self.field = self.page.get_by_role('combobox')
        self.field.focus()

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

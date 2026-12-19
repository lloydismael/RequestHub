# Unreleased: Reports overview

## Improved

- **Operational** and **Activity Logs** use the Project Performance Tracking (PPT) overview layout. A shared toolbar keeps the view switcher and reporting period together. Switching views or choosing the navy **Export CSV** button preserves the selected months.
- **Operational** shows four cards: active requests, completed requests, unassigned requests and on-time rate. Three tiles group active requests by deadline. **Overdue** means due before today. **Due in 7 days** includes today through seven days ahead. **Other active** is the remainder, including requests without deadlines. Unassigned requests can belong to any group. The request trend and **Needs Attention** share the desktop row equally.
- **Activity Logs** shows total hours, billable hours, entries and accounts. Three tiles show billable hours, utilisation and non-billable hours. A dash with a screen-reader explanation replaces the percentage when there are no hours.
- **Bars** and **Table** now share each ranking panel. Keyboard users can switch views, open the full results with **Load more** after the first five rows and return to the same control. Tables have row and column headers and remain available in full without JavaScript.
- Activity rankings use descending total hours. The account chart now includes all accounts, not just the first ten. The server reuses existing aggregates to supply engagement, product and location tables.

## Fixes and maintenance

- Fixed the Operational report test that omitted **Other active**. It now expects zero when every active request is overdue or due soon. The report still renders in 12 queries.
- Expanded charts now open outside the page transition wrapper so mobile navigation no longer blocks **View chart values**. Returning to **Bars** resizes the chart without affecting the table preview.
- Updated the dashboard stylesheet and Reports script cache versions. Shared SQR styling and PPT remain unchanged. Updated the [README screenshot](../README.md) and [Reports guide](using-request-hub.md#dashboards-and-reports).
- Existing permissions, metric definitions, period filters, CSV format, PNG downloads, activity editing and pagination are unchanged. No migration or new dependency is required.

## Before and after

| View | Before | After |
| --- | --- | --- |
| Operational overview | [Five cards mixed deadlines with delivery metrics](../hub/changelog_assets/pending-reports-overview/operational-desktop-before.png) | [Four cards sit above three deadline groups](../hub/changelog_assets/pending-reports-overview/operational-desktop-after.png) |
| Phone layout, 375 px | [Five cards left an incomplete row](../hub/changelog_assets/pending-reports-overview/operational-phone-before.png) | [Four cards fill two rows above the deadline list](../hub/changelog_assets/pending-reports-overview/operational-phone-after.png) |
| Activity Logs in dark mode | [Five cards shared the overview](../hub/changelog_assets/pending-reports-overview/activity-dark-before.png) | [Four cards and a separate hours and utilisation summary](../hub/changelog_assets/pending-reports-overview/activity-dark-after.png) |
| Request rankings | [Charts and tables were separate](../hub/changelog_assets/pending-reports-overview/rankings-before.png) | [Switch between Bars and Table in one panel](../hub/changelog_assets/pending-reports-overview/rankings-after.png) |

## Verification and release handoff

- Passed 37 targeted Django and Chromium tests, including missing deadlines, zero hours, more than ten accounts, keyboard switching, full ranking dialogs, chart resizing and mobile chart values. Checked both views in the running application.
- In a separate disposable SQLite test with JSON containment emulated, an ordinary reader could not see the draft or retrieve its images. After test publication, the reader could open all four comparisons through **Notifications → Changelogs**, including deferred previews. Verified titles, descriptions, alternative text, image dimensions and the SHA-256 hashes of all eight downloaded PNGs.
- These Chromium captures use synthetic data. The [capture metadata](../hub/changelog_assets/pending-reports-overview/capture.json) records working-tree source fingerprints and image checksums. Before publishing, match each pair to the exact first-parent and release commit revisions. No live release was published.

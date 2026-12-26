# Unreleased: All Requests toolbar

## Search suggestions

- Updated the live-search test fixture for autocomplete. It previously failed during initialization; it now checks that Enter closes suggestions, keeps the free-text query in sort links and resets pagination. No production UI changed in this test fix.

- Admin and PM-ESG users can type two characters to see up to eight distinct suggestions from requests in their current tab and filters, across all pages. Use the arrow keys and Enter, click or tap to search all matching requests. Escape dismisses the list; Enter without a selection searches free text.
- Suggestions include accounts, references, requestors, account managers, engineers and backups, product categories, engagement types, statuses, priorities, description excerpts and available Teams topics. Exact matches rank above prefixes and other matches.
- The existing live search adds one optional query before pagination. Polling and saved URLs omit the suggestion flag. The themed combobox ignores stale responses and supports input composition. Updated the stylesheet version and [user guide](using-request-hub.md).
- 27 dashboard, query and Chromium tests passed using PostgreSQL and test-only static storage and password hashing. Browser tests used the rendered template with simulated live responses. With 505 synthetic matches, median endpoint time across three trials was 1.38 seconds without suggestions and 1.55 seconds with suggestions.
- [Before](../hub/changelog_assets/pending-dashboard-autocomplete/before.png) and [after](../hub/changelog_assets/pending-dashboard-autocomplete/after.png) show the same synthetic search in Chromium. All 19 release and Notifications checks passed, including draft restrictions, published reader visibility and access to both images in the test database. No live entry was published.
- Recovery manifests bind the [v62.4 request overview](../hub/changelog_assets/pending-req-service-overview/manifest.json) and [v62.5 Dashboard and account SQR picker](../hub/changelog_assets/pending-dashboard-autocomplete/manifest.json) to their original commits and first parents. Release sync reports whether repaired entries appear in Notifications without overriding publication holds.
- Offline Chromium now captures Dashboard search, the request overview and account SQR choices using synthetic data. Regression tests cover historical captures and signed-in access to the inline and lazy-loaded comparisons, including all six original images.

## Improved

- The admin Dashboard now uses an outlined inbox icon, a divider between search and its live count, a solid blue **New Request** button, and simpler filter and CSV controls. In dark mode the secondary controls sit directly on the dashboard card, without a separate toolbar panel.
- Keyboard focus and active filters remain distinct. The desktop search and action positions, mobile wrapping, metric cards, permissions and request actions are unchanged.

## Maintenance and evidence

- Updated the dashboard stylesheet version and added a Chromium regression for narrow screens, long counts, dark surfaces and keyboard focus. Two browser tests passed. Nine dashboard and three Notifications tests passed on disposable SQLite with session-only working-day and JSON-containment adapters, omitting the PostgreSQL-only index. This was not a native PostgreSQL run.
- The session contains matched light and dark Chromium captures with synthetic data and the Slate account theme, before (baseline `2b4187547d41dab378f1bf85f13ca2af152a43fc`) and after (working tree). The dark pair was used in the Notifications test fixture to check draft restrictions and published reader access. No live entry was created.
- After commit, bind or recapture both pairs against the actual revisions using the [release workflow](cd-workflow-testing.md#release-changelog). Verify the published comparisons in **Notifications → Changelogs** as a signed-in reader.

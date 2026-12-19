# Unreleased: Engineer priority queue

## Improved

- Assigned Requests and Backup Requests now group High before Medium across pages. Active requests sort by earliest due date within each priority, with undated requests last. Completed requests show the newest records first within each group.
- Select a request to see its description, requestor, dates, working days and acknowledgement alongside the queue, or in a dialog on phones. Manage, Outlook and Teams use the selected request. Pending timers, update counts and edited indicators remain visible in the list.
- Report Request Graph keeps average acknowledgement time, resolution time and weekly volume. Ranked bars show each requestor’s assigned count and share directly, without relying on Chart.js.

## Fixed and maintenance

- Changing a status filter starts on page one. Empty results identify the filter and offer a useful next view. Rows show the stored due date used for overdue counts, including for deployments and certifications; the existing Due Soon exclusions are unchanged.
- The queue uses the same request sets for counts and results. Communication checks cover only the displayed page and reflect the current engineer’s Teams launch limit. Reports skip queue-only queries. Engineer-specific templates, styling and selection behavior replace the previous shared table and chart branches.
- Added ordering, pagination, empty-state, report scoping and keyboard/mobile selection regressions. Ten focused Django/Chromium tests and four JavaScript tests passed. Django tests used disposable SQLite without migrations or the PostgreSQL-only NULLS LAST index, not native PostgreSQL.

## Evidence

- Matched synthetic Chromium captures for Assigned, Backup and Report are retained with the session (`before-<tab>.png`, `after-<tab>.png`). Baseline: `7d718655c59da948d844de6773c7a840d84f332c`; after: working tree. The offline report baseline shows the previous chart fallback because the CDN was blocked. All three tabs also loaded on the local application.
- Each pair was checked in a disposable Notifications → Changelogs feed: hidden as a draft, visible to an engineer when published. No live entry was written. After commit, bind or recapture against the exact revisions using the [release workflow](cd-workflow-testing.md#release-changelog) and confirm the published comparisons in Notifications.

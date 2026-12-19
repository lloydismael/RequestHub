# Unreleased: Notifications · Refined Glass

**Before:** Separate filters and notification cards took up space, and generated messages repeated account and request details. Switching categories could reset **All** to **Unread**. An empty category could imply the entire inbox was read.

**After:** Activity groups notifications by date in one frosted panel. Each request leads with the account name, followed by the category, time and relevant details. Unread items have a dot and a screen-reader label. Category links retain the read status, and empty results describe the filters in use.

| View | Change | Evidence |
| --- | --- | --- |
| Activity | Colored category icons, compact request details and aligned actions make the list easier to scan. | [Before](../hub/changelog_assets/pending-notifications-refined-glass/activity-before.webp) · [After](../hub/changelog_assets/pending-notifications-refined-glass/activity-after.webp) |
| Phone | Filters wrap and actions move below the message so they do not compete with timestamps. | [Before](../hub/changelog_assets/pending-notifications-refined-glass/phone-before.webp) · [After](../hub/changelog_assets/pending-notifications-refined-glass/phone-after.webp) |
| Changelogs | Release cards put the version, date, grouped changes and comparisons together without a second introduction. | [Before](../hub/changelog_assets/pending-notifications-refined-glass/changelogs-before.webp) · [After](../hub/changelog_assets/pending-notifications-refined-glass/changelogs-after.webp) |

The notification service and Activity now share the new-request message formatter. Activity uses the compact layout only for an exact match; custom messages and historical details remain intact. No stored messages or schema changed. Page styles moved out of the dashboard stylesheet, with refreshed cache keys and support for dark mode, account themes, keyboard focus and reduced effects. The [usage guide](./using-request-hub.md#notifications) explains filters and comparisons.

## Verification

- [Capture details and SHA-256 hashes](../hub/changelog_assets/pending-notifications-refined-glass/capture.json): matched Chromium captures of synthetic data before and after the working-tree changes, not historical release revisions. Desktop images are 1366 × 960 and phone images are 375 × 812.
- Checked three browser scenarios across 14 widths from 320 to 1366 px in light and dark modes. No horizontal overflow or overlapping row elements were detected. The populated browser regression also covers long names, read and requestless items, selected filters, large text and reduced effects and motion with the Forest theme.
- 17 focused checks passed, including message preservation, notification delivery and polling, browser layout, and release visibility. Database checks used disposable SQLite with model tables, no PostgreSQL expression indexes and test-only JSON containment support, not the PostgreSQL migration chain.
- Verified **Notifications → Changelogs** as a reader. The draft and its images were hidden. After publication in the test database, the first pair appeared inline and two more opened on demand. All six WebP responses matched the manifest hashes and used `no-store`. No live release was published.

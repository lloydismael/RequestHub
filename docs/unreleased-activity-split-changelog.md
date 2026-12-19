# Unreleased: Engineer Activity Logs — split view

**Before:** A ten-column table separated recent work from the reporting tab. On phones, reviewing hours and reaching edit or delete required scrolling across the table.

**After:** Recent work appears beside monthly hours and activity-type counts. The panels stack below entries on smaller screens. The month selector filters entries, totals and billing mix across all pages; charts retain the existing all-month reporting scope. Hours display two decimal places so quarter hours stay exact. **View all reports** opens the four full charts with their data tables.

Choose the pencil to review details, edit or delete an entry. The new and edit dialogs keep actions visible while fields scroll. Edit restores the saved billing type, validation focuses the error summary, and cancelling an edit returns to the selected month and page. Delete requires confirmation and uses the existing separate POST. There are no changes to permissions, server-side reporting, forms or storage.

| View | Before | After |
| --- | --- | --- |
| Desktop | [Table](../hub/changelog_assets/pending-activity-split/desktop-before.webp) | [Split view](../hub/changelog_assets/pending-activity-split/desktop-after.webp) |
| Phone | [Wide table](../hub/changelog_assets/pending-activity-split/phone-before.webp) | [Stacked entries](../hub/changelog_assets/pending-activity-split/phone-after.webp) |

## Verification

- [Capture manifest](../hub/changelog_assets/pending-activity-split/capture.json): matching offline Chromium renders of the pre-change and updated Django page, not published release revisions. Eight synthetic December entries total 24 hours (18 billable, 6 non-billable). A November entry supplies the second month. No live data was used.
- Ten focused tests passed, including new coverage for paginated totals, empty periods, responsive placement, full-report navigation and edit billing with cancelled deletion. The isolated SQLite run skipped migrations and omitted the PostgreSQL-only request ordering index.
- Browser checks at 320, 375, 844 (landscape) and 1440 pixels covered light and dark themes, reduced motion, all four chart mounts, month navigation, request prefill, validation focus, edit, cancellation and Escape. No horizontal page overflow. Separate Django client checks exercised creation, invalid submission, update and deletion.
- Both screenshot pairs were checked in **Notifications → Changelogs** using disposable manual entries. Drafts were hidden from the engineer; test publication displayed the summaries, comparison text and both image links. Transactions were rolled back. Nothing was published to a shared environment.

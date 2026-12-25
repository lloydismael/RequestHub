# Unreleased: Reference Service Name in Request Details

**Before:** The Account row had no service lookup. [Before screenshot](../hub/changelog_assets/pending-service-reference/before.png)

**After:** Editors can search beside Account, select a visible SQR Service Description or save a new reusable name. A recent SQR number distinguishes matches. The optional field stacks below Account on narrow screens. [After screenshot](../hub/changelog_assets/pending-service-reference/after.png) · [User guide](using-request-hub.md#reference-service-name)

Migration `hub.0075` adds a blank request snapshot and a shared list for newly entered names. Existing SQR descriptions are not imported into the shared list. Matching ignores case and surrounding spaces. Request updates record changes without creating or modifying quotations, changing links or synchronizing later renames.

## Recovery and PR checks

**Before:** The new catalog was unclassified, blocking backup and restore. The launch test bypassed local configuration. The previous Pillow exception applied only to one PR and its merge.

**After:** Backups include reusable names and each request's independent reference. Older backups default missing references to blank and are rejected if restoring would erase a populated catalog. The launch test uses synthetic local settings. The [VS Code preflight and CI checks](ci-workflow-testing.md#before-opening-a-pr) catch missing model policies and launch regressions early. The strict dependency audit reports findings separately from tooling failures. CI and production evidence no longer accept per-PR exceptions.

**Regression evidence:** The affected Django modules passed on disposable PostgreSQL after collecting static files. Notifications → Changelogs hid the draft and served both pictured files byte-for-byte with `no-store` after test publication. Audit and release tests reject incomplete or waived results. The live advisory check still blocks Pillow 13.0.0 (CVE-2026-137940); no patch was listed. No production release was made.

**Verification:** 14 focused Django tests passed, including editor permissions, reuse, clearing, snapshot persistence and unchanged page query counts. Chromium captures use synthetic data and the previous and current management templates. Checked keyboard selection, pointer creation and 375 px layout. In disposable SQLite with expression indexes disabled and a test-only JSON containment adapter, Notifications → Changelogs hid the draft and showed the test publication. Both images matched the saved files and returned `no-store`. No live release was published.

# Unreleased: Reference Service Name in Request Details

**Before:** The Account row had no service lookup. [Before screenshot](../hub/changelog_assets/pending-service-reference/before.png)

**After:** Editors can search beside Account, select a visible SQR Service Description or save a new reusable name. A recent SQR number distinguishes matches. The optional field stacks below Account on narrow screens. [After screenshot](../hub/changelog_assets/pending-service-reference/after.png) · [User guide](using-request-hub.md#reference-service-name)

Migration `hub.0075` adds a blank request snapshot and a shared list for newly entered names. Existing SQR descriptions are not imported into the shared list. Matching ignores case and surrounding spaces. Request updates record changes without creating or modifying quotations, changing links or synchronizing later renames.

## Recovery and PR checks

**Before:** The new catalog was unclassified, blocking backup and restore. The launch test bypassed local configuration. The previous Pillow exception applied only to one PR and its merge.

**After:** Backups include reusable names and each request's independent reference. Older backups default missing references to blank and are rejected if restoring would erase a populated catalog. The launch test uses synthetic local settings. The [VS Code preflight and CI checks](ci-workflow-testing.md#before-opening-a-pr) catch missing model policies and launch regressions early. The strict dependency audit reports findings separately from tooling failures. CI and production evidence no longer accept per-PR exceptions.

**Regression evidence:** The affected Django modules passed on disposable PostgreSQL after collecting static files. Notifications → Changelogs hid the draft and served both pictured files byte-for-byte with `no-store` after test publication. Audit and release tests reject incomplete or waived results. The original audit blocked Pillow 13.0.0 (CVE-2026-137940); no patch was listed. No production release was made.

**Verification:** 14 focused Django tests passed, including editor permissions, reuse, clearing, snapshot persistence and unchanged page query counts. Chromium captures use synthetic data and the previous and current management templates. Checked keyboard selection, pointer creation and 375 px layout. In disposable SQLite with expression indexes disabled and a test-only JSON containment adapter, Notifications → Changelogs hid the draft and showed the test publication. Both images matched the saved files and returned `no-store`. No live release was published.

## Image processing and dependency warnings

**Before:** Every PR rechecked the same affected Pillow lock. New advisories could first become visible at merge time. The seasonal sign-in capture could time out before the first software-rendered desktop frame stabilized.

**Verification:** The strict audit found no known vulnerabilities. All 201 affected tests passed on fresh PostgreSQL, including profile cleanup with existing media and Notifications draft/published visibility. Both 702×420 service screenshots decoded with distinct pixels. Release and browser tests passed across targeted runs after allowing up to 60 seconds for the seasonal component. CI also tests PNG, JPEG and WebP inside the built image before scanning it.

**After:** Runtime and evidence locks use imagesize for header checks. ImageMagick decodes uploads, normalizes avatars, renders offline maps and checks release screenshots. The container and Ubuntu runners install native dependencies; local setup now lists codecs and fonts. `accounts.0039` and `hub.0076` preserve storage paths and existing files while moving image checks to explicit validation. Tests use native fixtures and check decoded pixels, quarantine order and invalid inputs. A separate daily/manual Actions check reports dependency failures without granting release approval.

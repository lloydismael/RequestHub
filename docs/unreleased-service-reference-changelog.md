# Unreleased: Reference Service Name on REQ management

## Link an existing SQR from Request Details

Authorized editors can use **Link to Existing SQR** or **Change link** without leaving Request Details. The dialog lists assigned SQRs first and searches visible records by number, service or customer. The server rechecks access, title and cross-customer confirmation before saving one reference. Assignments and customers remain unchanged. Creation stays on the SQR page. Updated the guide, versioned request assets, Django permission and save tests, and Chromium dialog coverage.

[Before and after evidence](../hub/changelog_assets/pending-req-sqr-inline/comparison.json)

## Select one account SQR

Focusing the field opens inline suggestions. Partial SQR numbers match with or without hyphens, and an empty account stays distinct from an unmatched search. Narrow results stack the number below the name. The selected number appears directly below the input and in the saved overview for authorized viewers. Versioned CSS and JavaScript refresh stale picker assets. Browser checks cover filtering, keyboard selection and empty states; Django coverage checks saved number visibility.

[Before](../hub/changelog_assets/pending-req-sqr-picker/before.png), duplicate titles linked every match and the picker offered custom names. [After](../hub/changelog_assets/pending-req-sqr-picker/after.png), an inline list replaces the dropdown and helper text. Search by number or title, then select one row or clear the field. The server checks account, access and title before replacing links. Unchanged legacy references remain intact; changing accounts clears the old link.

The [user guide](using-request-hub.md#reference-service-name) and regression tests cover selection, duplicate titles, invalid choices, clearing and reassignment. [Pending release comparison](../hub/changelog_assets/pending-req-sqr-picker/comparison.json) uses synthetic Chromium captures for Notifications.

## Earlier: Show the saved name without editing

[Before](../hub/changelog_assets/pending-req-service-overview/before.png), viewing the name required opening the fields. [After](../hub/changelog_assets/pending-req-service-overview/after.png), Request Details shows it above Description, or **Not set** when empty. Editing and SQR lookup are unchanged. The user guide and regression tests cover this display for editors and read-only viewers. Verified with synthetic Chromium captures, a 375 px viewport, and Notifications feed visibility tests.

## Earlier service lookup changes

**Before:** The previous **Request Details** lookup suggested a reusable service name and its recent SQR. [Historical lookup](../hub/changelog_assets/pending-release-189/fb02f11-before.png)

**After:** In **Manage Request → Edit details**, editors can search beside Account by SQR project title (`project_title`). Each nonblank title appears once for the current account, limited to quotations the editor can view. Selecting a title saves its text and links the request to every matching SQR ID at selection time. Later renames do not rewrite the saved text or refresh the selection.

The field is optional. Create a name for this REQ only, or clear the field and save to remove its service links. These actions never write to SQRs or the shared name list. [After screenshot](../hub/changelog_assets/pending-req-service-links/after.png) · [User guide](using-request-hub.md#reference-service-name)

## Release compatibility

The changelog uses the file fields from migration 0076 so Django can validate and build without Pillow. Service previews now build same-origin tracker URLs with separate `focus` and `q` parameters, preserving punctuation in SQR references.

The [release comparisons](../hub/changelog_assets/pending-release-189/manifest.json) use historical form fragments and scripts with synthetic data. They show [two linked SQRs](../hub/changelog_assets/pending-release-189/fb02f11-after.png) and the second link’s actual URL [before](../hub/changelog_assets/pending-release-189/bd38200-before.png) and [after](../hub/changelog_assets/pending-release-189/bd38200-after.png) encoding. The URL line is a diagnostic, not part of the form.

## Migration and recovery

Migration `hub.0077_request_service_sources` adds a unique request–SQR pair for each selected source. It reuses `Request.reference_service_name` without inferring links from existing names. Backups include the source pairs. Recovery accepts older backups without that table only when restoring them would not discard existing source links.

## Verification

Twelve isolated Django tests passed, covering account and access filtering, grouped titles, saved links and text after renames, explicit reselection, account reassignment, REQ-only creation, clearing, query budgets, source restoration and legacy backup compatibility. Migration 0077 was exercised separately on SQLite. Chromium verified save and reload, tracker navigation, REQ-only creation and clearing at mobile width using synthetic records and a test-only SQLite rounding adapter.

Chromium captures show the working-tree manager template with synthetic data, not historical release builds. Keyboard selection of **Network rollout** displayed links to both SQR-101 and SQR-102. Creating a REQ-only name removed those links. The options fit a 375 px viewport without horizontal scrolling.

Three isolated Notifications checks passed, including a comparison using these screenshots. **Notifications → Changelogs** hid the draft and denied readers both images. After test publication, the comparison appeared and both images matched the saved files byte-for-byte with `no-store`. The in-memory SQLite run disabled expression indexes and used a test-only JSON containment adapter. No live release was published.

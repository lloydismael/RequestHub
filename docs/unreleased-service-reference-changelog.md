# Unreleased: Reference Service Name on REQ management

## Live Reference Service Name from the primary linked SQR

The REQ **Reference Service Name** now projects the primary linked SQR?s **Service description** (`SqrSubmission.project_title`). The overview shows the live name, a clickable SQR chip, and **Live from SQR**; renaming the SQR updates the REQ automatically. While linked, the name is read-only. Editors use **Change linked SQR** or **Unlink**; legacy custom names remain editable only when no SQR is linked.

`RequestServiceSource.is_primary` and migration `hub.0078_requestservicesource_is_primary` add one primary source per request and mark the first existing source as primary. Secondary links remain visible under **Also linked**. An empty SQR title shows **Not set** with **SQR Service description is empty**. A deleted or inaccessible primary falls back to the saved name; users with SQR access see **Source SQR unavailable**, while users without SQR visibility see only the saved name. Changing accounts clears the reference. No links are inferred from existing names.

Recovery accepts older backups missing `is_primary` and restores it as `False`; the resolver falls back to the first source row. Updated the user guide, design spec, Django service/recovery tests, and Chromium linked-state coverage.

## Link an existing SQR from Request Details

Authorized editors can use **Link to Existing SQR** or **Change linked SQR** without leaving Request Details. The dialog lists assigned SQRs first and searches visible records by number, service or customer. The server rechecks access, title and cross-customer confirmation before saving one reference. Assignments and customers remain unchanged. Creation stays on the SQR page. Updated the guide, versioned request assets, Django permission and save tests, and Chromium dialog coverage.

[Before and after evidence](../hub/changelog_assets/pending-req-sqr-inline/comparison.json)

## Select one account SQR

Focusing the field opens inline suggestions. Partial SQR numbers match with or without hyphens, and an empty account stays distinct from an unmatched search. Narrow results stack the number below the name. The selected number appears directly below the input and in the overview for authorized viewers. Versioned CSS and JavaScript refresh stale picker assets. Browser checks cover filtering, keyboard selection and empty states; Django coverage checks saved number visibility.

[Before](../hub/changelog_assets/pending-req-sqr-picker/before.png), duplicate titles linked every match and the picker offered custom names. [After](../hub/changelog_assets/pending-req-sqr-picker/after.png), an inline list replaces the dropdown and helper text. Search by number or title, then select one row or clear the field. The server checks account, access and title before replacing links. Unchanged legacy references remain intact; changing accounts clears the old link.

The [user guide](using-request-hub.md#reference-service-name) and regression tests cover selection, duplicate titles, invalid choices, clearing and reassignment. The pending picker comparison is a documentation fragment; Notifications uses the packaged `v62.5` manifest.

## Earlier: Show the saved name without editing (superseded by live projection)

[Before](../hub/changelog_assets/pending-req-service-overview/before.png), viewing the name required opening the fields. [After](../hub/changelog_assets/pending-req-service-overview/after.png), Request Details shows it above Description, or **Not set** when empty. Editing and SQR lookup are unchanged. The user guide and regression tests cover this display for editors and read-only viewers. Verified with synthetic Chromium captures, a 375 px viewport, and Notifications feed visibility tests.

## Earlier service lookup changes

**Before:** The previous **Request Details** lookup suggested a reusable service name and its recent SQR. [Historical lookup](../hub/changelog_assets/pending-release-189/fb02f11-before.png)

**After:** In **Manage Request → Edit details**, editors can search beside Account by SQR project title (`project_title`). Each nonblank title appears once for the current account, limited to quotations the editor can view. Selecting a title saves its text and links the request to every matching SQR ID at selection time. Later renames do not rewrite the saved text or refresh the selection; this historical behavior is superseded for the primary linked SQR by live projection.

The field is optional. For legacy or unlinked records, create a name for this REQ only, or clear the field and save to remove its service links. These actions never write to SQRs or the shared name list. [After screenshot](../hub/changelog_assets/pending-req-service-links/after.png) · [User guide](using-request-hub.md#reference-service-name)

## Release compatibility

The changelog uses the file fields from migration 0076 so Django can validate and build without Pillow. Service previews now build same-origin tracker URLs with separate `focus` and `q` parameters, preserving punctuation in SQR references.

The [release comparisons](../hub/changelog_assets/pending-release-189/manifest.json) use historical form fragments and scripts with synthetic data. They show [two linked SQRs](../hub/changelog_assets/pending-release-189/fb02f11-after.png) and the second link’s actual URL [before](../hub/changelog_assets/pending-release-189/bd38200-before.png) and [after](../hub/changelog_assets/pending-release-189/bd38200-after.png) encoding. The URL line is a diagnostic, not part of the form.

## Migration and recovery

Migration `hub.0077_request_service_sources` adds a unique request–SQR pair for each selected source. It reuses `Request.reference_service_name` without inferring links from existing names. Backups include the source pairs. Recovery accepts older backups without that table only when restoring them would not discard existing source links.

## Verification

Option A verification: `manage.py check` passed; `makemigrations --check --dry-run` reported no changes. `hub.test_multiple_sqrs.RequestServiceTests` and `accounts.test_recovery.RecoveryCenterTests` passed (43 tests), covering live rename, empty title, deleted and inaccessible sources, hidden-primary locking, read-only viewers, secondary links, account change, primary replacement, unlink, and old-backup recovery. `tests.browser.test_request_service_browser` passed (5 tests), including linked read-only state, source chip retention, unlink, and replacement. Earlier service, query-budget, and recovery suites also passed.

The pending `comparison.json` files are documentation fragments, not release manifests; Notifications uses packaged manifests such as `v62.5`. No live release was published.

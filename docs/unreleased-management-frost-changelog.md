# Unreleased: Management · Frost

**Before:** Wide directory tables required horizontal scrolling on phones. Form settings, release editing and monitoring mixed the main controls with long descriptions.

**After:** All six Management tabs use compact controls and light and dark panels. On narrow screens, directory records stack with field labels instead of hiding columns. Admin permissions, saved data and publication requirements are unchanged.

| Tab | Change | Evidence |
| --- | --- | --- |
| Users | Avatars, role labels, search count and compact row actions. | [Before](../hub/changelog_assets/pending-management-frost/users-before.webp) · [After](../hub/changelog_assets/pending-management-frost/users-after.webp) |
| Accounts | Inline edits, separate creation dates and a **New account** shortcut to the existing input. | [Before](../hub/changelog_assets/pending-management-frost/accounts-before.webp) · [After](../hub/changelog_assets/pending-management-frost/accounts-after.webp) |
| Sign-In Logs | Four summary counts, status filters and labeled session details with live elapsed time. | [Before](../hub/changelog_assets/pending-management-frost/activity-before.webp) · [After](../hub/changelog_assets/pending-management-frost/activity-after.webp) |
| Forms | Form selector, eligibility checklists, live counts, grouped Account Managers and compact save status. See the [updated guide](form-editor.md). | [Before](../hub/changelog_assets/pending-management-frost/forms-before.webp) · [After](../hub/changelog_assets/pending-management-frost/forms-after.webp) |
| Changelogs | Search the timeline by title, version or publication status before pagination. Compare on demand; create and edit in a dialog with a full-page fallback. | [Before](../hub/changelog_assets/pending-management-frost/changelogs-before.webp) · [After](../hub/changelog_assets/pending-management-frost/changelogs-after.webp) |
| Monitoring | Four health tiles, charts and expandable readings retain sample times, error states, pause and refresh. | [Before](../hub/changelog_assets/pending-management-frost/monitoring-before.webp) · [After](../hub/changelog_assets/pending-management-frost/monitoring-after.webp) |

## Verification

- [Capture details and SHA-256 hashes](../hub/changelog_assets/pending-management-frost/capture.json): matched Chromium screenshots of the pre-change templates and working tree, with synthetic records and simulated monitoring responses. These are not live metrics or exact release revisions.
- Checked all six tabs at 320, 375, 768, 961, 1024, 1181 and 1366 px. Regression coverage includes mobile field visibility, new-account focus, people selection, release filtering, comparison loading, editor focus and monitoring refresh behavior.
- Verified **Notifications → Changelogs** in a disposable Django database. A reader could not see drafts or retrieve their images. After test publication each entry linked to both original WebP files, served byte-for-byte with `no-store`. Local checks used SQLite with a test-only JSON containment adapter, not native PostgreSQL. No live release was published.

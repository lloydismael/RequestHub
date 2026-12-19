# Unreleased: Manage Request · Action First

**Before:** The progress tracker came before the next action. Managers had to find the assignment field and update composer separately. On phones, the owner's acknowledgement button could fall below the navigation bar.

**After:** The header distinguishes request status, workflow stage and due date. The banner puts the next step, owner and backup above the five stages. Select a stage for its meaning, or open History for recorded events. The layout adapts to light, dark and account themes.

- **Managers:** Follow up focuses the existing composer and mentions an eligible owner when the draft is empty. Reassign expands the form and focuses the assignment field. Neither shortcut submits anything.
- **Primary owners:** Acknowledge request uses the existing assignment revision and mail draft workflow. Send the email from the draft. Read-only viewers have no banner actions.
- **Activity logging:** Previously, adding a log required expanding the panel. **Add Activity Logs** now stays in the header for engineers and admins with edit access, with the current request preselected. The button wraps below the title on narrow screens.
- **Everyone:** Review the description, request details and update count at a glance. Expand the full form or activity logs as needed. Invalid edits reopen the form. Existing permissions, status controls and notifications are unchanged. See the [user guide](using-request-hub.md).

## Visual evidence

Matched Chromium views of the working tree before and after this change using synthetic requests, not production records or historical release builds. Capture timestamps vary.

| View | Before | After |
| --- | --- | --- |
| Manager · dark desktop | [Before](../hub/changelog_assets/pending-request-action-first/manager-1366-before.webp) | [After](../hub/changelog_assets/pending-request-action-first/manager-1366-after.webp) |
| Manager · light phone | [Before](../hub/changelog_assets/pending-request-action-first/manager-375-before.webp) | [After](../hub/changelog_assets/pending-request-action-first/manager-375-after.webp) |
| Owner · dark desktop | [Before](../hub/changelog_assets/pending-request-action-first/owner-1366-before.webp) | [After](../hub/changelog_assets/pending-request-action-first/owner-1366-after.webp) |
| Owner · light phone | [Before](../hub/changelog_assets/pending-request-action-first/owner-375-before.webp) | [After](../hub/changelog_assets/pending-request-action-first/owner-375-after.webp) |
| Collapsed activity header · desktop | [Before](../hub/changelog_assets/pending-request-action-first/quick-log-1366-before.webp) | [After](../hub/changelog_assets/pending-request-action-first/quick-log-1366-after.webp) |
| Collapsed activity header · phone | [Before](../hub/changelog_assets/pending-request-action-first/quick-log-375-before.webp) | [After](../hub/changelog_assets/pending-request-action-first/quick-log-375-after.webp) |

## Verification

- Extended the role regression test to check for a single request-specific shortcut in the summary. Verified collapsed and expanded states at 320, 375, 768, 992 and 1366 px, plus keyboard and pointer navigation from the collapsed header.
- Updated the release capture fixture with stage identifiers. Added Django coverage for manager shortcuts, owner and read-only controls, and validation errors. Ran the management lifecycle tests and dark-theme contrast check. The PostgreSQL row-lock test was skipped under SQLite.
- Checked both roles at 320, 375, 768, 1024 and 1366 px. Exercised disclosure, stage and shortcut behavior, including draft preservation, without submitting live data.
- Verified **Notifications → Changelogs** in a disposable SQLite database with a test-only JSON containment adapter and no expression indexes. Draft comparisons and images were hidden from readers. After test publication all six pairs linked to byte-identical, non-cacheable images. No live release was published.

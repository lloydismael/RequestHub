# Unreleased: All Requests toolbar

## Improved

- The admin Dashboard now uses an outlined inbox icon, a divider between search and its live count, a solid blue **New Request** button, and simpler filter and CSV controls. In dark mode the secondary controls sit directly on the dashboard card, without a separate toolbar panel.
- Keyboard focus and active filters remain distinct. The desktop search and action positions, mobile wrapping, metric cards, permissions and request actions are unchanged.

## Maintenance and evidence

- Updated the dashboard stylesheet version and added a Chromium regression for narrow screens, long counts, dark surfaces and keyboard focus. Two browser tests passed. Nine dashboard and three Notifications tests passed on disposable SQLite with session-only working-day and JSON-containment adapters, omitting the PostgreSQL-only index. This was not a native PostgreSQL run.
- The session contains matched light and dark Chromium captures with synthetic data and the Slate account theme, before (baseline `2b4187547d41dab378f1bf85f13ca2af152a43fc`) and after (working tree). The dark pair was used in the Notifications test fixture to check draft restrictions and published reader access. No live entry was created.
- After commit, bind or recapture both pairs against the actual revisions using the [release workflow](cd-workflow-testing.md#release-changelog). Verify the published comparisons in **Notifications → Changelogs** as a signed-in reader.

# Unreleased: Settings · Polished Glass

**Before:** The banner and profile details took separate rows. Large theme previews and vertically stacked preferences made the page longer, and the section buttons scrolled horizontally on phones.

**After:** A single landscape header combines account details with photo and theme shortcuts. Four equal-width buttons identify the active section to assistive technology and wrap into two rows on phones. The refreshed stylesheet uses a new cache key so existing browsers get the matching layout.

| Section | Change | Evidence |
| --- | --- | --- |
| Personal Info | Contact fields sit beside the photo and crop controls on desktop and stack on phones. The camera shortcut now works from the keyboard. | [Before](../hub/changelog_assets/pending-settings-polished-glass/info-before.webp) · [After](../hub/changelog_assets/pending-settings-polished-glass/info-after.webp) |
| Change Password | Password requirements appear next to the form and come from the configured validators. | [Before](../hub/changelog_assets/pending-settings-polished-glass/password-before.webp) · [After](../hub/changelog_assets/pending-settings-polished-glass/password-after.webp) |
| Themes | Compact color samples make palettes easier to compare. Preview status, Cancel and Apply Theme sit together. | [Before](../hub/changelog_assets/pending-settings-polished-glass/themes-before.webp) · [After](../hub/changelog_assets/pending-settings-polished-glass/themes-after.webp) |
| Personalization | Six responsive cards group account preferences and distinguish device-only layout controls. Administrator tools remain separate. | [Before](../hub/changelog_assets/pending-settings-polished-glass/settings-before.webp) · [After](../hub/changelog_assets/pending-settings-polished-glass/settings-after.webp) |

## Verification

- [Capture details and SHA-256 hashes](../hub/changelog_assets/pending-settings-polished-glass/capture.json): matched 1366 × 960 Chromium screenshots using a synthetic administrator, not live account data or exact release revisions.
- Checked all four sections at 320, 390, 680, 768, 900, 1024, 1180 and 1366 px in light mode and in dark mode with large text and reduced effects. No horizontal overflow. Also exercised avatar cropping, custom palette cancellation and preference discard.
- Added a 320 px browser regression test for keyboard activation, the active button and its associated panel, panel width and two-row navigation.
- 73 focused tests passed in disposable SQLite databases. The 72 non-migration checks used the model schema without PostgreSQL expression indexes and a test-only working-day function. The account migration test ran separately with the initial hub migration. This did not test the full PostgreSQL migration chain.
- Verified **Notifications → Changelogs** in a disposable database with test-only JSON containment support. Readers could not see the draft or its images. After test publication the first comparison appeared inline and the other three opened on demand. All eight WebP responses matched their recorded hashes and used `no-store`. No live release was published.

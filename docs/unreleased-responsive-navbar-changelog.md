# Unreleased: Responsive navigation

## Signature wordmark

The signed-in navbar replaces [semibold text](../hub/changelog_assets/pending-responsive-navbar/signature-before.png) with a [vertically centered serif wordmark](../hub/changelog_assets/pending-responsive-navbar/signature-after.png). Only R and H use blue italic Georgia. The other letters use Baskerville Old Face with a Georgia fallback. The dashboard link behavior is unchanged. Updated the stylesheet cache version.

Dashboard captures show the light surface. Checked both surface colors and verified vertical centering at 320, 375, 768 and 1300 px. In Notifications → Changelogs, a reader could not see the draft or fetch its images. Both PNGs matched byte-for-byte after test publication in disposable SQLite with a JSON containment adapter and PostgreSQL indexes omitted. No live release was published.

## Fixed

- Signed-in users can switch pages directly without opening a menu. At compact widths such as 1,259px, the navbar centers the permitted page icons between the Request Hub wordmark and the theme and account controls. Wide screens retain text labels from 81.25em (normally 1,300px).
- Below 768px and in Profile’s mobile preview, the same icons stay in a fixed bottom bar. The page can scroll past the bar, and the chat button, mobile toasts and short-screen account menu leave space for it.
- The current page stays highlighted but is not a link. PPT and SQR update that state when switching views. Role permissions, unread counts and account actions are unchanged.
- Compact targets are at least 44px, with visible keyboard focus and labels on focus or hover. The Christmas header retains rounded compact corners, the desktop pill and seasonal lights. The brand is now a wordmark only, without the placeholder hexagon.

## Maintenance

- Removed the drawer button, animation and open/close logic. One shared list keeps the same links and keyboard focus across layout changes. Updated the dashboard stylesheet cache version.
- Replaced drawer regressions with Chromium checks for direct touch and keyboard access, icon alignment, enlarged text, breakpoint changes, seasonal corners, unread counts, chat clearance and scrolling to the end of a page. The Reports check verifies navigation is usable while Chart.js is still pending.
- Retained checks for current destinations, PPT/SQR view changes and Christmas light node reuse. The seasonal Profile integration check does not depend on navbar class order.
- The navbar fix did not redesign Reports; that work is tracked in the [Reports release notes](unreleased-ppt-inspired-reports-changelog.md).

### Local browser checks

The opt-in Chromium checks in [hub/test_mobile_ui.py](../hub/test_mobile_ui.py) render local templates without live network requests. With Playwright and Chromium installed, set `RUN_MOBILE_BROWSER_TESTS=1`, `MOBILE_BOOTSTRAP_CSS` to local Bootstrap 5.3.2 CSS, `MOBILE_BOOTSTRAP_JS` to its bundle, and `MOBILE_CHART_JS` to a local Chart.js 4.4.0 UMD bundle. Place the Bootstrap Icons 1.11.1 stylesheet (`bootstrap-icons.css`) and font (`bootstrap-icons.woff2`) next to the Bootstrap CSS. Run `python manage.py test hub.test_mobile_ui --settings=request_hub.settings_ci` in an isolated test environment. These checks do not replace real-device testing.

## Before and after: direct navigation

| View | Before | After |
| --- | --- | --- |
| Compact, 1,259 × 360 | [Pages hidden behind the menu](../hub/changelog_assets/pending-responsive-navbar/direct-compact-before.png) | [Six inline admin icons and the unread count](../hub/changelog_assets/pending-responsive-navbar/direct-compact-after.png) |
| Phone, 390 × 760 | [Menu button in the header](../hub/changelog_assets/pending-responsive-navbar/direct-phone-before.png) | [Fixed bottom bar with Reports selected](../hub/changelog_assets/pending-responsive-navbar/direct-phone-after.png) |

[Capture metadata and SHA-256 checksums](../hub/changelog_assets/pending-responsive-navbar/direct-navigation.json) cover both working-tree comparisons. Each uses the same synthetic Reports page with 128 unread items. Neither image represents a published revision.

### Earlier drawer work (superseded)

These historical comparisons document intermediate fixes, not the current navigation.

| View | Before | After |
| --- | --- | --- |
| Phone, 320 × 460 | [Menu button wraps below the controls](../hub/changelog_assets/pending-responsive-navbar/phone-before.png) | [Controls fit on one row](../hub/changelog_assets/pending-responsive-navbar/phone-after.png) |
| Short landscape, 640 × 280 | [Expanded menu runs offscreen](../hub/changelog_assets/pending-responsive-navbar/landscape-before.png) | [Links scroll inside the sticky menu](../hub/changelog_assets/pending-responsive-navbar/landscape-after.png) |
| Tablet, 992 × 460 | [Inline controls overflow the navbar](../hub/changelog_assets/pending-responsive-navbar/tablet-before.png) | [Compact menu leaves the account button in view](../hub/changelog_assets/pending-responsive-navbar/tablet-after.png) |
| Christmas tablet, 1037 × 460 | [Pill corners cut into the expanded menu](../hub/changelog_assets/pending-responsive-navbar/seasonal-tablet-ppt-before.png) | [Rounded panel frames the links and lights](../hub/changelog_assets/pending-responsive-navbar/seasonal-tablet-ppt-after.png) |
| Closing in landscape, 640 × 280 | [The menu has already snapped shut at 80 ms](../hub/changelog_assets/pending-responsive-navbar/landscape-closing-before.png) | [The menu is partway through closing at the same point](../hub/changelog_assets/pending-responsive-navbar/landscape-closing-after.png) |
| Reports while Chart.js loads, 792 × 480 | [The first click focuses the button but leaves the drawer closed](../hub/changelog_assets/pending-responsive-navbar/reports-toggle-loading-before.png) | [The first click opens the drawer with the same request still pending](../hub/changelog_assets/pending-responsive-navbar/reports-toggle-loading-after.png) |

The [original capture metadata](../hub/changelog_assets/pending-responsive-navbar/capture.json), [motion follow-up metadata](../hub/changelog_assets/pending-responsive-navbar/motion-capture.json), and [toggle follow-up metadata](../hub/changelog_assets/pending-responsive-navbar/toggle-capture.json) record source and image checksums. The original pairs use synthetic Reports data; the motion pairings use synthetic PPT and Notifications fixtures. The toggle pair uses the same synthetic dark Reports page with Chart.js held open in both captures. The follow-up before images capture the earlier working tree, not a release revision.

## Verification and release handoff

- Direct navigation passed 24 focused Django and Chromium checks across 320–1,440px, including Profile preview, light and dark themes, short landscape screens and 20px root text. Offline taps reached Reports from Dashboard and SQR, and Notifications with chat enabled.
- Three isolated Notifications checks passed with disposable in-memory SQLite and session-only adapters for PostgreSQL index ordering and JSON containment. A signed-in reader could not see either draft or access its images. After test publication, **Notifications → Changelogs** showed both comparisons and their captions. All four served PNGs matched the recorded hashes.
- No live release was published. After commit, bind or regenerate the two direct-navigation pairs against the exact first-parent and change revisions using the [release changelog workflow](cd-workflow-testing.md#preparing-screenshot-evidence). Recheck the published entry in Notifications.

### Historical verification (superseded drawer)

- The original layout pass covered 219 Django and Chromium checks and 94 JavaScript checks. The motion follow-up passed 31 focused Django/Chromium checks on disposable PostgreSQL and 87 JavaScript checks. Chromium measured a 28px compact Christmas corner radius, a non-actionable PPT item, and a landscape navbar that moves from 244px open through 162px at 80 ms to 78px closed. A live probe confirmed that the updated SVG, bulbs, and twinkle animations remain connected as the drawer changes height.
- The toggle follow-up passed 54 focused Django and Chromium checks and 20 companion JavaScript checks. Under the same pending Chart.js request, the first click left the drawer at 0px before the fix and opened it to 286px after the fix. The regression also verifies keyboard close before the request finishes.
- Verified all six pairs in **Notifications → Changelogs** with a synthetic entry in the disposable database. A signed-in reader could not see the draft or retrieve its images. After test publication, all captions and twelve PNGs were available.
- The earlier toggle pair was captured with page scripts running and Chart.js held open in both versions. It does not represent the final design.

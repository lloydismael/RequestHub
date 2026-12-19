# Unreleased: Christmas sign-in card

Removed the decorative snowflake and its spacing below **Developed by ESG 2026**. The background snow, lights and sign-in controls are unchanged. Removed the unused icon styles and added a regression check to the seasonal login test.

## Evidence

- Matched Chromium captures of the login template and stylesheet at `73965ca` and in the working tree show one footer snowflake before and none after. The card is 23 px shorter in light and dark mode at 1200 × 900 and 375 × 844. The local F5 preview also shows the updated footer.
- The login regression and two Notifications tests passed on disposable SQLite with source static files, a session-only JSON containment adapter and the PostgreSQL-only index omitted. The tests checked published seasonal comparisons and draft restrictions, not publication of this change.
- At release, use the existing `login-layout` capture recipe against the actual revisions and verify the published pair in **Notifications → Changelogs**. No live entry was created.

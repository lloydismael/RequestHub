# device-location · V1 — one voluntary reading per successful sign-in

Approved technical specification. Inherits [scope, conventions and isolation rules](capability-map.md). Migration `0038` adds the related record. `SIGN_IN_DEVICE_LOCATION_ENABLED` defaults to false.

## User experience

On the first eligible authenticated page after a successful Request Hub web sign-in, show a nonblocking, keyboard-accessible inline prompt. Preserve redirects and access to the page. Do not depend on the optional login success banner or the F5 IP checkbox.

> **Share your device location for this sign-in?**
> Share one reading or continue without sharing. Authorized Sign-In Logs viewers can see your coordinates, accuracy radius and capture time. Your reading is kept until the sign-in log is deleted, possibly indefinitely.
>
> **Share** · **Not now**

This is the initial coordinates-only notice. If offline datasets are configured, add a conditional sentence before the retention notice naming only the corresponding optional details (a place name, a map pin or both). Do not load data files to render consent or promise coverage.

Only **Share** invokes `navigator.geolocation.getCurrentPosition`, even when permission was granted previously. Request a fresh reading (`maximumAge: 0`, high accuracy requested, 15-second timeout). The browser controls permission and accuracy. **Not now** ends the offer for this sign-in without requesting a position. Do not watch, poll, prompt again or fall back to IP as a device location. Display a concise outcome without claiming a failed upload succeeded. Do not interrupt password changes; defer the prompt until eligible within the offer window, otherwise let it expire.

## Record and lifecycle

- Scope creation to [RoleLoginView](../accounts/views.py) and the exact successful row created by [record_sign_in](../accounts/sign_in_log.py). Pass a request-local marker for the interactive flow. Do not infer from the latest username or a client-supplied log ID. No offer on failed attempts, throttling, staff admin login, legacy rows, heartbeat or a missing log. Authentication and its normal log must survive optional location failures.
- Use a separate `SignInDeviceLocation` record in [accounts/models.py](../accounts/models.py) with a unique one-to-one link to `SignInLog` and `CASCADE` deletion. [Migration 0038](../accounts/migrations/0038_signindevicelocation.py) adds the table without historical inserts. User deletion alone does not delete the existing log. No separate coordinate history, persistent device identifier or copies in analytics.
- Store status, offer deadline, nullable latitude/longitude, accuracy in metres, capture instant in UTC and server receipt instant in UTC. Only `captured` may carry a position, and all its reading fields are required together. Use database constraints as well as input validation. Place names and map imagery are derived offline by [activity-location](SPEC-activity-location.md), not supplied by the browser.
- Lifetime: five minutes from sign-in. A short-lived opaque per-login reference in the authenticated session bootstraps an offer on the first eligible page via [base.html](../templates/base.html) and a [deferred local script](../static/js/device-location.js). A same-origin, authenticated CSRF-protected POST atomically changes `pending` to `offered`; only the winning response displays the prompt and receives its completion reference. Keep the latter in memory in the browser. Use database state, not a process-local lock. No global per-page log lookup for ordinary sessions.
- A second same-origin CSRF-protected POST under [accounts/urls.py](../accounts/urls.py) accepts the reference and either a reading or one allowed failure/decline code. Recheck user, session, exact open successful log, deadline and `offered` state. A single conditional database write finalizes it. Reject missing CSRF, stale sessions, account switches, replays and concurrent losers without disclosing log details. Return no coordinates. Never extend idle time for background requests. On logout or expiry discard the offer, not an already recorded result.
- Accept only a small JSON body with known keys. Require finite numeric latitude in [−90, 90], longitude in [−180, 180], positive finite accuracy, and a valid browser timestamp. Reject booleans, coercions, partial tuples, positions before sign-in or outside the offer window, allowing at most 30 seconds of clock skew against server time. Use server receipt time for expiry. Client readings are unverified estimates, never authorization evidence. No coordinates in URLs, logs, traces, cookies, storage on the device or error text. Use private, no-store responses.

## Status contract and success criteria

| Outcome | Sign-In Logs label | Coordinates |
| --- | --- | --- |
| No related record | Not collected | None |
| Open `pending` or `offered` | Awaiting response | None |
| Expired or ended without result | No response received | None |
| `declined` | Not shared | None |
| `denied` | Permission denied | None |
| `unsupported` / `insecure` | Browser unsupported / secure connection required | None |
| `timeout` / `unavailable` | Timed out / position unavailable | None |
| `captured` | Device location at sign-in | One complete reading |

Never infer refusal from a closed tab, disabled JavaScript, lost network or missing callback. Expiration is derived at read time, not a scheduled job. A new successful login creates an independent offer. The entire feature can be disabled for new sign-ins without erasing history.

## Verification

Use new focused Django and Chromium tests beside [the existing browser tests](../accounts/test_sign_in_observation_browser.py). Test both prompt actions, remembered permission, every failure state, no JavaScript, redirect and forced-password flows, page reload, multi-tab races, simultaneous submissions on PostgreSQL, sign-out, missing log, CSRF, isolation across users, invalid payloads, timestamps and cascade deletion. Mock positions and timeouts. Assert **zero** location calls before Share or after failed login, at most **one** per success and no change to network fields or session lifetime. Verify migration from populated `0037` preserves old rows.

Run in the [isolated environment](capability-map.md#validation-environment):

```powershell
$env:RUN_DEVICE_LOCATION_BROWSER_TESTS='1'
rtk .\.venv\Scripts\python.exe manage.py test accounts.test_device_location accounts.test_device_location_browser accounts.test_login_performance accounts.test_sign_in_logs --settings=request_hub.settings_ci --noinput
```

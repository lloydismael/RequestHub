# Sign-in IP and device location · V1

Boundaries, technical specifications and implementation plan approved 2026-12-20. Implemented on the development branch; live rollout is separate. See [setup and data requirements](../docs/local-development.md#optional-device-location-at-sign-in).

| Module | Responsibility | Depends on |
| --- | --- | --- |
| [signin-network](SPEC-signin-network.md) | Verify existing Azure and local F5 public IP reporting; distinguish network estimates from device data. | Existing sign-in logs |
| [device-location](SPEC-device-location.md) | Offer one voluntary device reading after a successful web login and retain the outcome with that log. | Existing sign-in logs |
| [activity-location](SPEC-activity-location.md) | Present both sources separately to authorized viewers, with an offline Philippines place name and map when covered. | `signin-network`, `device-location` |

The first two modules can proceed in parallel. Integrate the third against both contracts. Neither IP resolution nor device capture depends on the other. Missing network evidence must never suppress a device result, or vice versa.

## Decisions and assumptions

- Users chose **Share / Not now** after login rather than a login checkbox for device location. This is separate from the existing F5 public-IP checkbox. No location is needed to sign in or continue working.
- Users chose a locally provisioned Philippines map and place dataset over a hosted geocoder. More local storage and maintenance buys independence from external map providers. Outside coverage, retain the permitted reading without inventing a place. “Offline” covers app lookup and rendering; the browser or OS may use its own location services.
- The supported sign-in is the normal Request Hub login in a secure browser context (Azure HTTPS or trustworthy loopback). F5 must run the feature revision with a compatible database, not an older pinned UI preview. A reading estimates device position, not a person's identity or physical presence.
- Retain precise data until the sign-in log is deleted, potentially indefinitely. All current Sign-In Logs viewers can see it. Obtain organizational privacy and data-licensing clearance before activation. Approval of this design is not authority to access production, change ingress, publish a release or collect real locations.

## Shared engineering contract

Django 6.1, PostgreSQL, server-rendered templates and progressively enhanced JavaScript. Use the existing Django test runner and Playwright pattern. Keep model and view names in PascalCase, Python functions and fields in snake_case, and static files in kebab-case. Follow the existing annotation boundary in [sign_in_log.py](../accounts/sign_in_log.py):

```python
log.display_ip, log.location_label, log.network_detail = network_summary(log)
```

Add device presentation alongside these fields, not inside the network resolver. No API keys or map downloads in the browser. Design details such as internal helper names, component styling and data-pack preparation tooling are left to the builder within the module contracts.

**Always:** use synthetic records, isolated test storage, mocked browser positions, and local fixtures. Verify PostgreSQL migrations and concurrent updates on a disposable database. **Ask first:** new dependencies, changes to trust boundaries, external data processors, retention/access changes or production operations. **Never:** use the shared F5 database for tests, backfill coordinates, collect a movement history, log sensitive payloads or ship real records in evidence.

## Validation environment

Commands in this directory use PowerShell from the repository root with the existing virtual environment. First provision an isolated environment with a disposable PostgreSQL instance and test-only credentials, isolated storage, no outbound integrations and no inherited live settings. Disable dotenv loading (`$env:PYTHON_DOTENV_DISABLED='1'`) and explicitly configure the test database environment. Verify its destination independently before executing anything; `settings_ci` only changes password hashing. Do not run a second server against the shared app.

```powershell
rtk .\.venv\Scripts\python.exe manage.py check --settings=request_hub.settings_ci
rtk .\.venv\Scripts\python.exe manage.py makemigrations --check --dry-run --settings=request_hub.settings_ci
rtk .\.venv\Scripts\python.exe manage.py migrate --plan --settings=request_hub.settings_ci
rtk .\.venv\Scripts\python.exe manage.py runserver 127.0.0.1:8010 --noreload --settings=request_hub.settings_ci
```

The last command is only for isolated manual checks. There is no frontend build step for these source assets. Module commands are acceptance checks, not claims of passing results. Include the documentation and eventual implementation in release notes, with synthetic before/after evidence and draft/published visibility checks in Notifications → Changelogs.

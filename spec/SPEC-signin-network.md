# signin-network · V1 — verify the public IP path

Approved verification specification. Inherits [scope, conventions and isolation rules](capability-map.md). No new IP resolver or network schema is needed.

## Objective and current behavior

A viewer must distinguish a usable client IP from a local connection, proxy address or separately observed browser egress. The shared Management page showed 23 rows with **Client IP unavailable** and link-local details. That is not evidence of the actual Azure proxy chain. A missing historical address cannot be reconstructed by changing a setting today.

[sign_in_network.py](../accounts/sign_in_network.py) resolves the direct peer or verified forwarded chain. [sign_in_observation.py](../accounts/sign_in_observation.py) and [observer.py](../accounts/observer.py) implement the separate localhost opt-in. Preserve [SignInLog](../accounts/models.py) fields `ip_address`, `ip_source`, `ip_location` and the independent `browser_public_ip`, `browser_ip_location`, `browser_observed_at`. These fields are the interface to `activity-location`; none is a device reading.

## Acceptance

- **Azure:** verify each slot's actual ingress chain and forwarding behavior using controlled clients before setting narrowly scoped `TRUSTED_PROXY_CIDRS`. Trust only verified infrastructure. Never derive that list from a displayed address. Untrusted forwarding stays ignored; a proxy-only path never becomes a public client address. Do not change login throttling semantics.
- Confirm the network migrations through `accounts.0037_signinlog_browser_estimate`, the separate device migration `accounts.0038_signindevicelocation` and the read-only licensed `SIGN_IN_CITY_DB` mount on every instance. A missing City database may suppress a city, never the IP or login. Use [Azure deployment guidance](../docs/azure-app-service-deployment.md). A settings check alone cannot verify a live edge.
- **F5:** follow [local development](../docs/local-development.md). Keep direct loopback local. Use the existing single-process, exact-origin, independently opted-in browser observation with its configured HTTPS issuer, verification key, matching observer configuration and ingress limits. `localhost` and `127.0.0.1` are different origins. Without opt-in, no observer request. Without a working observer, no fabricated public address. Never send device payloads to the observer.
- Preserve existing consent-based network behavior on failed attempts. These attempts never create a **device** offer. A missing public IP is not a reason to ask again for location.
- With two known distinct egress networks, check new logs match those public addresses; on shared egress, the same address is valid. VPNs can change the network estimate. Document checks per environment without publishing personal data. If deployment access is unavailable, mark verification pending, not fixed.

## Verification

Run in the [isolated environment](capability-map.md#validation-environment) with local browser fixtures. Require the PostgreSQL concurrency case and opt-in Chromium suite to actually execute.

```powershell
rtk .\.venv\Scripts\python.exe manage.py check --deploy --tag sign_in_network --settings=request_hub.settings_ci
$env:RUN_SIGN_IN_OBSERVATION_BROWSER_TESTS='1'
rtk .\.venv\Scripts\python.exe manage.py test accounts.test_sign_in_logs accounts.test_observer accounts.test_sign_in_observation accounts.test_observation_concurrency accounts.test_sign_in_observation_browser --settings=request_hub.settings_ci --noinput
```

Deployment prerequisites still unverified: real proxy hops, observer provisioning, current migrations and data mounts. No deployment or trust changes are authorized by this specification.

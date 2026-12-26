# Deploying Request Hub to Azure App Service (Linux Container)

This guide walks through running the Dockerized Request Hub Django app on Azure App Service.

## Prerequisites

- Azure subscription with permission to create resource groups and App Service plans
- [Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli) 2.55+ installed and signed in (`az login`)
- Docker installed locally (only needed if you plan to build/push images yourself)
- Request Hub image pushed to a registry (Docker Hub is used below)

## 1. Choose or Publish a Container Image

If you have changes locally, rebuild and push the image:

```powershell
# From the project root
$env:DOCKER_BUILDKIT=1
# Inspect existing tags to avoid duplicates
docker images lloydismael12/request-hub --format "{{.Tag}}" | sort
# Update this to the next unused version.
# Patch tags are single digit only: v50.0 through v50.9, then v51.0.
$nextVersion = "v50.7"
$tag = "lloydismael12/request-hub:$nextVersion"
docker build --pull --no-cache --build-arg APP_VERSION=$nextVersion -t $tag .
docker scout cves $tag
docker push $tag
# Do not retag or push latest until CVE scans on this immutable tag are clean.
```

> App Service will pull the tagged image directly from Docker Hub. Replace the registry path if you use Azure Container Registry (ACR). Do not create tags such as `v48.10`; after `v48.9`, roll over to `v49.0`. Only retag `latest` after the immutable version tag scans clean.

## 2. Azure Resource Setup

```powershell
$RESOURCE_GROUP = "rg-request-hub"
$PLAN = "plan-request-hub"
$APP = "request-hub-web"
$LOCATION = "southeastasia"  # choose the region closest to your users

az group create --name $RESOURCE_GROUP --location $LOCATION

# Create a Linux App Service plan (SKU B1 = Basic). Adjust size as needed.
az appservice plan create ^
  --name $PLAN ^
  --resource-group $RESOURCE_GROUP ^
  --is-linux ^
  --sku B1

# Create the web app bound to the container image on Docker Hub
az webapp create ^
  --name $APP ^
  --resource-group $RESOURCE_GROUP ^
  --plan $PLAN ^
  --deployment-container-image-name lloydismael12/request-hub:$nextVersion
```

If you prefer using ACR:
1. `az acr create ...`
2. Push the image to ACR.
3. Supply `--deployment-container-image-name <acrLoginServer>/request-hub:$nextVersion` and configure registry credentials via `az webapp config container set`.

## 3. Configure App Settings

Azure passes settings to the container as environment variables. Set the following (adjust values to your environment):

```powershell
az webapp config appsettings set ^
  --name $APP ^
  --resource-group $RESOURCE_GROUP ^
  --settings ^
    DJANGO_SECRET_KEY="$(New-Guid)" ^
    DJANGO_DEBUG="False" ^
    DJANGO_ALLOWED_HOSTS="" ^
    DJANGO_CSRF_TRUSTED_ORIGINS="" ^
    ACS_EMAIL_CONNECTION_STRING="endpoint=https://esgrequesthub.asiapacific.communication.azure.com/;accesskey=<your-access-key>" ^
    ACS_EMAIL_SENDER="DoNotReply@dreadops.site" ^
    WEBSITES_PORT="8000"
```

- `WEBSITES_PORT` tells App Service which port the container listens on (Gunicorn binds to 8000).
- Leave `DJANGO_ALLOWED_HOSTS` empty to rely on the automatic `WEBSITE_HOSTNAME` detection added in `settings.py`. Provide extra hosts if needed (comma-separated).
- When `DJANGO_DEBUG=False`, `DJANGO_SECRET_KEY`, `DB_HOST`, and `DB_PASSWORD` are required or the app fails closed at boot.
- If you connect to PostgreSQL, provide `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, and `DB_PORT` values here as well. Django 6.1 requires PostgreSQL 15+.
- App Service already forwards `X-Forwarded-Proto`; production settings trust `HTTP_X_FORWARDED_PROTO=https`.
- `ACS_EMAIL_CONNECTION_STRING` should point at the Request Hub Azure Communication Services endpoint `https://esgrequesthub.asiapacific.communication.azure.com`.
- `ACS_EMAIL_SENDER` should be the verified sender address `DoNotReply@dreadops.site`.

### Sign-In Logs: client address and approximate location

1. **Confirm the route in isolated staging first.** With the platform owner, trace each allowed path to the app, including any Front Door or Application Gateway and the App Service front end. Compare the app’s immediate peer (`REMOTE_ADDR`) and the controlled end of `X-Forwarded-For` against the ingress configuration and known test egress addresses. Use approved staging diagnostics only; do not retain raw request headers. [App Service inbound and outbound IPs](https://learn.microsoft.com/en-us/azure/app-service/overview-inbound-outbound-ips) are not a list of trusted peers. [Application Gateway](https://learn.microsoft.com/en-us/azure/application-gateway/how-application-gateway-works#modifications-to-the-request) can include ports, but its presence is deployment-specific. Neither a repeated private IP nor the F5 preview establishes the Azure route.
2. Build with the updated runtime lock (`maxminddb`). Review `python manage.py migrate --plan` against the staging database, including `0035_profile_photo_revision` and unrelated pending changes. Apply `accounts.0036_sign_in_network` after its prerequisite through the controlled release migration step **before** routing traffic to the new code. Keep `RUN_MIGRATIONS=false` in production. No historical addresses are recovered or rewritten.
3. Set `TRUSTED_PROXY_CIDRS` only to verified controlled peers that append or replace forwarding data with the address they observed, using comma-separated IPs or narrow CIDRs. Verify that traffic cannot bypass these controls. If this cannot be established, leave it empty. Never substitute all addresses, broad private ranges, or an IP copied from a sign-in row. Resolution walks from the right through trusted hops, accepts IPv4 and bracketed IPv6 with optional ports and bare IPv6, and stops at the first untrusted hop, even if non-public. Sign-in quotas use the same address.
4. Obtain a licensed **GeoLite2 City** or **GeoIP2 City** database from MaxMind. Mount the extracted file read-only outside the application and public directories on every instance. Set `SIGN_IN_CITY_DB` to its absolute path (for example `/mnt/geoip/GeoLite2-City.mmdb`). Keep it out of source control and container images. Follow the license terms for attribution and updates. The F5 database and attribution are not shipped. Replace the file atomically and restart workers after updating it; each worker reuses an open reader.
5. Test two accounts first on networks with distinct known public egress IPs, then on one shared network. Expand **Management → Sign-In Logs → IP & location**. For a verified proxy route expect **Trusted proxy** and the two different addresses, then the same public address on both accounts if egress is shared. Check successful and failed sign-ins, quota behavior, city search and each instance. Geographic estimates describe the network, not the person. They are saved at sign-in using the offline database only. An unavailable database must not block sign-in; check application warnings.
6. Resolve unexpected results before promotion. **Forwarding ignored** means a forwarding header arrived from a peer outside the trust list; only the connection IP was used. **Connection address** means the peer was used without forwarding data. **Proxy only** means the trusted chain yielded no usable client address. **Non-public address** is not proof of a proxy. Review the route rather than widening trust. After separate production approval, repeat the controlled migration, configuration and checks for the production route; do not copy staging CIDRs blindly.

#### Optional one-time device location

This is separate from public-IP forwarding and MaxMind. Apply `accounts.0038_signindevicelocation` after `0037_signinlog_browser_estimate` through the controlled migration step **before serving this revision**, even with sharing disabled. Management reads the new table. No backfill is needed. Keep `SIGN_IN_DEVICE_LOCATION_ENABLED=false` until privacy, retention and operational approval. Licensing review applies to optional geographic datasets. All authorized Sign-In Logs viewers can see precise locations. They survive user deletion and are deleted with the parent sign-in log, potentially never. Include backups in the retention review.

1. **Initial rollout: coordinates only.** Keep `SIGN_IN_PLACE_DB` and `SIGN_IN_MAP_MBTILES` empty on each slot. Verify the prompt and expanded reading describe coordinates, accuracy radius and capture time without a place name, map or configuration warning. No geographic data license is needed for this mode. For separately approved offline enrichment, [prepare and validate licensed Philippine packs](local-development.md#prepare-the-philippines-map-files), mount them read-only outside public paths, verify hashes on every instance and set slot-specific absolute paths. Do not send coordinates or tiles to a hosted map service.
2. Confirm HTTPS and that the site's permissions policy permits same-origin geolocation. Keep request/response bodies and SQL parameters out of telemetry, tracing and proxy logs. Use `SIGN_IN_DEVICE_LOCATION_ENABLED=true` only in an approved slot. Restart and verify fresh logins with synthetic browser positions: **Share**, **Not now**, browser denial, offline map fallback and a failed login. Confirm the existing network checks independently. No location is evidence of identity or presence.
3. The offer expires five minutes after successful sign-in. If no response arrives, the log must not infer refusal. Disabling the flag stops new sharing without erasing prior positions. To roll back data, restore the previous verified pack paths and restart. To roll back code, leave the additive table intact; reversing migration `0038` destroys readings.

#### When everyone appears as `169.254.129.1`

This is a link-local address, not evidence of any particular user's public IP. The new view keeps it in expanded details and shows **Client IP unavailable**. No lookup or configuration change can recover the original IP from that value. Do not trust a peer just because it appears here.

1. Complete the route verification and migration above. If the last hop is not under your control, or if it does not append or replace `X-Forwarded-For` with the address it observed, leave trust disabled. Correct the ingress path first.
2. In the Azure portal open **App Services → your app → Deployment slots → staging → Settings → Environment variables → App settings**. Add or edit `TRUSTED_PROXY_CIDRS`, mark it as a **Deployment slot setting**, and enter the complete comma-separated list of verified peers. **Only if independently verified as the sole controlled hop**, the example value is `169.254.129.1/32`. A single IPv6 peer uses `/128`. Do not use a whole link-local range. A malformed entry, a network with host bits set or a `/0` disables all forwarding for sign-ins and throttling.
3. For city estimates, set `SIGN_IN_CITY_DB` to the mounted City file path for that slot. Apply the settings, allow the app to restart and run the following inside the deployed container, using its normal environment:

   ```bash
   python manage.py check --deploy --tag sign_in_network
   ```

   `accounts.W001` means App Service has no trusted peers. `accounts.E001` means the trust list is invalid. `accounts.W002` means the configured City file cannot be opened. A blank City path is valid for IP-only logging. A clean check verifies settings, **not** the live route.
4. Perform the new sign-in tests in step 5 above. **Link-local address** means the recorded hop is not a public address. If it persists, compare the verified peer and chain on each instance; never skip an unknown hop to find a public-looking value. Repeat independently for production after approval. Existing rows and pinned F5 connections are not a rollout test.

To disable enrichment, clear `SIGN_IN_CITY_DB` and restart workers. Clearing `TRUSTED_PROXY_CIDRS` disables forwarded address resolution; review the effect on shared sign-in quotas. Neither setting rewrites history.

### Optional first-party observer for F5

Ordinary Azure sign-ins still use the verified ingress chain and local City file above. They do not need the observer. Deploy `accounts.0037_signinlog_browser_estimate` after `0036` through the reviewed release migration process **before** running the new application. It adds optional browser address, location and observation time; no existing address is replaced or inferred.

The observer is off by default. Activate only on an approved Request Hub HTTPS deployment after verifying the ingress, City database licence, privacy notice, retention of infrastructure logs and rate limits. Apply a deployment-wide limit at ingress before multi-worker use; the built-in observation counter allows 30 requests per resolved address per minute **per process** and is separate from login throttling. Exclude request headers and response bodies from diagnostic capture.

- Set `DJANGO_PUBLIC_BASE_URL` to the canonical HTTPS origin, with no path. It must match the [F5 observer URL](local-development.md#optional-browser-network-estimate-in-workspace-f5). Leave `SIGN_IN_F5_ENABLED` off on Azure.
- Set `SIGN_IN_OBSERVER_ORIGINS` to the exact approved browser origins, for example `http://127.0.0.1:8000`. Separate multiple entries with commas. No wildcard, global CORS rule, CSRF trust change or credentialed CORS is needed. Permit anonymous OPTIONS and GET for `/accounts/network-observation/` only, without redirects or response caching. Pass `Origin` and `X-Observation-Challenge` through unchanged.
- Provision a dedicated Ed25519 signing pair through the approved secret-management process. Supply `SIGN_IN_OBSERVER_PRIVATE_KEY` only to the deployment as a slot-specific secret reference resolving to base64 of the raw 32-byte private key. Distribute only the matching base64 raw public key to F5. Do not reuse Django keys or commit key material. For rotation, disable F5 observation, rotate the deployment key, update the public key, restart and retest before re-enabling.

Verify in isolated staging: an unchecked login makes no observer request; a checked attempt sends only a random challenge as application data, without credentials or referrer. A signed public IPv4/IPv6 result can include an offline approximate city. Missing City data leaves the IP visible. A non-public or unverifiable connection yields no estimate. Confirm both outcomes in Management and ensure authentication still works when the observer is unavailable. Disable F5 first, then clear the observer settings and restart to roll back without rewriting records.

## 4. Optional: Configure Startup Commands

The image collects and compresses static files during the Docker build, using a build-only development configuration that does not persist into the running container. The image defaults `RUN_COLLECTSTATIC=false`; leave it disabled unless an operator deliberately needs to regenerate assets. Production should retain `RUN_MIGRATIONS=false` and use the controlled release migration step. The entrypoint then starts Gunicorn; no additional App Service startup command is required.

### Performance configuration (requires separate operational approval)

- Enable **Always On** to prevent idle unloads. It does not eliminate deployment/restart warm-up.
- Configure the App Service health-check path as `/readyz/`. `/healthz/` is database-free liveness; `/readyz/` verifies database connectivity with `SELECT 1` and returns a generic 503 on failure.
- Keep the current App Service/PostgreSQL sizes until request-level and peak-period measurements justify a capacity change.
- For temporary staging diagnostics, set `DJANGO_PAGE_PERFORMANCE_ENABLED=true` and `DJANGO_ENVIRONMENT=staging`. Development also allows the diagnostic flag with `DJANGO_DEBUG=true`. Diagnostics are disabled by default and remain disabled in production unless explicitly classified as staging.
- Enabled diagnostics emit a `Server-Timing` header and sanitized `hub.performance` log records containing route name, response status, elapsed time, SQL execution time and query count. They do not log SQL, parameters, identities, or cookies. Database duration is included in request duration; do not add them together. Timings cover the synchronous response, not subsequent streaming iteration.
- Runtime changelog synchronization is still bounded by its existing timeout. Moving it to a release step requires a separately verified database-access and failure-recovery path; do not simply disable it.
- PostgreSQL connections retain `DB_CONN_MAX_AGE` (60 seconds by default). Django checks a reused connection on the first DB access in a request so it can reconnect after a restart; requests that never use the connection do not run a health query.

### Upload scanning is not enabled

The [private ClamAV adapter](./local-development.md#private-clamav-contract-simulation-only) has no deployed connector, trusted scan coverage source or scheduler. Do not point App Service at a TCP daemon or treat a plain `OK` response as proof that every part was scanned. No application setting enables this adapter.

Before any staging trial, approve the processing location, private worker hosting, operator, update policy, data handling and budget. Verify local peer identity and independent evidence of current definitions and complete coverage for each immutable input. If this cannot be established, leave uploads private and reconsider the integration. Measure engine and queue latency, memory, supported sizes, outage recovery, deletion and costs with synthetic fixtures only. Production requires separate approval.

#### Upload rollout and rollback runbook

**Not ready to activate.** The [local rehearsal](./local-development.md#mixed-queue-rollback-rehearsal) substitutes test routes and synthetic workers. Live uploads still process directly. There is no deployed pause switch, dispatch service or alert delivery. The following are requirements for a separately approved staging exercise, not deployment steps for this release.

1. **Release owner:** Record the candidate revision, tested digest, compatible rollback digest, named operators and stop authority. Require full CI, release evidence and Notifications visibility for this revision. In isolated staging run `python manage.py check` and, with production-like settings and `DJANGO_DEBUG=False`, `python manage.py check --deploy --fail-level WARNING`. Verify full migrations and concurrent claims, writes, retries and cleanup on disposable PostgreSQL. Obtain separate approval before production.
2. **Storage and database operators:** Verify durable, encrypted, access-restricted roots for ordinary and recovery files, outside the project, static and media trees. Verify stable identities across replicas and restarts, exclusion from downloads and exports, and deletion on every copy. Prove the ledger and private files survive a digest rollback together. Never reverse the quarantine or photo revision migrations while work remains.
3. **Scanner operator and on-call:** Qualify the provider above. Prove monitoring, scheduled maintenance and alert delivery. Bound intake to 5 files per owner, 100 files and 250 MiB total, including output reservations. Each image is at most 5 MiB, each workbook 10 MiB and each backup subject to `BACKUP_MAX_BYTES` (25 MiB fallback). Allow 64 KiB multipart overhead per request. If storage or quota is unavailable, refuse intake without issuing a receipt.
4. **Application owner:** Prove a closure mechanism independent of the deployed image for all intake, resume and processing paths, including older versions and in-flight operations. Replace all direct alternatives for each enabled workflow together. Use synthetic fixtures; stop at the first failed check. Require a successful outage, recovery and rollback drill for each stage before advancing.

| Stage | Required result |
| --- | --- |
| 1. Self-service and administrator photos | Preserve the old photo until the current revision and any changed output pass. Recheck the issuing administrator's authority. |
| 2. Release and per-change comparisons | Replace both members together. Verify draft privacy, publication intent and Notifications visibility. |
| 3. SQR imports | Measure maximum-size parsing and fingerprint cost. Confirm only the original authorized actor can overwrite once, including concurrent and empty-table cases. |
| 4. Current and legacy backup uploads | Repeat the [timestamp and concurrent recovery checks](./unreleased-code-scanning-hardening-changelog.md#recovery-timestamp-verification--20-december-2026) in staging, review preview retention and test maximum-size recovery locks. Require explicit preview, separate restore confirmation and a committed safety snapshot. |

**Scanner outage:** Continue eligible private intake within capacity. Do not parse or release pending files. Retry after 1, 2, 4, 8, 16, 32 and then 60 minutes, at most 28 attempts. Escalate at 15 minutes pending or on exhaustion, review, storage or cleanup failure. Keep exhausted work private until expiry; support must not reset attempts or mark files clean. Share aggregate counts, not file contents, names or diagnostics.

**Rollback or uncertain integrity:**

1. The release owner closes intake and continuations across replicas, including legacy forms. Stop dispatch, validation, publication and import jobs. Confirm in-flight work has stopped or committed and account for its outcome. The shared lifecycle claims across purposes **before** dispatch: omitting a handler is not a pause. Stop the entire shared queue unless isolation has been independently verified.
2. Keep the closure in force during any image rollback. Never restore direct processing, copy files to media, replay a form or discard pending work. If the previous image cannot preserve the controls and ledger, keep intake closed and escalate rather than route traffic to it. A digest rollback does not undo committed business data.
3. With processing stopped, operators review `python manage.py process_quarantine` (read-only) and reconcile reservations, file ownership, pairs, derivatives, deadlines and committed results. Zero pending does not mean zero cleared or ready work. Investigate discrepancies before resumption. Only under approved maintenance, `--apply` performs cleanup without scanning: remove verified terminal files, expire unused work at 24 hours and prune events at 30 days. Retain failed reservations; never sweep directories manually.
4. Recheck provider coverage, storage, capacity and alerts. With intake still closed, test the compatible revision with synthetic data, then resume eligible dispatch under operator supervision. Honor existing retry deadlines and recheck bytes, owner, target and expiry. Reopen each stage only after reconciliation and release-owner approval. Record revision, elapsed time, aggregate results and unresolved exceptions.

### Optional shared lookup cache

Leave `REDIS_LOOKUP_URL` unset to use PostgreSQL for these lookups. To enable it, set the same `rediss://` endpoint with certificate verification in all workers using the same database. Use a private Redis instance or logical database dedicated to this deployment and keep any credentials in App Service secrets. Do not share it across production, staging, or development databases. Plain `redis://` is accepted only in `DEBUG` for local testing. No Redis service is provisioned by this release.

The cache stores only notification badge summaries (including the initial toast cursor) and active department labels/counts. Lookups expire after 30 seconds. The Notifications Activity page, toast API, and directory member searches continue to read PostgreSQL. Redis errors fall back to SQL; a missed invalidation during an outage can leave a recovered cached value stale until it expires. To disable the cache, remove the setting and restart all workers. The existing process-local Django cache is unchanged.

### Optional Application Insights tracing

The application includes opt-in request and database timing using the Azure
Monitor OpenTelemetry exporter. It is disabled by default. Before enabling it,
configure a system-assigned managed identity for the app and grant it the
**Monitoring Metrics Publisher** role scoped to the Application Insights
resource; the existing App Service does not currently have an identity. Set
`APPLICATIONINSIGHTS_CONNECTION_STRING` to the full existing component
connection string, including the ingestion endpoint, and set
`AZURE_TELEMETRY_ENABLED=true`. Missing or invalid configuration is an error.
Keep Gunicorn's default non-preloaded configuration so each worker initializes
its own exporter after forking.

Request spans contain a resolved view name, an allowlisted HTTP method, status,
and timing. Database spans contain the database type and execution duration;
they do not include SQL or parameters. Health and readiness probes are excluded.
The pipeline does not instrument outbound HTTP, email, AI calls, or application
logs, and does not include raw paths, query strings, headers, request bodies, or
exception messages. Offline exporter storage is disabled. Sampling currently
records every trace, so measure ingestion volume, cost and request overhead in
staging before enabling production. Streaming response iteration is not timed.
The Azure Monitor exporter dependency is currently a beta release.

To disable tracing, set `AZURE_TELEMETRY_ENABLED=false` and restart the app.
Verify requests and database dependencies arrive in the intended workspace after
the approved deployment; workspace relinking alone does not instrument Django.

### Optional Azure metrics for Management → Monitoring

The Admin-only **Monitoring** tab displays Django and PostgreSQL diagnostics
without Azure configuration. It polls every five seconds while visible. Django
counts, average latency and estimated p95 describe the worker that answered the
poll, not all instances. The five-minute chart starts over when a different
worker responds. Values above the p95 histogram limit are shown as `>10,000 ms`.
PostgreSQL's logical database size is not the server's disk usage. Connection
and lock visibility follow existing PostgreSQL permissions. Transaction rates
are estimated from consecutive database samples. The PostgreSQL client uses a
five-second connection timeout and TCP dead-peer detection where supported.
The probe SQL uses a server-side statement timeout, not a guaranteed network
deadline. If the database is completely unavailable, database-backed session
authentication may prevent even the live endpoint from answering.

Set either or both full Azure resource IDs. The sources report independently;
leaving an ID unset disables only that source.

| Setting | Full resource ID |
| --- | --- |
| `AZURE_MONITOR_POSTGRES_RESOURCE_ID` | `/subscriptions/<subscription>/resourceGroups/<group>/providers/Microsoft.DBforPostgreSQL/flexibleServers/<server>` |
| `AZURE_MONITOR_WEB_APP_RESOURCE_ID` | `/subscriptions/<subscription>/resourceGroups/<group>/providers/Microsoft.Web/sites/<app>` |

**Local development:** Install Azure CLI on the machine running Django and run
`az login` as the same OS user. The signed-in account needs **Monitoring Reader**
on each monitored resource. Set `AZURE_MONITOR_AUTH_MODE=azure_cli` and the
corresponding IDs in your local `.env`, then restart Django. Request Hub uses
the subscription in each resource ID to request a CLI token, without changing
the CLI's default subscription. The Azure account is separate from the Request
Hub Admin login. If Django runs in a container or remote environment, signing
in on the browser's machine is not enough.

**Deployed App Service:** Deploy a release with the Azure metric reader fix
first. After operational approval, enable the web app's **system-assigned
managed identity**. Grant it **Monitoring Reader** on each monitored resource,
not the subscription. Add the resource IDs in App Service settings and leave
`AZURE_MONITOR_AUTH_MODE` unset (defaults to `managed_identity`) or set it to
`managed_identity`. `azure_cli` is rejected on App Service; there is no
fallback between auth modes. Apply the settings during an approved window:
App Service restarts when app settings change.

Sign in to Request Hub as an Admin and open **Management → Monitoring**. Compare
each reported minute with **Metrics** on the corresponding resource in the
Azure portal. **Sign-in unavailable** means Request Hub could not obtain an Azure
token: check the local CLI sign-in or the app's identity. **Azure access denied**
means Azure Monitor rejected the resource or metric request: check the scoped
role and the resource ID. For other failures, verify outbound HTTPS access to
`management.azure.com` and that the resource is reporting on the portal.

The dashboard checks Azure about once a minute. Azure emits one-minute samples
that can arrive late. Disk used, free and percent used are distinct readings;
none is derived from logical database size. Missing samples are not zero.
Temporary refresh failures can leave readings visible as delayed within the
15-minute sample window. Disabled sources, identity failures and access denials
clear the affected readings. App Service HTTP metrics include
Monitoring traffic, and App Service CPU time is in CPU-seconds, not CPU
percentage. Each worker allows one Azure refresh at a time across both
resources. Manual refresh does not bypass the cache or error backoff. The
feature does not depend on Application Insights, modify either resource, or
require a database migration or elevated PostgreSQL permissions.

## 5. Restart and Verify

```powershell
az webapp restart --name $APP --resource-group $RESOURCE_GROUP
az webapp browse --name $APP --resource-group $RESOURCE_GROUP
```

The browse command launches the app in your default browser. You can inspect logs via:

```powershell
az webapp log config --name $APP --resource-group $RESOURCE_GROUP --docker-container-logging filesystem
az webapp log tail --name $APP --resource-group $RESOURCE_GROUP
```

## 6. Ongoing Updates

1. Rebuild the Docker image with the next tag in sequence, using `--pull --no-cache` so patched base layers are included.
2. Scan the image with Docker Scout or Trivy and resolve fixable HIGH/CRITICAL findings before pushing.
3. Push the immutable version tag, then point App Service to the new tag:

```powershell
az webapp config container set ^
  --name $APP ^
  --resource-group $RESOURCE_GROUP ^
  --docker-custom-image-name lloydismael12/request-hub:$nextVersion
az webapp restart --name $APP --resource-group $RESOURCE_GROUP
```

4. Continue incrementing patch versions only up to `.9` for each major/minor cycle; for example, `v48.9` rolls over to `v49.0`. Do not use `v48.10` or higher.
5. The `Container Security` GitHub Actions workflow audits the runtime lock, checks the built image, and uploads an SBOM artifact for each relevant PR/push. Additional lock coverage is [reported separately](ci-workflow-testing.md#dependency-coverage-at-release). Production requires successful classification, workflow checks, Django tests, runtime audit and image checks for the same trusted master commit and CI attempt.
6. Before deployment the release job verifies the registry image identity and records `verified-release-<run-id>-<attempt>-<binding-sha256>` under existing Actions artifact access for 30 days. Deployment checks the bundle against the build job output and checked-out locks before migration configuration or Azure login. If a bundle is missing or mismatched before deployment, do not deploy or reuse a prior attempt. Investigate and rerun the full release workflow, not just the deploy job. A pushed numbered tag may remain unused. Existing rollback still restores the previous digest.
7. After successful deployment, **Changelog Publication** uses the same protected environment and federated Azure login. It checks the original deployment and bundle, validates current settings, confirms the active container and live release, and opens its own temporary single-IP PostgreSQL firewall rule. Confirm cleanup after failures. For publication problems, [repair and retry publication only](cd-workflow-testing.md#preparing-screenshot-evidence); this does not push, migrate, restart or roll back the app.

## Notes on Database Connectivity

- Production uses Azure Database for PostgreSQL Flexible Server (PostgreSQL 15+ for Django 6.1).
- Expose credentials through app settings (`DB_HOST` and `DB_PASSWORD` are required when `DJANGO_DEBUG=False`) and ensure outbound access via VNet integration or public firewall rules.
- Run migrations manually if you disable automatic migrations in `entrypoint.sh`.

With these steps, the Dockerized Request Hub application runs on Azure App Service with environment-specific configuration provided through Azure settings.

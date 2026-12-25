# Local development

Install ImageMagick before running the app or screenshot tests. On Windows install ImageMagick 7 with `magick.exe` on PATH (restart VS Code). On Ubuntu install `imagemagick fonts-dejavu-core` with apt. Check `magick -list format` (ImageMagick 6: `convert -list format`) for JPEG, PNG, GIF and WebP support. Reinstall the Python locks in a fresh environment to remove obsolete Pillow packages.


Use **Python 3.12**. VS Code runs Django directly on Windows; Docker is optional and only used for one local PostgreSQL setup. Run these commands from the repository root.

## Install dependencies

Use public PyPI and the committed hashes. The [installation matrix](ci-workflow-testing.md#installation-boundaries) separates developer extras from CI, capture and production. Use a fresh environment and run `python -m pip check` with its interpreter after installation. If a matching wheel is unavailable, stop and review the target and lock rather than allowing a source build.

### Windows (PowerShell)

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --require-hashes --only-binary=:all: -r requirements-lock.txt -r requirements-windows.txt
```

### macOS and Linux

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --require-hashes --only-binary=:all: -r requirements-lock.txt
```

## Default F5: local PostgreSQL

Select **Django: Request Hub (Local)** once and press **F5**. The first profile uses `.env.local` only, requires loopback PostgreSQL and runs without Django's reloader for predictable breakpoints. Open <http://127.0.0.1:8000/>. A fresh database contains no production accounts.

For native Windows auto-start, use a dedicated per-user PostgreSQL installation under `%LOCALAPPDATA%\RequestHub\postgres` with `pgsql\bin\pg_ctl.exe` and an initialized `data` directory. Keep this directory private. The prelaunch task starts that cluster on `127.0.0.1:55432` only when stopped and the configured port matches. Stopping Django leaves PostgreSQL available. To stop it separately, run `& "$env:LOCALAPPDATA\RequestHub\postgres\pgsql\bin\pg_ctl.exe" -D "$env:LOCALAPPDATA\RequestHub\postgres\data" stop` in PowerShell. Other installations must already be running. F5 never installs PostgreSQL, creates databases or runs migrations; see [local setup](#configure-an-isolated-development-database-optional).

## Run with live Azure PostgreSQL (no Docker)

In **Run and Debug**, explicitly select **Django: Request Hub (Live Azure, auto-reload)** and press **F5**. Stop an existing debug session first if it is using port 8000. The app runs at `127.0.0.1:8000` using the existing Azure PostgreSQL database; this profile does not create Azure resources or use Docker. It reads `DB_HOST`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`, optional `DB_PORT`, and optional `DB_SSLROOTCERT` from the ignored `.env`. It verifies the Azure hostname and TLS certificate using the configured CA file or the `certifi` trust store. It does not import deployment email, telemetry, or signing settings from that file.

Only connection timeouts retry once (15 seconds per attempt). If both time out, check VPN, network routing and Azure firewall access. The launcher never falls back to local data. Select Local again after live debugging; VS Code remembers the last profile.

To have the active [localhost tab](http://localhost:8000/) refresh when you save Python, templates, CSS, or JavaScript, install the optional preview package after the runtime dependencies, then restart F5:

```powershell
.\.venv\Scripts\python.exe -m pip install --require-hashes --only-binary=:all: --no-deps -r requirements-live-preview.txt
```

The last localhost tab you opened or refreshed is the one that updates. This is a full refresh and may discard unsaved form input; pages returned directly by a form submission are not automatically reloaded. Without the package, Django still restarts after Python edits, but you need to refresh the page yourself. Browser refresh is not installed in production.

Startup and each Python reload check migration history and required model columns in a read-only transaction. The debugger never applies migrations. Once the server starts, **sign-in and other app actions can write to production**. Use an isolated database for testing, and never run tests or `manage.py migrate` with live credentials.

If the live schema is behind your checkout, the same profile can temporarily run a verified release snapshot. When `.venv\request-hub-f5\release.json` is present, the launcher uses the Git export under that directory named by the manifest's `revision`, with the manifest's explicitly verified extra migration records for that revision. Credentials still come from the workspace `.env`. Auto-reload watches the running copy, so edits in the main checkout do not appear in this session. The [local release endpoint](http://127.0.0.1:8000/release/) reports the running revision.

To switch back once the checkout matches the live schema, stop debugging. Remove the local `release.json` if Azure has no extra migration records. If the manifest lists previously verified legacy records that Azure still has, replace its `revision` field with `"source": "workspace"` and keep `historical_migrations` unchanged. Press F5 to run and reload your workspace files. The preflight still blocks unknown migration records, pending migrations, and missing columns. The normal release workflow, not the debugger, applies any required migration.

### Local Management preview on a pinned release

The F5 launcher can display a reviewed Management layout without changing the pinned application or its database. Only the matching `.venv/request-hub-f5/previews/<full-revision>/` directory is used. It must contain exactly `templates/hub/management.html` and `static/hub/management.css`. Keep these local copies compatible with the pinned view and review their differences against the pinned files before using them. The launcher prints **Local Management preview active** on startup. It still runs the normal schema check. Rename the preview directory and restart F5 to disable it.

The Combined Sign-In Logs preview for `73965ca033` looks up the displayed rows’ recorded public IPs at render time. It keeps the original search fields and **Source not recorded** label. Locations describe the network at lookup time, not a device’s historical position. Localhost, private and other non-public addresses have no public city estimate. Expand a private or non-public address for an explanation of shared gateways. A repeated IP alone identifies neither a person nor a device. An unmatched address and an unavailable database have separate explanations. No sign-in IPs leave the machine for lookup, and no results are written to Azure. The debugger itself is still live-connected.

Restart F5 after launcher changes, then refresh Management. The pinned collector does **not** use the workspace resolver. Its rows cannot show whether a forwarding header was ignored. Verify collection with isolated workspace tests and the [staged ingress checks](azure-app-service-deployment.md#sign-in-logs-client-address-and-approximate-location), not by signing into the live-connected debugger.

Download the [DB-IP City Lite MMDB](https://db-ip.com/db/download/ip-to-city-lite), decompress it and verify the extracted file against the published checksums. With F5 stopped, place it at `.venv/request-hub-f5/dbip-city-lite.mmdb` **outside** the revision’s preview folder and restart F5. Replace it monthly. The reader opens on the first public IP and is reused until restart. The ignored preview files and database survive F5 restarts but not a virtual environment rebuild. They are not shipped in releases.

In the local Management template, load `preview_locations`, use `{% network_location log.ip_address as location %}` once per displayed row and render `location.label` in both the summary and expanded details, with `location.detail` in the latter. Use `{% if location.hide_ip or not log.ip_address or log.ip_address == 'unknown' %}` for the **Client IP unavailable** branch. Link-local addresses such as `169.254.129.1` remain in the detail, never as a public client IP. Keep a visible [IP Geolocation by DB-IP](https://db-ip.com/) link on pages displaying estimates ([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)).

Restart F5 after updating the launcher and local overlay. The launcher clears inherited `TRUSTED_PROXY_CIDRS` because the browser connects directly to the loopback server. Expect `127.0.0.1` or `::1` and **Localhost**, not an internet address. Verify [App Service forwarding](azure-app-service-deployment.md#sign-in-logs-client-address-and-approximate-location) in isolated staging, not by signing into a live-connected debugger.

### Optional browser network estimate in workspace F5

The normal sign-in address remains **Localhost**. With a compatible workspace and database through `accounts.0037_signinlog_browser_estimate`, an optional checkbox lets the browser add its own public network estimate to a new successful or failed attempt. The pinned template preview cannot enable collection. Never apply migrations through live debugging or test against the shared database.

Configure the [first-party observer](azure-app-service-deployment.md#optional-first-party-observer-for-f5) first. For the isolated **Django: Request Hub** profile, put the following in the ignored `.env.local` and replace the example deployment and public key. For workspace auto-reload, provide these values in the debugger process environment before starting VS Code, not the live database `.env`. Keep `TRUSTED_PROXY_CIDRS` empty locally.

```dotenv
SIGN_IN_F5_ENABLED=true
SIGN_IN_F5_ORIGIN=http://127.0.0.1:8000
SIGN_IN_F5_OBSERVER_URL=https://observer.example
SIGN_IN_F5_PUBLIC_KEY=<base64 of the deployment's raw 32-byte Ed25519 public key>
```

Restart F5 and open the exact configured origin. `localhost` and `127.0.0.1` are distinct origins. The checkbox starts unchecked for each attempt. If checked, the result page asks the deployment to observe the browser's connection, without sending login details. Authorized Management viewers can search the saved estimate and see its observation time alongside the original address. A shared gateway, VPN or browser proxy can affect the estimate. It is not a device location.

No JavaScript, a blocked request, a required account redirect, a closed tab, a process restart or a missed 60-second window can leave the estimate blank. The login result is unaffected. The local workflow uses a single-process transient cache. No background tracking or historical update runs. Set `SIGN_IN_F5_ENABLED=false` and restart to stop offering the option. Existing estimates follow the sign-in log's retention and access rules.

## Optional device location at sign-in

Use the current revision, not a pinned preview. The live F5 launcher checks the Azure schema and disables dotenv loading. Do **not** migrate a shared database for a local preview. Use a disposable PostgreSQL database for tests or wait for the approved `accounts.0038_signindevicelocation` release. After privacy approval, set these variables in the launch environment and restart the server:

```powershell
$env:SIGN_IN_DEVICE_LOCATION_ENABLED = 'true'
$env:SIGN_IN_PLACE_DB = ''
$env:SIGN_IN_MAP_MBTILES = ''
```

For the initial coordinates-only rollout, both paths must also be blank in any loaded dotenv file. This skips geographic lookup. The consent notice and expanded reading describe coordinates, accuracy radius and capture time without geographic placeholders. To test optional offline enrichment separately, set the corresponding path to each approved pack's absolute filename. The notice then identifies which extra details may be shown.

Use HTTPS or a trustworthy loopback origin in a browser that allows geolocation. A webview or OS policy can deny access. The **Share / Not now** prompt appears once after a successful web sign-in, independently of the F5 public-IP checkbox. Share requests one fresh position, not continuous tracking. Browsers and operating systems may use their own location providers. Access remains available on decline, denial, timeout or failure. All authorized Sign-In Logs viewers can see the reading until the sign-in log is deleted, potentially indefinitely. Disabling the flag stops new offers, not access to previously stored readings.

### Prepare the Philippines map files

No data is bundled. Obtain permission to store and display both datasets locally. Use a licensed WGS84 GeoJSON FeatureCollection of city/municipality Polygon or MultiPolygon boundaries (longitude, latitude), with `name`, optional `province` or `region`, and `country` (defaults to Philippines). Use `--name-field`, `--province-field`, `--region-field` or `--country-field` for other property names. Use simplified boundaries within the reader limits of 100,000 points and 4 million serialized characters per feature. Supply a matching raster MBTiles file with indexed `tiles(zoom_level,tile_column,tile_row,tile_data)`, Web Mercator, TMS rows, 256×256 PNGs. Its `metadata(name,value)` must include `format=png`, `version`, `attribution`, `minzoom`, `maxzoom` (0–22) and should include `bounds` as west,south,east,north. Supply plain text attribution meeting the licence. Do not scrape public map tiles.

```powershell
.\.venv\Scripts\python.exe scripts\build_sign_in_places.py places --input D:\packs\ph.geojson --output D:\packs\ph.places.sqlite --version 2026.12 --attribution 'Replace with the licensed source credit'
.\.venv\Scripts\python.exe scripts\build_sign_in_places.py validate --places D:\packs\ph.places.sqlite --map D:\packs\ph.mbtiles --json
Get-FileHash D:\packs\ph.places.sqlite,D:\packs\ph.mbtiles -Algorithm SHA256
```

Build into a new directory outside source control, check supplier hashes and licence, record output hashes, and verify known points and zoom coverage. Validation samples tiles, not every coordinate. Mount both files read-only outside public paths. The app resolves a locality and renders a static map only when an authorized viewer expands **Management → Sign-In Logs → IP & location**. The label describes the pin centre, not a verified street address; it may change with the installed pack. Missing or ambiguous places and incomplete map coverage are reported separately. Coordinates, capture time and accuracy remain available without either file. IP estimates never substitute for a position.

For verification on **isolated test settings only**, set `RUN_DEVICE_LOCATION_BROWSER_TESTS=1` with Playwright Chromium available. Run `python manage.py test accounts.test_device_location accounts.test_device_location_browser hub.test_activity_location hub.test_offline_location --settings=request_hub.settings_ci`. Confirm database isolation first; the CI settings alone do not provide it.

## Configure an isolated development database (optional)

Use any PostgreSQL instance listening on loopback with the required development database and user. On Windows with Docker Desktop, start the existing development container with `docker start request-hub-vscode-postgres`. For a fresh Docker setup, choose a local-only password and run the following once:

```powershell
$password = Read-Host 'Choose a local PostgreSQL password' -AsSecureString
$env:POSTGRES_PASSWORD = [System.Net.NetworkCredential]::new('', $password).Password
try {
    docker run --detach --name request-hub-vscode-postgres --restart unless-stopped `
        --publish 127.0.0.1:55432:5432 --volume request-hub-vscode-pgdata:/var/lib/postgresql/data `
        --env POSTGRES_DB=request_hub_local --env POSTGRES_USER=request_hub_dev --env POSTGRES_PASSWORD postgres:16-alpine
} finally {
    Remove-Item Env:POSTGRES_PASSWORD
}
```

Create an ignored `.env.local` with these settings, or keep the file already provisioned for this checkout. Use the same database name, role, and password chosen when the database was created. Generate a local Django signing key with `python -c "import secrets; print(secrets.token_hex(32))"` and keep it on one line. Do not copy deployment settings into this file.

```dotenv
DJANGO_DEBUG=True
DJANGO_SECRET_KEY=<generated local key>
DJANGO_ALLOWED_HOSTS=127.0.0.1,localhost
DJANGO_PUBLIC_BASE_URL=http://127.0.0.1:8000
DB_HOST=127.0.0.1
DB_PORT=55432
DB_NAME=request_hub_local
DB_USER=request_hub_dev
DB_PASSWORD=<local database password>
DB_SSLMODE=disable
```

Use `DB_SSLMODE=disable` only for a loopback database without TLS. Do not store application sign-in passwords in `.env.local`.

## Apply local migrations and start Django

From the activated virtual environment, explicitly load `.env.local` before running management commands. The following checks the database address before invoking Django and prevents automatic loading of `.env`:

```shell
python -c "import os, runpy; from dotenv import dotenv_values; config = dotenv_values('.env.local', interpolate=False); required = ('DB_NAME', 'DB_USER', 'DB_PASSWORD', 'DB_PORT', 'DJANGO_SECRET_KEY'); config.get('DB_HOST') == '127.0.0.1' and all(config.get(key) for key in required) or exit('Configure .env.local first'); os.environ.update(config); os.environ['PYTHON_DOTENV_DISABLED'] = '1'; runpy.run_path('manage.py', run_name='__main__')" migrate
```

For isolated development in VS Code on Windows, select **Django: Request Hub (Local)** and press **F5**. To start outside VS Code, replace `migrate` at the end of the command with `runserver 127.0.0.1:8000`. If a local server is already listening on port 8000, use it or stop it before launching another copy.

Open <http://127.0.0.1:8000/>. Check <http://127.0.0.1:8000/readyz/> if sign-in is unavailable, and rerun local migrations after pulling schema changes. The supplied launch configurations show **App Version dev** when `APP_VERSION` is unset. Restart Django after changing the local environment.

## Private upload intake (local, not enabled on routes)

The [intake service](../hub/quarantine_storage.py) is for isolated tests with synthetic data only. No URL or global upload handler calls it. Leaving either `DJANGO_QUARANTINE_ROOT` or `DJANGO_QUARANTINE_RECOVERY_ROOT` blank disables intake. Setting both does **not** switch live uploads to quarantine. Never test against the live Azure database.

- Use two pre-created, disjoint absolute directories outside the project, media, static roots, web serving paths and backup/export jobs. No links or shared writable parents. Recovery JSON uses the recovery directory only. Use mode `0700` on POSIX or equivalent restricted Windows ACLs. Do not use ephemeral container storage. Before rollout, verify encrypted durable storage, restricted service access and deletion across all copies.
- Call `accept_upload` for a single multipart POST (or an explicitly selected file-only PUT) **before** any access to the body, POST data or files and outside application transactions. Supply a trusted field name, purpose, server-derived target ID and revision, and an authorization callback that checks current access for that actor and operation. The optional registration callback can bind the receipt in the same database transaction. Check access again at processing time. A future integration must preserve CSRF checks, bound upstream request buffering and coordinate multi-file submissions. Never retry via ordinary media storage.
- JPEG, PNG and WebP images are limited to 5 MiB each, `.xlsx` to 10 MiB and JSON to the configured backup limit (25 MiB fallback). Allow up to 64 KiB extra multipart overhead. Suffix and prefix checks are admission filters, not format validation or malware detection. No file is returned in `request.FILES`.
- The ledger reserves capacity before writing: five files per owner across purposes, 100 files and 250 MiB total, including outstanding reservations. An exclusive opaque file receives streamed bytes. A committed `pending` row with version, SHA-256 and actual size is the durable work item; `receiving` rows are never jobs. Interrupted writes release their reservation only after safe cleanup. A crash or uncertain outcome can leave a reservation for reconciliation. Do not delete these records or reverse the schema with outstanding files.
- Unused submissions expire 24 hours after reservation. Deletion requires an explicit [maintenance pass](#quarantine-maintenance-local-only). No scanner or cleanup scheduler is enabled here.

### Trusted upload decisions (local only)

Migration `0073` adds a definitive verdict, a one-to-one source link for transformed images and private scan events excluded from application recovery. Do not reverse it with outstanding work. The [worker](../hub/quarantine_worker.py) is a library, not a running service. Tests use a fake scanner or the [simulated ClamAV contract](#private-clamav-contract-simulation-only).

- Construct the worker only in trusted code. The adapter must authenticate the configured provider, policy and fresh correlation ID before returning a typed result. Never pass a browser verdict or accept a client-selected adapter. A future adapter must bound time and resource use. Overlapping attempts can scan twice; only one matching transition commits. Conflicting definitive results before use block release for review.
- Supply a server-side authorization callback that locks the current target and checks the active owner, operation, revision and permissions in the worker transaction. Calls start outside application transactions. Scanning and side-effect-free validation run outside locks; the worker rechecks identity and authority before committing. A `True` scan return means a decision changed, **not** that content is usable.
- A clean original permits separate validation. Return `False` for invalid input, `True` for valid unchanged input, or fully validated image bytes. Changed output uses another quota slot, inherits the original deadline and requires its own scan. Only that output becomes ready; never transform it again. Keep the original and output together until use or cancellation.
- Consume using the original receipt and an authorized same-database callback. Use only the supplied immutable bytes. Raise on failure so the change and consumption roll back together. External effects are not covered. Imports and recovery still require explicit authorized user action; this library has no publication, import or restore entry point.

### Quarantine maintenance (local only)

Use only synthetic files and a disposable database. **CI settings alone do not isolate the database.** Migration `0074` records retries, storage ownership and cleanup progress. Private directories must have stable device/file identifiers and exclusive trusted writers. Pre-migration rows without ownership evidence require operator reconciliation; do not infer ownership from a name or release their quota manually.

- `python manage.py process_quarantine` reports aggregate JSON without changing files, attempts or events. `alert` flags pending work aged 15 minutes or more, exhausted retries, restricted review, cleanup failure or storage errors observed during processing. No external alert is sent.
- `python manage.py process_quarantine --apply` performs one cleanup pass. The command has no scanner configured and spends no scan attempts. The [lifecycle service](../hub/quarantine_lifecycle.py) accepts an explicitly supplied trusted worker in tests. A pass reserves each due attempt before scanning. Retry delays are 1, 2, 4, 8, 16, 32 and then 60 minutes, up to 28 total attempts. Exhausted receipts remain unavailable until expiry.
- The next applied pass removes rejected, cancelled and consumed files, retaining their status until the 24-hour deadline. At expiry, reconcile abandoned reservations and unconsumed files and remove resolved work records. Prune scan events at 30 days. These are pass-based deadlines, not scheduled jobs.
- Cleanup verifies the private root, file identity and registered digest, records deletion intent and retries interrupted pairs together. Unexpected missing or replaced files keep capacity reserved and raise an aggregate alert. Do not sweep unrelated files, override a failed check, or reverse the migration with outstanding work. Storage replicas, encryption, access controls and independent lifecycle copies still require operational verification.

### Private upload status (test-only routes)

The [status view](../hub/views/quarantine.py) is mounted only by the [isolated tests](../hub/test_quarantine_status.py). No application URL, upload form or permission policy changed. GET returns a non-cacheable status fragment, not file content. Only the active submitter with current operation and target permission can see it. Missing, inaccessible, receiving and derivative IDs return the same unavailable response. After the deadline, submit again; a completed cleanup pass may already have removed the receipt.

- Bind a trusted worker and server-side callbacks by purpose. Its authorization function must be safe for a read-only status request and check the target revision in both the lookup and the worker transaction. Checking status never requests a scan, reads private bytes or changes a decision. An image can finish checks without being published. A transformed image waits for its own scan.
- Only ready workbooks and backups with a configured handler offer a CSRF-protected resume POST. The worker rechecks authority, binding, expiry and private bytes before invoking `handler(receipt, data)` once in the consumption transaction. Raise on failure to roll back. Do not initiate external effects. Tests use synthetic handlers only. Real workbook validation and import, and backup validation and expiring preview with separate restore confirmation, require their own integrations.

### Private ClamAV contract (simulation only)

The [adapter](../hub/scan_provider.py) has no live connector, coverage service, settings switch or production wiring. [Contract tests](../hub/test_scan_provider.py) simulate Linux peer credentials and a local daemon entirely in memory. They do not install ClamAV, open a scanner socket or examine real uploads. The project team approved only local development with synthetic data and no new spending.

- The adapter verifies the content digest and configured byte cap before connecting. A trusted connector would have to bind a fresh local stream to each version and correlation ID. Only a Linux Unix socket matching the pinned daemon process and non-root user is accepted. Unsupported platforms fail closed. Never fall back to TCP. The [ClamD protocol](https://docs.clamav.net/manual/Usage/ClamdProtocol.html) receives only bounded `INSTREAM` chunks, not filenames, paths or receipt metadata.
- A single deadline covers connection, streaming, bounded reply and evidence retrieval. The connector and coverage source must enforce their remaining time budgets. The worker authenticates the resulting opaque ticket once, immediately on the same thread. No raw daemon response or signature name enters decision events.
- A bare `stream: OK` cannot establish completeness. `ClamAVCoverage` is a requirement for a trusted, independent local evidence source, **not** an API provided by stock clamd. It must establish matching content, version, correlation, policy, definition freshness, supported input and a complete scan without skips or exceeded limits. Never synthesize that evidence from the request or the response in a real worker. Missing, incomplete, ambiguous or stale results leave the file private. No real source has been qualified.

### Profile photo quarantine (test-only routes)

The [self-service photo workflow](../accounts/profile_quarantine.py) is mounted only in [isolated tests](../accounts/test_profile_quarantine.py). The existing profile form still accepts photos directly and is **not protected by this path**. Ordinary edits now leave the stored photo untouched instead of decoding it or saving a stale copy. The existing form still handles explicit upload and deletion.

- Migration `accounts.0035` adds one current revision and a fingerprint of the expected media key per participating account. No photo bytes or form values are stored there. Do not reverse it with outstanding work. Registration and supersession commit together; a failed submission does not cancel the previous request.
- The isolated handler requires an active signed-in submitter and normal CSRF checks. Use a multipart PUT with the CSRF header and only `profile_photo`. This keeps Django's POST parsing out of the path until the private handler is ready. An accepted upload returns a pending ID. Separate DELETE cancels the pending pair and removes the current photo. Neither operation replays other profile fields.
- Dispatch only photo work to `ProfilePhotoWorker`, not the whole queue. Scan the original, then normalize using the existing 16-million-pixel limit, square crop and maximum 512 px edge. Changed JPEG bytes require another scan. Publish once with the original receipt. The worker checks account eligibility, revision and current media key before swapping database-backed media in one transaction. Pending or rejected photos never count toward completion.

### Administrator photo quarantine (test-only routes)

The [isolated admin class](../accounts/admin.py) is registered only on a test site. Its user-change form excludes inline photos. A dedicated CSRF-protected multipart PUT or DELETE handles a single existing account. The normal Django admin remains directly editable and **does not yet quarantine uploads**. Request Hub’s separate management form has no photo field; it now saves only its account fields and any explicit password change, preserving newer avatars.

- The submitting staff member owns the receipt and its status, not the target user. Pass the issuing `QuarantinedUserAdmin` as `photo_admin` to the photo worker. The current site and user-change permissions apply even to staff editing themselves. An application admin role alone is insufficient. A worker without this policy leaves administrative work untouched.
- Both photo paths share one target revision. New requests and removals supersede pending originals and outputs across both paths. The worker locks actor and target in account-ID order, rechecks permissions and applies the cleared JPEG only to the intended profile. Administrative photo changes preserve the separate completion checkbox.
- Before activation, qualify the scanner, PostgreSQL concurrency, private storage and administrative workflow. Replace all direct upload entry points together, including the combined form, without falling back to unscanned processing.

### Changelog comparison quarantine (test-only routes)

The [comparison workflow](../hub/changelog_quarantine.py) is mounted only in [isolated tests](../hub/test_changelog_quarantine.py). The live editor still processes uploads directly. There is no new migration, scanner registration or scheduler.

- An active application administrator saves the release or per-change slot with both descriptions first. For evidence requiring exact revisions, the saved before and after revisions must match the parent and change. Send a CSRF-protected multipart PUT with only `before_image` and `after_image`, in either order. Both files count against the existing quotas (5 MiB each, 64 KiB total multipart overhead). Two pending IDs are returned only after both registrations commit.
- The ledger records two originals with distinct sides, a shared random identifier and a fingerprint of the saved slot. Only another accepted pair for the same slot supersedes them. The existing comparison stays visible to its previous audience. The uploader can check each ID through the owner-only status view; there is no manual publish action on that view.
- Dispatch only paired comparison work to `ComparisonWorker`. Call `scan` then `validate` on each receipt. A complete clean verdict permits format checks and full decoding of a static PNG, JPEG or WebP up to 16 million pixels. The bytes do not change. `publish` on either receipt checks both under lock and commits both database media files, their references and consumption together. Rejection cancels the partner; the next applied maintenance pass removes verified terminal files. Inconclusive scans stay private.
- The swap preserves other comparisons and draft intent. Only an opted-in automatic draft with complete required evidence can auto-publish. Before activation, coordinate concurrent editor saves, removals and automatic captures with this path, replace the direct upload controls, and verify PostgreSQL locking, scanner coverage and storage operations in staging.

With database isolation confirmed, run `python manage.py test accounts.test_avatar_crop accounts.test_profile_quarantine hub.test_quarantine hub.test_quarantine_storage hub.test_quarantine_worker hub.test_quarantine_lifecycle hub.test_quarantine_status hub.test_scan_provider hub.test_changelog_quarantine hub.test_changelog_quarantine_evidence hub.test_changelogs hub.test_changelog_evidence hub.test_changelog_automation --settings=request_hub.settings_ci`. Tests use temporary directories. Verify row locking and the full migration chain on disposable PostgreSQL before enabling any route.

### SQR workbook quarantine (test-only routes)

The [isolated SQR workflow](../hub/sqr_quarantine.py) is mounted only by [synthetic tests](../hub/test_sqr_quarantine.py). The live SQR editor still uses its original direct upload and background job. Do not point this workflow at an existing database: a successful resume **replaces the entire SQR table**.

- An active application administrator submits one `import_file` via multipart PUT with a CSRF header. Only a Django superuser with that role can replace protected SQRs, including historical protection. Intake binds the receipt to a fingerprint of submissions, history, undo and performance records. It neither opens the archive nor stores a confirmation for later use.
- Dispatch only SQR receipts to `SqrImportWorker.scan`. A complete clean scan permits the original submitter to see a confirmation checkbox and **Replace all SQRs**. GET never imports. The test-only status endpoint requires a CSRF-protected POST with exactly one `action=resume` and `confirm_overwrite=1`. No generic resume handler, automatic import or background thread is used.
- Only after confirmation does the [workbook reader](../hub/services/sqr_workbook.py) inspect the ZIP and XML and read the active worksheet. Limits: 10 MiB input, 256 archive members, 50 MiB expanded, 10,000 data rows plus one named header, 128 columns and 500,000 cells including sparse extents across worksheets. The reader also limits expanded text, rejects encrypted, macro-enabled and non-XML package content, and accepts the current export, 43/45-column legacy headers and positional legacy rows with a recognizable first SQR ID. Use a plain data workbook, not embedded objects or external workbook links.
- Parsing runs outside locks. Before replacement the worker verifies the original bytes, owner, current permissions, deadline and table fingerprint again. The [shared importer](../hub/services/sqr_import.py) commits rows and receipt consumption together. Invalid workbooks are rejected. A failed write rolls back and can be retried while the receipt remains eligible. After a stale snapshot, submit a fresh workbook. Only the existing live job publishes progress to cache.

Run `python manage.py test hub.test_sqr_delivery_contract hub.test_sqr_quarantine hub.test_quarantine_status --settings=request_hub.settings_ci` **only after confirming database isolation**. Before activation, rehearse PostgreSQL locking with overlapping imports and ordinary writes, assess snapshot and parsing costs at the limits, qualify the scanner and private storage, and replace the direct editor path. SQLite does not verify these operational properties.

### Recovery backup quarantine (test-only routes)

The [backup workflow](../accounts/recovery_quarantine.py) is mounted only by [isolated tests](../accounts/test_recovery_quarantine.py). Both live upload paths still validate directly. Do **not** test recovery against a shared database: even a preview performs a replacement dry run inside a rolled-back transaction, and confirmed restoration replaces covered hub records.

- Both test entry points accept a single `backup_file` (`.json`) by multipart PUT with a CSRF header. Use the separate private recovery root and `BACKUP_MAX_BYTES` (25 MiB default). Intake checks the prefix, not the backup format. No preview or parser runs during intake or scanning.
- Dispatch only backup receipts to `BackupWorker.scan`. A complete clean verdict allows the original active application administrator to choose **Continue to preview**. GET is read-only. A separate CSRF-protected POST with `action=resume` parses the verified bytes, then rechecks ownership, current permission, receipt, deadline and content. The target is a preview of the current hub, not an instruction to restore an upload-time snapshot.
- The existing recovery validator checks version 1 and 2 backups against current records. The 15-minute, owner-bound preview, success audit and receipt consumption commit together. Invalid backups are rejected without returning parser details. Failed writes roll back; check status before retrying. Quarantine cleanup removes the consumed file, not the database preview. Token expiry is not payload deletion; existing preview retention is unchanged.
- Restoration remains a distinct POST requiring the checkbox and exact `RESTORE` phrase. The existing restore service revalidates and commits a safety snapshot before replacement. Internal snapshots do not enter upload quarantine.
- For both backup versions, Django exports datetimes at millisecond precision. A sub-millisecond fraction can serialize as `.000Z` and return as `Z`. Only post-restore comparison of datetime fields treats those spellings as equivalent. Do not rewrite stored JSON or recompute historical checksums. Text, JSON, nonzero milliseconds and other record values still require exact matches.
- PostgreSQL recovery locks the audit and preview tables before the snapshot table. This lets pending writes finish deferred snapshot references while a restore waits. The [recovery tests](../accounts/test_recovery.py) exercise this order with two database connections; SQLite cannot verify it.

Run `python manage.py test accounts.test_recovery accounts.test_recovery_quarantine --settings=request_hub.settings_ci` **only with a verified disposable database, temporary storage and synthetic data**. CI settings alone do not isolate the database. Before activation, qualify the scanner, review preview retention and maximum-size processing, rehearse concurrent PostgreSQL recovery locks, and replace both direct upload paths without removing separate restore confirmation.

### Mixed-queue rollback rehearsal

Run `python manage.py test hub.test_quarantine_readiness --settings=request_hub.settings_ci` **only after verifying the database is disposable and all storage and integrations are isolated**. CI settings alone may still use the configured remote database. Do not use the running development server.

The [three drills](../hub/test_quarantine_readiness.py) stage a photo, two comparison images, an SQR workbook and a recovery upload under one owner's five-file limit. They use temporary private roots, simulated verdicts and a controlled worker clock. An empty test URL configuration closes intake and continuation; a maintenance pass with no worker reconciles files without spending retries.

- During an outage, check delayed status and unchanged destinations. Recreate workers, scan pending items and confirm that clearance alone changes nothing. Require explicit import and preview, release quota through verified cleanup, scan the changed photo and publish the comparison as a pair.
- Pause after clearance, deactivate the submitter and confirm no destination changes when processing resumes.
- Exhaust retries, expire all five reservations and verify cleanup, no replay and independent event pruning.

This simulates a worker restart in one process, not a host restart, real scanner, production pause control or image rollback. See the [operator runbook](./azure-app-service-deployment.md#upload-rollout-and-rollback-runbook) for the remaining gates.

## Project structure

- [accounts/](../accounts/) owns sign-in, account access, and profiles. [hub/](../hub/) owns requests, reporting, activity, and quotations.
- Add request endpoints in the relevant [view module](../hub/views/), preserve existing imports through the [view facade](../hub/views/__init__.py), and keep business rules in [services](../hub/services/).
- Shared presentation lives in [templates/](../templates/) and [static/](../static/). Regression suites live in the Django apps and [tests/](../tests/); operational tooling lives in [scripts/](../scripts/).

## Maintainer references

- [Environment variable template](../.env.example) and [container configuration](../docker-compose.yml). Compose starts the web service; it requires a separately reachable development PostgreSQL instance.
- [Azure deployment and app settings](azure-app-service-deployment.md) and [CI validation](ci-workflow-testing.md).
- [Browser test fixtures](unreleased-responsive-navbar-changelog.md#local-browser-checks) and [release changelog workflow](cd-workflow-testing.md#release-changelog).

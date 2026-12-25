# Testing Request Hub CI

## What this workflow does

The workflow is `.github/workflows/container-security.yml`, displayed as **Container Security** in GitHub Actions.

| Trigger | Result |
| --- | --- |
| Push to `master` | Full validation plus nonblocking screenshot preparation |
| Push to `dev` without a matching open master PR | Full validation |
| Push to `dev` with a same-repository master PR at the exact pushed SHA | Classification only; inspect the PR merge checks |
| Open, update, reopen, or edit a PR targeting `dev` or `master` | Run validation against the PR merge ref, including draft PRs; edits remain enabled for base-branch retargeting |
| Run workflow manually | Full validation on the selected branch |

Full validation includes **Classify CI event**, **Workflow and shell validation** (Actionlint, individual `bash -n` checks and ShellCheck), and the three heavy jobs: **Django Validation**, **Python dependency audit**, and **Build, scan, and publish SBOM**. Production Release verifies all five for the triggering master attempt.

There are no path filters. Application, template, and documentation changes all trigger CI on these branches. Runs for the same workflow/ref cancel superseded runs; a dev branch run cannot cancel its PR merge run. The read-only classifier checks open state, exact head/base repository and branch, and head SHA. An unavailable or malformed PR lookup falls back to full validation. If the classifier itself fails, the heavy jobs still attempt validation and the workflow remains failed rather than hiding that error. A lightweight successful dev routing run is **not** a passing PR validation signal; always inspect the PR's own checks. Master CI never skips heavy validation.

CI builds and scans a Docker image but does not push it to a registry or deploy the application. No production secrets are needed. PostgreSQL is disposable and uses CI-only credentials. The canonical public URL supports email-format assertions; it does not enable real email delivery or connect the database to production.

## Before opening a PR

**Actions > Dependency early warning** runs the strict audit daily at 05:17 UTC on the default branch. Run it manually against `dev` to check upcoming changes. Enable Actions failure notifications to receive warnings between PRs. This read-only workflow never publishes release evidence or triggers deployment. New advisories can still block an unchanged lock after an earlier successful run.

Run **Tasks: Run Task → Request Hub: PR preflight** in VS Code on Windows. The app environment runs two database-free checks: every hub model must have a recovery policy and both launch profiles must preserve the release version. The audit runs independently, even if Django fails. This is an early warning, not a replacement for the full PostgreSQL suite, container checks or GitHub's merge-ref validation.

With the app installed in `.venv`, set up the isolated audit interpreter once (repeat the install when the tooling lock changes). Use Python 3.12 like CI; the locked database driver does not provide a Python 3.14 wheel.

```powershell
python3.12 -m venv .venv\pr-audit
.\.venv\pr-audit\Scripts\python.exe -m pip install --require-hashes --only-binary=:all: -r requirements-tooling.txt -r requirements-windows.txt
.\.venv\pr-audit\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe scripts\pr_preflight.py --audit-python .\.venv\pr-audit\Scripts\python.exe
```

For a single check, run `python scripts/pr_preflight.py --django` in the app environment or `python scripts/pr_preflight.py --audit` in the tooling environment. Windows includes the additional Windows pins; Linux CI audits the runtime lock. The job summary distinguishes an incomplete scan from package findings and lists available fixes. A missing fix is still a failure.

## Workflow visualization

```mermaid
flowchart TD
	PUSH["Push to dev or master"] --> START["Container Security workflow"]
	PR["Open or update PR targeting dev or master"] --> START
	MANUAL["Manual run on selected branch"] --> START
	START --> ROUTE["Read-only event classification"]
	ROUTE -->|Full validation| WORKFLOW["Actionlint, Bash syntax and ShellCheck"]
	WORKFLOW --> RESULT
	ROUTE -->|Full validation| DJANGO["Django Validation<br/>Python 3.12 + disposable PostgreSQL 16"]
	ROUTE -->|Full validation| AUDIT["Python dependency audit<br/>pip-audit"]
	ROUTE -->|Full validation| BUILD["Build Docker image<br/>No registry push"]
	ROUTE -->|Dev push with matching master PR| PRCHECKS["Heavy branch jobs skipped<br/>Inspect separate PR merge checks"]

	DJANGO --> CONFIG["Resolve hashed wheels, install and pip check<br/>Django and production-security checks"]
	CONFIG --> MIGRATIONS["Check for missing migrations"]
	MIGRATIONS -->|Pass| STATIC["Collect static files"]
	STATIC --> TESTS["Run full PostgreSQL test suite"]
	MIGRATIONS -->|Fail| BLOCKED["Job fails<br/>Later steps skipped"]

	BUILD --> SBOM["Generate SPDX SBOM"]
	SBOM --> TRIVY["Trivy scan<br/>Fixable HIGH/CRITICAL findings fail"]
	TRIVY --> REPORTS["Upload generated reports<br/>SARIF to code scanning when permitted<br/>SARIF and SBOM artifacts: 14 days"]

	TESTS --> RESULT["Overall CI status"]
	AUDIT --> RESULT
	REPORTS --> RESULT
	BLOCKED --> RESULT
	RESULT -->|All jobs pass| GREEN["Checks pass<br/>Eligible for required-check approval"]
	RESULT -->|Any job fails| RED["Fix on dev and push again"]
	RED --> PUSH
```

When full validation is required, the three heavy jobs run independently after classification. Any failed job makes CI fail, including a build or scanner error. Upload steps can still preserve files after a failure but cannot turn that failure into a pass. Reports are uploaded only when they exist; fork PRs skip the privileged code-scanning upload. Production deployment and image publishing are not part of this workflow.

## Installation boundaries

Use CPython 3.12, public PyPI and committed SHA-256 hashes. Bootstrap pip comes from the selected interpreter/image; only the tooling lock explicitly pins pip (26.3). Record `python -m pip --version` when reproducing. Keep environments separate.

| Consumer | x86-64 target | Required input | Wheel preflight, 2026-12-19 |
|---|---|---|---|
| Runtime image | Alpine 3.24, Python 3.12.16 | `requirements-lock.txt` | 52/52 |
| Django tests | Ubuntu 24.04 | runtime + `requirements-ci.txt` | 52 + 1 |
| Audit / lock tools | Ubuntu 24.04 | `requirements-tooling.txt` | 35/35 |
| Screenshot capture | Ubuntu 24.04 | `requirements-changelog-capture.txt` (includes runtime) | 55/55 |
| Release decoder | Ubuntu 24.04 | `requirements-evidence.txt` | 1/1 |
| Local only | Windows | runtime + `requirements-windows.txt`, optionally `requirements-live-preview.txt` | 52 + 2 + 1 |

CPython 3.12.14 / pip 26.2.1 dry runs verified compatible hashed wheels. Windows used full resolution. Cross-target checks used `--no-deps` against every explicitly locked package with musllinux 1.1/1.2 or manylinux through glibc 2.39. They do not replace native clean installs, `pip check` or Linux image smoke tests. Other architectures and macOS were not tested.

Repeat on each native target in a disposable environment: `python -m pip install --dry-run --ignore-installed --only-binary=:all: --require-hashes -r requirements-lock.txt` (substitute the row's lock combination). On a missing wheel, stop; obtain a reviewed compatible pin or an approved isolated build process. Never remove hashes or enable a general source fallback.

### Dependency coverage at release

The existing runtime audit must succeed. An unsuccessful, missing or skipped audit cannot issue a passing record. The job summary lists lock SHA-256 values; the release workflow reconstructs that record from the exact trusted revision after verifying upstream jobs. `passed` applies to the runtime lock only. CI helpers, tooling, capture, decoder and unfixed image items are **pending**, not reviewed or waived. Windows and preview extras are development-only. This does not introduce an exception list, expand advisory providers or require manual approval. A tool outage is not evidence of a clean result; use step diagnostics to distinguish it from a policy failure.

Both workflows use full upstream action commits with the prior tags in comments. For updates, review the upstream owner, release, commit and inputs; verify the resolved commit and keep the comment current. Retain weekly Dependabot checks. The fast gate includes the offline scan report, dependency record, image identity and workflow contract tests. Run `python -m unittest discover -s scripts -p test_workflow_steps.py` to exercise the gate with Bash, Python and Node on PATH.

## Reproducible dependencies and added validation

Runtime dependencies in `requirements-lock.txt` now include the complete transitive dependency set and hashes. The Docker build, Django CI, and audit enforce those hashes. `requirements-ci.txt` is generated from `requirements-ci.in`; `requirements-tooling.txt` from `requirements-tooling.in` pins audit and lock-generation tools. The capture lock includes the runtime lock plus Playwright, so capture and runtime use consistent dependency versions. `requirements-evidence.txt` pins only the imagesize header reader needed by release import. On Windows, also install `requirements-windows.txt` with the runtime/test or capture locks: it hash-pins the Windows-only `tzdata` and `colorama` transitive dependencies omitted by a Linux resolver. Use Python 3.12 for supported local reproduction. For Windows Node-based test subprocesses, set `$env:PYTHONUTF8='1'` so stdin uses the same UTF-8 encoding as Linux CI. Never install tooling or Playwright in the production image.

Keep the runtime lock named `requirements-lock.txt`. Dependabot collects `.txt` and `.in` pip manifests for the root dependency graph. Both the capture input (`-r`) and the evidence constraint (`-c`) need the lock in that collection.

Regenerate on Linux Python 3.12 using the pinned tooling, not a Windows or newer-Python resolver. Use a Debian-based environment for Playwright (Alpine has no supported Playwright wheel). Existing locks seed the resolver; do not use `--upgrade` for unrelated changes:

```text
python -m pip install --require-hashes --only-binary=:all: -r requirements-tooling.txt
python -m piptools compile --generate-hashes --allow-unsafe --strip-extras --no-emit-index-url --no-emit-trusted-host --output-file requirements-lock.txt requirements.txt
python -m piptools compile --generate-hashes --allow-unsafe --strip-extras --no-emit-index-url --no-emit-trusted-host --output-file requirements-ci.txt requirements-ci.in
python -m piptools compile --generate-hashes --allow-unsafe --strip-extras --no-emit-index-url --no-emit-trusted-host --output-file requirements-tooling.txt requirements-tooling.in
python -m piptools compile --generate-hashes --allow-unsafe --strip-extras --no-emit-index-url --no-emit-trusted-host --output-file requirements-changelog-capture.txt requirements-changelog-capture.in
python scripts/split_capture_lock.py
python -m piptools compile --generate-hashes --allow-unsafe --strip-extras --no-emit-index-url --no-emit-trusted-host --output-file requirements-evidence.txt requirements-evidence.in
python -m piptools compile --generate-hashes --allow-unsafe --strip-extras --no-emit-index-url --no-emit-trusted-host --output-file requirements-windows.txt requirements-windows.in
```

### Security release note: strict runtime audit

The temporary Pillow exceptions for #185 and #187 are retired. They never patched CVE-2026-137940. No PR number, merge message or deadline can waive a finding. The required **Python dependency audit** job must pass, and production evidence requires exactly one successful **Audit locked dependencies (strict)** step for the same revision and attempt. Historical exception evidence is not accepted. Pillow is no longer installed. ImageMagick handles decoding and is covered by OS updates and container scans, not pip-audit. Regenerate affected locks and rerun CI when Python dependencies change.

### Maintenance release note: dependency integration on dev

Previously, only pull requests into `master` triggered Container Security. Pull requests into `dev` now run the same Django, dependency audit, and container/SBOM checks before integration. The current Python updates inherit runtime hashes from the shared lock while keeping Playwright in the capture lock. Production releases still require a validated `master` push. Future Dependabot destinations are unchanged.

### Maintenance release note: weekly dependency updates

Previously, separate Python and GitHub Actions PRs accumulated and runtime updates left copied screenshot pins stale. Dependabot now groups weekly version updates by ecosystem; security updates remain separate. Screenshot installs inherit the runtime lock directly. After compiling the capture environment, run the split command above before committing: it verifies the shared pins and hashes, then keeps only capture-specific packages beside the include. Runtime-only updates no longer require copying hashes. Run `python -m unittest discover -s scripts -p test_dependency_policy.py` and verify the combined install with `python -m pip install --dry-run --ignore-installed --require-hashes --only-binary=:all: -r requirements-changelog-capture.txt` on Linux Python 3.12.

The additional **Workflow and shell validation** job uses digest-pinned Actionlint and ShellCheck containers. Both image jobs now run `bash scripts/smoke-container.sh IMAGE FULL_REVISION` against uniquely named, disposable PostgreSQL/container/network resources. The helper checks production configuration, applies migrations to that disposable database, and verifies actual Gunicorn startup, revision, liveness, readiness, login, and image-packaged static assets. Only the loopback port is published; no production settings or database are used. Cleanup removes only resources created by that invocation and failures fail image validation.

Dev pushes and PRs receiving full validation run `python scripts/capture_release_changelog.py --check-coverage BASE_SHA` against the previous push or PR base through `HEAD`. Use a full commit SHA and full checkout. This browser-free advisory check writes no manifest. Resolve missing UI recipes or supply exact before/after evidence before promotion. A warning is not proof that Chromium can render the screen.

Trusted master pushes checkpoint evidence and retry transient failures up to three times. Exit `3` means only missing UI recipes remain; repeating the same capture cannot fix them. Missing evidence leaves notes in draft, not a failed deployment. See [the independent publication and retry procedure](cd-workflow-testing.md#preparing-screenshot-evidence).

The dependency policy tests require the runtime include (including `maxminddb`) and reject duplicate runtime pins. `ready_for_review` no longer repeats tests already run for a draft PR. `edited` stays enabled for base-branch retargeting: do not skip required jobs on edits in a way that can replace a failed merge check with a skipped-success signal.

## 1. Publish the correct workflow version

GitHub cannot run uncommitted local changes. First review the working tree:

```powershell
git branch --show-current
git status --short
git diff -- .github/workflows/container-security.yml README.md
```

Publish through your usual reviewed Git process. Work on `dev` for everyday CI testing. If you are currently on `master` or have unrelated changes, resolve how to transfer the intended changes to `dev` before switching branches or committing. Do not discard existing work or use `git add .` blindly.

Once on the intended branch, a selective commit can include:

```powershell
git add -- .github/workflows/container-security.yml README.md docs/ci-workflow-testing.md
git diff --cached
git commit -m "Add PostgreSQL-backed Django CI"
git push origin dev
```

Only use the last command when the commit is on `dev` and `origin` is the intended repository. These commands are instructions, not actions already performed by this guide.

## 2. Test the automatic dev trigger

1. Push the intended changes to `dev`.
2. Open https://github.com/lloydismael/RequestHub/actions.
3. Select **Container Security**.
4. Open the run for your commit. Confirm the event is **push**, the branch is `dev`, and the commit SHA matches your push.
5. Confirm **Classify CI event** completed. With no matching open master PR, **Django Validation**, **Python dependency audit**, and **Build, scan, and publish SBOM** must run. With a matching PR at the pushed SHA, those branch jobs are skipped; inspect the separate PR merge-ref run for all three validation results.

No pull request is required for this test. Do not push to `master` merely to test CI.

## 3. Test manual execution

1. Open https://github.com/lloydismael/RequestHub/actions/workflows/container-security.yml.
2. Select **Run workflow**.
3. Select `dev`, then select **Run workflow** again to submit.
4. Open the new run and verify the event is **workflow_dispatch** and the selected branch/commit is correct.

The workflow must exist with `workflow_dispatch` on the repository's default branch for the manual trigger to be available. The selected branch must also contain the workflow. If the button is missing, check the default-branch workflow, repository Actions settings, and your write permissions. Do not bypass branch protection to enable it; use the normal review process.

Re-running an old failed run tests that run's original commit, not your latest local edits. Start a new run on the updated branch instead.

## 4. Test the pull-request trigger

1. Open a pull request with **base: master** and **compare: dev** after publishing your changes.
2. Check the PR's **Checks** tab for all five validation jobs and confirm the event is **pull_request**.
3. Push an additional reviewed change to `dev` if you need to verify that PR updates rerun checks. Both a lightweight branch run and a full PR run are expected when the lookup matches. A lookup failure or stale PR SHA intentionally runs full CI twice rather than risking missing coverage.
4. Do not merge until required checks and review requirements pass. You do not need to merge simply to test the PR trigger.

GitHub normally tests the PR merge ref, so its checkout SHA can differ from the branch-head SHA. Verify the PR/run association rather than expecting those SHAs to match.

## 5. Inspect results

| Job | Expected checks |
| --- | --- |
| Django Validation | Dependency installation and `pip check`; Django configuration; production-security configuration; missing migrations; static collection; fast Node toast and mocked deployment regressions; full tests with PostgreSQL 16 |
| Python dependency audit | `pip-audit` completes without reported blocking vulnerabilities |
| Build, scan, and publish SBOM | Docker build succeeds; SPDX SBOM generated; Trivy finds no fixable HIGH/CRITICAL vulnerabilities; applicable uploads succeed |

Open each job, expand the first failed step, and read its original error. Later skipped steps are generally consequences, not separate root causes. Independent jobs can pass even if another job fails.

On the run summary, check **Artifacts** for `request-hub-trivy-results` and `request-hub-sbom`. They are retained for 14 days when generated. A Docker build failure produces neither report; their upload steps should be skipped without a missing-file error. A vulnerability finding should keep the run red while generated artifacts are still uploaded. Fork PRs skip the privileged SARIF upload but can retain report artifacts.

## Validation baseline and migration fix

Local implementation validation on October 21, 2026 confirmed a successful Docker build, Django configuration and production-security checks, static collection, and 246 passing tests against disposable PostgreSQL 16. This is not proof of a successful GitHub run or a current clean vulnerability scan.

The missing-migration check previously detected a display-label change from `Over` to `Overdue` for `SqrProjectPerformance.budget_health`, `schedule_health`, and `scope_health`. Migration `0049_alter_sqrprojectperformance_budget_health_and_more.py` now records those choices while preserving the stored value `over`. The local migration-state check reports `No changes detected` after adding it. Commit and push the migration before expecting the remote check to pass; older commits still lack it.

For future missing-migration failures, have the owning developer generate, review, and test the appropriate migration in the normal development environment, then commit it with the model changes. Do not edit historical migrations or disable the CI gate just to make the run green.

## Pipeline speed

Baseline from the `master` run on October 22, 2026: the Django Validation job took about 200 seconds, of which the test suite was 163 seconds. The other two jobs run in parallel and finish in under 70 seconds, so test time sets total CI time. Speed measures:

- **Fast password hasher for tests.** `python manage.py test --settings=request_hub.settings_ci` swaps PBKDF2 for MD5 (see `request_hub/settings_ci.py`). Hundreds of tests create users or log in, and PBKDF2 cost dominated runtime. The production-security checks still use the real settings. Never point a deployed process at `settings_ci`.
- **Serial tests.** Parallel execution was intentionally removed on November 6 after failed runs. Keep tests serial until the failure mechanism is reproduced and fixed. `tblib` remains available for controlled parallel investigation; old workstation timing comparisons below are historical, not the current CI command.
- **Docker layer cache.** The image build restores dependency layers from the GitHub Actions cache. Per-build values (`APP_VERSION`, `VCS_REF`, `BUILD_DATE`) are declared late in the `Dockerfile` so they no longer invalidate the dependency layers. `APK_REFRESH` receives the run ID so OS packages are upgraded on every build; Trivy still scans a fresh package set.
- **pip cache** for the Django and audit jobs.

Local measurement on the same 351 tests against disposable PostgreSQL 16: 203 seconds serial with PBKDF2, 63 seconds serial with the fast hasher, and 29-33 seconds with 4 parallel workers. A Docker rebuild with a new version and a source change dropped from 35-42 seconds to 6 seconds with warm layers. Compare these with the `Run application tests` and `Build image` step durations in a real run; the 4-vCPU public-repository runner will differ from a workstation.

To clear a suspected stale cache, delete the `request-hub-image` entries under **Actions > Caches**. Manual `docker build --no-cache` remains valid and still refreshes everything.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| No run after pushing | Changes actually pushed; branch is `dev`/`master`; workflow exists on that branch; Actions enabled; no skip-CI commit directive |
| Only two jobs | The remote branch still has the old workflow |
| PostgreSQL connection failure | Service startup/health logs and disposable database configuration, not production settings |
| Docker fails with missing `pg_config` | Runtime/dependency compatibility; the previous Python 3.14 PR tried to build the locked PostgreSQL driver from source |
| Dependency audit or Trivy fails | Review actual findings and compatible dependency/base-image fixes; do not weaken failure thresholds |
| SARIF permission error | Repository code-scanning availability and token permissions; report artifacts remain separate evidence |
| A run is cancelled | A newer run for the same workflow/ref superseded it |

## Measuring latency and duplicate work

Use `scripts/analyze_actions_runs.py` to analyze exported REST metadata without network access or third-party dependencies. The run input is a JSON array of REST run objects; the jobs input maps string run IDs to arrays of REST job objects. Store raw exports outside the repository. Example PowerShell export (replace `$out` with an existing private artifacts directory):

```powershell
$out = Join-Path $env:TEMP 'request-hub-actions'
New-Item -ItemType Directory -Force $out | Out-Null
$runs = @()
$jobs = @{}
foreach ($workflow in 'container-security.yml', 'production-release.yml') {
    $page = gh api "repos/lloydismael/request-hub/actions/workflows/$workflow/runs?status=completed&per_page=20" | ConvertFrom-Json
    foreach ($run in $page.workflow_runs) {
        $runs += $run
        $detail = gh api "repos/lloydismael/request-hub/actions/runs/$($run.id)/jobs?per_page=100" | ConvertFrom-Json
        $jobs[[string]$run.id] = @($detail.jobs)
    }
}
ConvertTo-Json -InputObject $runs -Depth 30 | Set-Content (Join-Path $out 'runs.json') -Encoding UTF8
ConvertTo-Json -InputObject $jobs -Depth 30 | Set-Content (Join-Path $out 'jobs.json') -Encoding UTF8
python scripts\analyze_actions_runs.py --runs (Join-Path $out 'runs.json') --jobs (Join-Path $out 'jobs.json')
```

Check every `gh` command's exit status before interpreting a capture. Fetch additional job pages if a run has more than 100 jobs. The analyzer separates total elapsed time (`updated_at - created_at`), time to the first job, individual job durations, and summed job execution. Summed parallel job time is **not** wall-clock time or billed minutes. Missing/incomplete jobs remain explicitly unknown; required-job coverage is checked against the known CI/release job names, not just timestamps for supplied records. Partial exports do not get complete execution totals or successful latency samples. Failed/cancelled runs and incomplete successes do not enter successful latency statistics. `validation` distinguishes full, partial, routing-only, and unknown CI runs so lightweight branch routing cannot artificially lower full-validation medians. `heavy_job_count` counts started, non-skipped validation jobs; skipped jobs contribute zero execution time. Nearest-rank p95 is reported only with at least 20 complete successful samples in a category. Matching push/PR SHAs identify duplicate candidates; PR merge SHAs can differ, so this count is a lower bound.

November 5, 2026 baseline, 20 completed Container Security runs: master push median **79.5s** (4 successful samples), dev push **83s** (3), dev PR **95s** (2). Five matching push/PR SHA groups occurred in this sample. These small groups do not establish p95 or prospective savings. Run 41909403539 lasted 885s but has zero accessible jobs/checks and no log; its cause remains unresolved, not a proven test timeout. Check workflow validation annotations, PR approval banners, and runner availability if it recurs.

## Checking scan coverage for one candidate

`analyze_actions_runs.py` now includes `expected_jobs`, `executed_jobs` and `ci_status` for Container Security. `validation: full` means the three distinct jobs started, not that they passed. A routing-only push is not a substitute for the PR run.

Use `scripts/scan_coverage.py` for an **offline, read-only** report. It reads an exported snapshot, never calls GitHub and does not inspect alerts. Choose the latest Container Security and default CodeQL runs for the same target and the latest successful **Scheduled** CodeQL run on `master`. GitHub default setup uses `event: dynamic` even for scheduled runs. Confirm the selection in Actions; never use a green older attempt instead of a newer failed one.

### Export metadata with PowerShell

Use a trusted GitHub CLI session with read access only. Select IDs from the repository's Actions history. Replace the example IDs for a new capture. Use `$pr = 123` for an open PR to `master`, or leave it null for a branch. Use the canonical repository name returned by GitHub. Keep snapshots outside the checkout.

```powershell
$repo = 'lloydismael/RequestHub'
$ids = @{ci = 50482522923; codeql = 50482522472; scheduled = 49772957871}
$pr = $null
$branch = 'master'
$file = Join-Path $env:TEMP ("coverage-{0}.json" -f [guid]::NewGuid())
function Read-Metadata($endpoint, $filter) {
    $json = rtk bypass gh api "repos/$repo/$endpoint" --jq $filter
    if ($LASTEXITCODE -ne 0 -or !$json) { throw "Incomplete export: $endpoint" }
    $json | ConvertFrom-Json
}
$snapshot = @{repository = $repo}
$refs = @('refs/heads/master')
if ($pr) {
    $snapshot.target = Read-Metadata "pulls/$pr" '{number,merge_commit_sha,head:{sha:.head.sha,ref:.head.ref,repo:{full_name:.head.repo.full_name}},base:{ref:.base.ref,sha:.base.sha}}'
    $snapshot.merge = Read-Metadata "git/commits/$($snapshot.target.merge_commit_sha)" '{sha,parents:[.parents[]|{sha}]}'
    $refs += "refs/pull/$pr/head", "refs/pull/$pr/merge"
} else {
    $tip = Read-Metadata "git/ref/heads/$branch" '.object | {sha}'
    $snapshot.target = @{branch = $branch; sha = $tip.sha}
    if ($branch -ne 'master') { $refs += "refs/heads/$branch" }
}
foreach ($key in $ids.Keys) {
    $path = "actions/runs/$($ids[$key])"
    $run = Read-Metadata $path '{id,run_attempt,name,status,event,path,head_sha,head_branch,run_started_at,updated_at,conclusion,repository:{full_name:.repository.full_name},head_repository:{full_name:.head_repository.full_name},pull_requests:[.pull_requests[]?|{number,head:{sha:.head.sha},base:{sha:.base.sha}}]}'
    $snapshot[$key] = $run
    $snapshot["${key}_jobs"] = Read-Metadata "$path/attempts/$($run.run_attempt)/jobs?per_page=100" '{total_count,jobs:[.jobs[]|{run_id,run_attempt,name,status,started_at,completed_at,conclusion,steps:[.steps[]?|{name,conclusion}]}]}'
}
$items = foreach ($ref in $refs) {
    $encoded = [uri]::EscapeDataString($ref)
    $lines = rtk bypass gh api "repos/$repo/code-scanning/analyses?ref=$encoded&per_page=100" --paginate --jq '.[] | {ref,commit_sha,created_at,analysis_key,category,tool:{name:.tool.name},error}'
    if ($LASTEXITCODE -ne 0) { throw "Analysis export unavailable: $ref" }
    foreach ($line in $lines) { $line | ConvertFrom-Json }
}
$snapshot.analyses = @{repository = $repo; complete = $true; items = @($items)}
ConvertTo-Json -InputObject $snapshot -Depth 12 | Set-Content -Path $file -Encoding UTF8
rtk python scripts\scan_coverage.py --snapshot $file
```

Use Python 3.12+ in the project environment. On PowerShell versions that automatically convert ISO strings to dates, use `ConvertFrom-Json -DateKind String` where available to retain the UTC offset. Stop on any collection error; do not mark a partial export complete. For over 100 jobs concatenate all pages from the same attempt, preserving `total_count`. If access is unavailable, omit the affected section or set `analyses.complete` to false; the affected coverage is unknown. Omit both `scheduled` fields when the schedule cannot be verified. Refresh the snapshot if the head, base, tested merge or attempts change.

### Interpret the report

- `scan_execution` covers the three CodeQL jobs, Python dependency audit and Trivy scan step. `publication` checks the three CodeQL categories at the PR head and Trivy at its tested merge (the branch SHA for branch runs). Match repository, workflow key, ref, commit and attempt job time window. Analysis metadata has no run ID: ambiguous duplicates are unknown. A fork's permitted `fork-artifact` exception requires a successful local scan, report artifact upload and matching PR head/base in the run metadata. If GitHub omits this linkage, keep the result unknown; never grant additional permissions. The exception never applies to master. A standalone dev push may have no CodeQL run; omit its two CodeQL fields rather than substituting another ref.
- `overall_ci` is the Container Security result. **All three dimensions matter.** `complete` indicates satisfying that dimension only, `failed` a recorded failure, `incomplete` unfinished/skipped/missing required work, and `unknown` missing or inconsistent evidence. A failed Django job still blocks a candidate with complete scans. Exit zero means a JSON report was generated, **not** release approval or absence of vulnerabilities.
- `scheduled_master` considers only a successful scheduled master run with all three publications. Older than eight days is `stale`; exactly eight days is `fresh`. Use `--as-of 2026-12-19T12:00:00Z` to replay a snapshot. Escalate stale or unverifiable evidence to the release owner. No notification, workflow or branch protection change is made.
- Regression checks: `rtk python -m unittest discover -s scripts -p test_analyze_actions_runs.py` and `rtk python -m unittest discover -s scripts -p test_scan_coverage.py`.

## Completion checklist

- A standalone `dev` push runs full validation on the expected commit.
- A matching open-PR `dev` push runs classification only while its separate PR merge run executes full validation.
- API failure, malformed lookup, and stale PR head SHA fall back to full branch validation.
- A PR targeting `dev` or `master` runs full validation. After retargeting, verify a fresh PR run against the new base rather than relying on previous checks.
- Manual execution works when the default branch exposes the trigger.
- Configuration, migration, static-file, and PostgreSQL test gates pass.
- Dependency audit and Docker security scan pass; expected artifacts are present.
- No image is published and no production resource is changed.
- Confirm the three heavy checks and review are required by `master` protection. The release gate also verifies successful **Classify CI event** and **Workflow and shell validation** jobs for that exact master CI attempt. The YAML does not configure branch protection.

## Dependency PR resolution before installation

Run `python scripts/pr_preflight.py --resolve` on fresh Linux Python 3.12 with pip, before installing application or tooling packages. It checks each direct requirement in `requirements.txt` and `requirements-ci.in` against its own hash-pinned lock, then runs one wheel-only pip dry run of both locks with `--require-hashes --ignore-installed`. On Windows it also checks `requirements-windows.in` and includes its lock. This can download wheels but installs nothing. It does not replace the Django tests or strict runtime audit.

Dependabot groups the Azure Monitor exporter and `opentelemetry-*` separately from other weekly Python version updates. Security updates remain eligible independently. Exporter `1.0.0b61` requires `opentelemetry-api~=1.45.2`, which excludes `1.46.2`. Keep the API constraint until a compatible exporter is available; review the exporter, API, SDK and semantic conventions together. Grouping alone does not guarantee compatibility.

If resolution fails, check the reported input/pin mismatch or pip conflict, wheel, hash or index diagnostics. Regenerate affected locks on Linux Python 3.12 using the commands above; do not remove hashes or disable dependency resolution. Rerun `--resolve` and `python -m unittest discover -s scripts -p test_dependency_policy.py`.
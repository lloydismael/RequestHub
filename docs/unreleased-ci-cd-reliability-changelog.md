# Unreleased: CI checks and production changelog retries

## What changed

- **Development and promotion:** Full CI resolves hash-pinned wheels before installation and checks each production Bash script individually. Dev pushes and PRs receiving full validation warn about missing UI capture recipes without launching a browser. The strict audit, Django tests, image scan and automatic release after eligible master CI remain in place.
- **Dependency updates:** Weekly Dependabot updates group Azure Monitor and OpenTelemetry together. The API constraint rejects incompatible pins early. Independent security updates remain eligible.
- **Evidence:** Master capture stops repeating deterministic missing-recipe failures but checkpoints partial results and retries transient failures. The original Reference Service Name screenshots can repair an existing v62.2 entry without creating an incomplete historical release.
- **Production:** [Release 51823874535](https://github.com/lloydismael/RequestHub/actions/runs/51823874535) deployed successfully but reported failure because one comparison was missing. Production Release now warns about missing evidence. A separate **Changelog Publication** run verifies the exact successful deployment, signed-in registry image, checksum-bound reports and current live revision. It checks saved changes, image availability and publication state. Incomplete notes stay in draft and administrative holds are respected. Repair missing evidence in Management and retry publication while the release is current, without migration, restart or redeployment.
- **Maintenance:** A shared validator checks protected settings before use and stays outside the runtime image. Publication uses its own temporary single-IP database access and cleanup. Regression coverage and the [CI](ci-workflow-testing.md), [CD](cd-workflow-testing.md#preparing-screenshot-evidence) and [Azure](azure-app-service-deployment.md) guides cover failures, retries and recovery.

## Local evidence

[Before](../hub/changelog_assets/pending-ci-publication/before.png) · [After](../hub/changelog_assets/pending-ci-publication/after.png) · [Measurements and SHA-256 hashes](../hub/changelog_assets/pending-ci-publication/capture.json)

The reports compare workflow configuration at `cd0e30213ed2` with the working tree. A disposable PostgreSQL replay started with a hidden v62.2 draft missing one comparison. Two startup syncs resulted in one visible entry; an authenticated Notifications reader received both original images byte-for-byte. A separate synthetic release verified the technical reports through **Notifications > Changelogs > View full report** and both stored PNG responses.

Local checks covered Actionlint, ShellCheck, dependency resolution, screenshot capture, CI routing, protected configuration, release identity, mocked deployment/rollback and publication-only operations. These reports are not hosted runs, production screenshots or commit-bound release evidence. Trusted master CI must capture the exact committed change and its first parent.

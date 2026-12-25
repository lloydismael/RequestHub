#!/bin/bash
set -euo pipefail

operation=migrate
if (( $# )); then
    [[ $# == 1 && $1 == --changelog-only ]] || { echo 'Unexpected database operation' >&2; exit 1; }
    operation=publish
    [[ "$RELEASE_VERSION" =~ ^v[0-9]+\.[0-9]$ && "$RELEASE_SHA" =~ ^[a-f0-9]{40}$ ]] || exit 1
    [[ "$RELEASE_DIGEST" =~ ^sha256:[a-f0-9]{64}$ && "$PRODUCTION_URL" == https://* ]] || exit 1
    MIGRATION_IMAGE="lloydismael12/request-hub@$RELEASE_DIGEST"
fi

for required in AZURE_SUBSCRIPTION_ID AZURE_RESOURCE_GROUP AZURE_POSTGRES_SERVER PRODUCTION_ENV_FILE MIGRATION_IMAGE GITHUB_RUN_ID GITHUB_RUN_ATTEMPT; do
    test -n "${!required}" || { echo "Missing $required" >&2; exit 1; }
done
test -r "$PRODUCTION_ENV_FILE"
test -z "$(find "$PRODUCTION_ENV_FILE" -perm /077 -print)"
[[ "$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT" =~ ^[0-9]+-[0-9]+$ ]] || exit 1
rule="github-cd-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT"
server_args=(--subscription "$AZURE_SUBSCRIPTION_ID" --resource-group "$AZURE_RESOURCE_GROUP" --server-name "$AZURE_POSTGRES_SERVER")
owned=false
defer_cleanup="${MIGRATION_DEFER_FIREWALL_CLEANUP:-false}"
if [[ "$operation" == publish ]]; then
    defer_cleanup=false
    tag="lloydismael12/request-hub:$RELEASE_VERSION"
    container="/subscriptions/$AZURE_SUBSCRIPTION_ID/resourceGroups/$AZURE_RESOURCE_GROUP/providers/Microsoft.Web/sites/${AZURE_WEBAPP_NAME:?}/sitecontainers/${AZURE_MAIN_CONTAINER:?}"
    test "$(az resource show --ids "$container" --api-version 2025-03-01 --query 'properties.isMain && properties.image' -o tsv)" = "$tag" || { echo '::error::Release is not the active main container'; exit 1; }
    docker pull "$tag"
    docker image inspect "$tag" --format '{{range .RepoDigests}}{{println .}}{{end}}' | grep -Fx "$MIGRATION_IMAGE" >/dev/null
    test "$(docker image inspect "$MIGRATION_IMAGE" --format '{{.Id}}')" = "${TESTED_IMAGE_ID:?}"
    test "$(docker image inspect "$MIGRATION_IMAGE" --format '{{index .Config.Labels "org.opencontainers.image.revision"}}')" = "$RELEASE_SHA"
fi
phase_start=$SECONDS
timing() {
    printf '[timing] %s: %ss\n' "$1" "$((SECONDS - phase_start))"
    phase_start=$SECONDS
}
cleanup() {
    local status=$?
    trap - EXIT
    if "$owned"; then
        if [ "$status" = 0 ] && [ "$defer_cleanup" = true ]; then
            # The caller deletes the rule concurrently with its next steps and must
            # confirm the deletion; the marker file keeps the workflow's safety net armed.
            echo "Firewall rule $rule is left for the caller to delete."
        else
            phase_start=$SECONDS
            if ! az postgres flexible-server firewall-rule delete "${server_args[@]}" --name "$rule" --yes --output none; then
                echo "::error::Temporary firewall cleanup failed: $rule. Remove this exact rule manually."
                status=1
            else
                rm -f "$PRODUCTION_ENV_FILE.firewall"
            fi
            timing 'Firewall rule delete'
        fi
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

database_state=$(az postgres flexible-server show --subscription "$AZURE_SUBSCRIPTION_ID" --resource-group "$AZURE_RESOURCE_GROUP" --name "$AZURE_POSTGRES_SERVER" --query '{state:state,retention:backup.backupRetentionDays,restoreDate:backup.earliestRestoreDate}' -o json)
printf '%s' "$database_state" | python3 -c '
import json
import sys
try:
    state = json.load(sys.stdin)
    if state["state"] != "Ready":
        raise ValueError("Database server is not Ready")
    if type(state["retention"]) is not int or state["retention"] < 7:
        raise ValueError("Database backup retention must be at least seven days")
    if not isinstance(state["restoreDate"], str) or not state["restoreDate"].strip():
        raise ValueError("No point-in-time restore metadata available")
except (ValueError, KeyError, TypeError):
    raise SystemExit("Invalid database backup state; require Ready, retention >= 7, and restore metadata")
'
timing 'Database state and backup checks'

existing=$(az postgres flexible-server firewall-rule list "${server_args[@]}" --query "[?name=='$rule'].name | [0]" -o tsv)
test -z "$existing" || { echo "Rule $rule already exists; reconcile it before rerunning" >&2; exit 1; }
runner_ip=$(curl --fail --silent --show-error --max-time 15 https://api.ipify.org)
[[ "$runner_ip" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || exit 1
IFS=. read -r first second third fourth <<< "$runner_ip"
for octet in "$first" "$second" "$third" "$fourth"; do
    (( 10#$octet <= 255 )) || exit 1
done
(( 10#$first != 0 && 10#$first != 10 && 10#$first != 127 && 10#$first < 224 )) || exit 1
if (( (10#$first == 169 && 10#$second == 254) || (10#$first == 172 && 10#$second >= 16 && 10#$second <= 31) || (10#$first == 192 && 10#$second == 168) || (10#$first == 100 && 10#$second >= 64 && 10#$second <= 127) )); then
    echo 'Runner address must be a public IPv4 address' >&2
    exit 1
fi
owned=true
touch "$PRODUCTION_ENV_FILE.firewall"
az postgres flexible-server firewall-rule create "${server_args[@]}" --name "$rule" --start-ip-address "$runner_ip" --end-ip-address "$runner_ip" --output none
timing 'Firewall rule create'
connected=false
for _attempt in {1..12}; do
    if docker run --rm --env-file "$PRODUCTION_ENV_FILE" -e DJANGO_SETTINGS_MODULE=request_hub.settings --entrypoint python "$MIGRATION_IMAGE" -c '
import sys
try:
    import django
    django.setup()
    from django.db import connection
    connection.settings_dict.setdefault("OPTIONS", {})["connect_timeout"] = 5
    connection.ensure_connection()
except Exception as error:
    message = str(error).lower()
    category = "database configuration or connection failure"
    if "password authentication failed" in message:
        category = "database username/password rejected"
    elif "does not exist" in message and "database" in message:
        category = "configured database does not exist"
    elif "translate host name" in message or "name or service not known" in message:
        category = "database hostname cannot be resolved"
    elif "timeout" in message or "timed out" in message or "no route" in message:
        category = "network timeout; check hostname, port, and runner firewall access"
    elif "ssl" in message or "certificate" in message:
        category = "database TLS negotiation or certificate failure"
    print("Database probe: " + category, file=sys.stderr)
    sys.exit(1)
'; then
        connected=true
        break
    fi
    sleep 5
done
"$connected" || { echo 'TLS database connectivity did not become available' >&2; exit 1; }
timing 'Database connectivity probe'
if [[ "$operation" == publish ]]; then
    curl --fail --silent --show-error --max-time 15 "${PRODUCTION_URL%/}/release/" | python3 -c '
import json, os, sys
live = json.load(sys.stdin)
if live["revision"] != os.environ["RELEASE_SHA"] or live["version"] != os.environ["RELEASE_VERSION"]:
    raise SystemExit("Release has been superseded; refusing changelog sync")
'
    docker run --rm --env-file "$PRODUCTION_ENV_FILE" -e DJANGO_SETTINGS_MODULE=request_hub.settings --entrypoint python "$MIGRATION_IMAGE" \
        manage.py sync_release_changelog --require-published "$RELEASE_VERSION" "$RELEASE_SHA"
    exit 0
fi
docker run --rm --env-file "$PRODUCTION_ENV_FILE" --entrypoint python "$MIGRATION_IMAGE" manage.py check --deploy --fail-level WARNING
docker run --rm --env-file "$PRODUCTION_ENV_FILE" --entrypoint python "$MIGRATION_IMAGE" manage.py migrate --noinput
timing 'Deploy check and migrate'
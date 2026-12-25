#!/bin/bash
set -euo pipefail

export AZURE_SUBSCRIPTION_ID=test-subscription AZURE_RESOURCE_GROUP=test-group
export AZURE_WEBAPP_NAME=test-app AZURE_MAIN_CONTAINER=main
export PRODUCTION_URL=https://production.invalid
export RELEASE_SHA=0123456789012345678901234567890123456789
export RELEASE_VERSION=v52.0 GITHUB_REPOSITORY=test/repository
export AZURE_POSTGRES_SERVER=test-postgres GITHUB_RUN_ID=123 GITHUB_RUN_ATTEMPT=1
export RELEASE_DIGEST="sha256:$(printf 'a%.0s' {1..64})"
export OLD_IMAGE="lloydismael12/request-hub@sha256:$(printf 'b%.0s' {1..64})"
export PREVIOUS_SHA=$(printf 'c%.0s' {1..40})
workspace=$(mktemp -d)
trap 'rm -rf "$workspace"' EXIT
export MOCK_LOG="$workspace/commands" MOCK_IMAGE="$workspace/image"
export PRODUCTION_ENV_FILE="$workspace/production.env"
touch "$PRODUCTION_ENV_FILE"
chmod 600 "$PRODUCTION_ENV_FILE"

gh() {
    echo "gh $*" >> "$MOCK_LOG"
    if [[ "$*" != "api repos/$GITHUB_REPOSITORY/git/ref/heads/master --jq .object.sha" ]]; then
        echo 'unexpected end of JSON input' >&2
        return 1
    fi
    if [[ "$SCENARIO" == api-failure ]]; then
        echo 'unexpected end of JSON input' >&2
        return 1
    fi
    if [[ "$SCENARIO" == empty-ref ]]; then return 0; fi
    if [[ "$SCENARIO" == stale-after-migration ]] && grep -q 'manage.py migrate' "$MOCK_LOG"; then
        echo outdated
        return 0
    fi
    if [[ "$SCENARIO" == stale ]]; then echo outdated; else echo "$RELEASE_SHA"; fi
}

az() {
    echo "az $*" >> "$MOCK_LOG"
    if [[ "$*" == *'--rule-name'* ]]; then
        echo 'Unsupported firewall argument --rule-name' >&2
        return 2
    fi
    case "$*" in
        *'firewall-rule list'*) ;;
        *'firewall-rule create'*)
            [[ "$*" == *'--start-ip-address 203.0.113.10 --end-ip-address 203.0.113.10'* ]] || return 1 ;;
        *'firewall-rule delete'*) [[ "$SCENARIO" != cleanup-failure ]] ;;
        *'properties.{isMain:isMain,targetPort:targetPort,image:image}'*)
            case "$SCENARIO" in
                missing-container-fields) echo '{}' ;;
                malformed-container) echo invalid-json ;;
                not-main) printf '{"isMain":false,"targetPort":"8000","image":"%s"}\n' "$OLD_IMAGE" ;;
                wrong-port) printf '{"isMain":true,"targetPort":"9000","image":"%s"}\n' "$OLD_IMAGE" ;;
                missing-image) echo '{"isMain":true,"targetPort":"8000","image":""}' ;;
                integer-port) printf '{"isMain":true,"targetPort":8000,"image":"%s"}\n' "$OLD_IMAGE" ;;
                *) printf '{"isMain":true,"targetPort":"8000","image":"%s"}\n' "$OLD_IMAGE" ;;
            esac ;;
        *'{state:state,retention:backup.backupRetentionDays,restoreDate:backup.earliestRestoreDate}'*)
            case "$SCENARIO" in
                non-ready) echo '{"state":"Updating","retention":7,"restoreDate":"2026-10-14T00:00:00Z"}' ;;
                low-retention) echo '{"state":"Ready","retention":6,"restoreDate":"2026-10-14T00:00:00Z"}' ;;
                missing-backup) echo '{"state":"Ready","retention":7,"restoreDate":null}' ;;
                missing-db-fields) echo '{}' ;;
                malformed-db) echo invalid-json ;;
                *) echo '{"state":"Ready","retention":7,"restoreDate":"2026-10-14T00:00:00Z"}' ;;
            esac ;;
        *'--query state'*) echo Ready ;;
        *backup.backupRetentionDays*) echo 7 ;;
        *backup.earliestRestoreDate*)
            if [[ "$SCENARIO" != missing-backup ]]; then echo 2026-10-14T00:00:00Z; fi ;;
        *properties.linuxFxVersion*)
            if [[ "$SCENARIO" == classic ]]; then echo 'DOCKER|old'; else echo sitecontainers; fi ;;
        *'properties.isMain && properties.image'*) cat "$MOCK_IMAGE" ;;
        *properties.isMain*) echo true ;;
        *properties.targetPort*) echo 8000 ;;
        *appsettings*) echo false ;;
        'resource update'*)
            local argument
            for argument in "$@"; do
                if [[ "$argument" == properties.image=* ]]; then
                    printf '%s' "${argument#properties.image=}" > "$MOCK_IMAGE"
                fi
            done ;;
        *properties.image*) cat "$MOCK_IMAGE" ;;
    esac
}

docker() {
    echo "docker $*" >> "$MOCK_LOG"
    case "$*" in
        *"$OLD_IMAGE"*org.opencontainers.image.revision*)
            if [[ "$SCENARIO" != unknown-revision ]]; then echo "$PREVIOUS_SHA"; fi ;;
        *org.opencontainers.image.revision*) echo "$RELEASE_SHA" ;;
        *'range .RepoDigests'*)
            if [[ "$SCENARIO" == tag-mismatch ]]; then echo "$OLD_IMAGE"; else echo "lloydismael12/request-hub@$RELEASE_DIGEST"; fi ;;
        *RepoDigests*) echo "$OLD_IMAGE" ;;
        *'{{.Id}}'*) echo "$TESTED_IMAGE_ID" ;;
        *'manage.py sync_release_changelog'*) [[ "$SCENARIO" != draft ]] ;;
        *'manage.py migrate'*) [[ "$SCENARIO" != migration-failure ]] ;;
    esac
}

python3() {
    if [[ "${1:-}" == -c ]]; then
        command python "$@"
        return
    fi
    cat >/dev/null
    echo 'mock verification' >> "$MOCK_LOG"
    [[ "$SCENARIO" != verification-failure && "$SCENARIO" != rollback-unhealthy ]]
}

curl() {
    echo "curl $*" >> "$MOCK_LOG"
    if [[ "$*" == *api.ipify.org* ]]; then echo 203.0.113.10; return 0; fi
    if [[ "$*" == *'/release/'* ]]; then
        local revision=$RELEASE_SHA
        if [[ "$SCENARIO" == superseded ]]; then revision=$PREVIOUS_SHA; fi
        printf '{"version":"%s","revision":"%s"}\n' "$RELEASE_VERSION" "$revision"
    fi
    [[ "$SCENARIO" != rollback-unhealthy ]]
}

git() {
    echo "git $*" >> "$MOCK_LOG"
    case "$*" in
        cat-file*) ;;
        merge-base*) [[ "$SCENARIO" != diverged ]] ;;
        diff*) if [[ "$SCENARIO" != no-migrations ]]; then echo hub/migrations/0099_example.py; fi ;;
    esac
}

# Git Bash cannot enforce Unix mode bits. This shim affects only the synthetic
# migration env file; Linux CI still exercises the real permission check.
case "$(uname -s)" in
    MINGW*|MSYS*)
        find() {
            if [[ "$1" == "$PRODUCTION_ENV_FILE" && "$2" == -perm ]]; then
                return 0
            fi
            command find "$@"
        }
        export -f find ;;
esac

export -f gh az docker python3 curl git
script_dir=$(cd "$(dirname "$0")" && pwd)
for scenario in success integer-port no-migrations unknown-revision diverged stale api-failure empty-ref stale-after-migration classic tag-mismatch missing-backup migration-failure cleanup-failure verification-failure rollback-unhealthy missing-container-fields malformed-container not-main wrong-port missing-image non-ready low-retention missing-db-fields malformed-db; do
    export SCENARIO="$scenario"
    : > "$MOCK_LOG"
    rm -f "$PRODUCTION_ENV_FILE.firewall"
    printf '%s' "$OLD_IMAGE" > "$MOCK_IMAGE"
    exit_status=0
    bash "$script_dir/deploy-production.sh" > "$workspace/output" 2>&1 || exit_status=$?
    case "$scenario" in
        success|integer-port|unknown-revision|diverged)
            test "$exit_status" = 0
            test "$(cat "$MOCK_IMAGE")" = "lloydismael12/request-hub:$RELEASE_VERSION"
            grep -q 'manage.py migrate --noinput' "$MOCK_LOG"
            grep -q -- "--entrypoint python lloydismael12/request-hub@$RELEASE_DIGEST manage.py migrate" "$MOCK_LOG"
            test "$(grep -c 'az resource update' "$MOCK_LOG")" = 1
            # The firewall rule is removed only after migrations have finished.
            test "$(grep -n 'manage.py migrate' "$MOCK_LOG" | head -1 | cut -d: -f1)" -lt "$(grep -n 'firewall-rule delete' "$MOCK_LOG" | head -1 | cut -d: -f1)" ;;
        no-migrations)
            test "$exit_status" = 0
            test "$(cat "$MOCK_IMAGE")" = "lloydismael12/request-hub:$RELEASE_VERSION"
            test "$(grep -c 'az resource update' "$MOCK_LOG")" = 1
            grep -q "git diff .*$PREVIOUS_SHA $RELEASE_SHA" "$MOCK_LOG"
            grep -q 'skipping the migration window' "$workspace/output"
            ! grep -q 'manage.py' "$MOCK_LOG"
            ! grep -q 'firewall-rule' "$MOCK_LOG"
            ! grep -q 'flexible-server' "$MOCK_LOG" ;;
        cleanup-failure)
            # A failed background cleanup no longer blocks the image update, but the
            # release must still fail and name the rule to remove.
            test "$exit_status" != 0
            test "$(cat "$MOCK_IMAGE")" = "lloydismael12/request-hub:$RELEASE_VERSION"
            test "$(grep -c 'az resource update' "$MOCK_LOG")" = 1
            grep -q 'Temporary firewall cleanup failed: github-cd-123-1' "$workspace/output"
            test -f "$PRODUCTION_ENV_FILE.firewall" ;;
        stale|api-failure|empty-ref|stale-after-migration|classic|tag-mismatch|missing-backup|migration-failure|missing-container-fields|malformed-container|not-main|wrong-port|missing-image|non-ready|low-retention|missing-db-fields|malformed-db)
            test "$exit_status" != 0
            test "$(cat "$MOCK_IMAGE")" = "$OLD_IMAGE"
            ! grep -q 'az resource update' "$MOCK_LOG"
            case "$scenario" in
                stale|api-failure|empty-ref) ! grep -Eq '^(az|docker) ' "$MOCK_LOG" ;;
                stale-after-migration)
                    grep -q 'manage.py migrate --noinput' "$MOCK_LOG"
                    test "$(grep -c '^gh ' "$MOCK_LOG")" = 2 ;;
            esac ;;
        verification-failure|rollback-unhealthy)
            test "$exit_status" != 0
            test "$(cat "$MOCK_IMAGE")" = "$OLD_IMAGE"
            test "$(grep -c 'az resource update' "$MOCK_LOG")" = 2
            grep -q 'curl .*readyz/' "$MOCK_LOG"
            if [[ "$scenario" == rollback-unhealthy ]]; then
                grep -q 'operator recovery is required' "$workspace/output"
            fi ;;
    esac
    case "$scenario" in
        success|integer-port|unknown-revision|diverged|stale-after-migration|migration-failure|cleanup-failure|verification-failure|rollback-unhealthy)
            grep -q 'firewall-rule create .*--name github-cd-123-1' "$MOCK_LOG"
            grep -q 'firewall-rule delete .*--name github-cd-123-1' "$MOCK_LOG"
            test "$(grep -c 'az postgres flexible-server show' "$MOCK_LOG")" = 1 ;;
        no-migrations|stale|api-failure|empty-ref|classic|tag-mismatch|missing-backup|missing-container-fields|malformed-container|not-main|wrong-port|missing-image|non-ready|low-retention|missing-db-fields|malformed-db)
            ! grep -q 'firewall-rule create' "$MOCK_LOG" ;;
    esac
    if [[ "$scenario" == success || "$scenario" == integer-port || "$scenario" == no-migrations ]]; then
        test "$(grep -Fc 'properties.{isMain:isMain,targetPort:targetPort,image:image}' "$MOCK_LOG")" = 1
    fi
    if [[ "$scenario" != cleanup-failure ]]; then
        test ! -e "$PRODUCTION_ENV_FILE.firewall"
    fi
    printf 'PASS: %s\n' "$scenario"
done

export TESTED_IMAGE_ID="sha256:$(printf 'd%.0s' {1..64})"
for scenario in published draft superseded wrong-container tag-mismatch invalid-operation; do
    export SCENARIO="$scenario"
    : > "$MOCK_LOG"
    printf 'lloydismael12/request-hub:%s' "$RELEASE_VERSION" > "$MOCK_IMAGE"
    if [[ $scenario == wrong-container ]]; then printf '%s' "$OLD_IMAGE" > "$MOCK_IMAGE"; fi
    operation=--changelog-only
    if [[ $scenario == invalid-operation ]]; then operation=--invalid; fi
    status=0
    bash "$script_dir/migrate-production.sh" "$operation" > "$workspace/output" 2>&1 || status=$?
    if [[ $scenario == published ]]; then
        if (( status != 0 )); then cat "$workspace/output"; exit 1; fi
    else
        test "$status" != 0
    fi
    if grep -Eq 'manage.py migrate|az resource update|restart|docker push' "$MOCK_LOG"; then exit 1; fi
    if [[ $scenario == published || $scenario == draft ]]; then
        grep -Fq "@$RELEASE_DIGEST manage.py sync_release_changelog --require-published $RELEASE_VERSION $RELEASE_SHA" "$MOCK_LOG"
    elif grep -q 'sync_release_changelog' "$MOCK_LOG"; then exit 1; fi
    if [[ $scenario == published || $scenario == draft || $scenario == superseded ]]; then
        grep -q 'firewall-rule delete' "$MOCK_LOG"
    elif grep -q 'firewall-rule create' "$MOCK_LOG"; then exit 1; fi
    test ! -e "$PRODUCTION_ENV_FILE.firewall"
    printf 'PASS: publication %s\n' "$scenario"
done
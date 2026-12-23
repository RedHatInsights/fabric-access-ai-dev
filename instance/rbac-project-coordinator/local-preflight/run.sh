#!/bin/bash
set -euo pipefail

mode=${1:-dispatch}
case "$mode" in
    dispatch|preflight) ;;
    *) printf 'Usage: %s [dispatch|preflight]\n' "$0" >&2; exit 2 ;;
esac

runner_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
rehor_checkout_override=${REHOR_CHECKOUT:-}
rehor_checkout=${rehor_checkout_override:-"$HOME/Projects/rehor"}
local_poll_seconds=30
export LOCAL_COORDINATOR_LABEL="${LOCAL_COORDINATOR_LABEL:-dev-bot-coordinator-test}"
if [ ! -f "$rehor_checkout/packages/agent-dispatcher/src/preflight-engine-ts.ts" ]; then
    printf 'Set REHOR_CHECKOUT to a Rehor checkout with the TypeScript preflight engine.\n' >&2
    exit 1
fi

# Compatibility patches target the committed legacy Rehor sources. If the
# default checkout has local preflight edits, prefer a clean local checkout
# that already contains the current implementation. An explicit override is
# always respected. Keep the marker aligned with a distinctive line of the
# current implementation: a checkout whose code drifted from the current
# revision must fail discovery instead of silently staging older sources.
state_rel=packages/preflights/src/preflights/fabric-project-state/index.ts
planner_rel=packages/preflights/src/preflights/fabric-project-state/planner.ts
current_marker='const automaticOnly = params.placement_required && actionableComments.length === 0;'
if [ -z "$rehor_checkout_override" ] &&
    ! grep -Fq "$current_marker" "$rehor_checkout/$state_rel" &&
    ! git -C "$rehor_checkout" diff --quiet HEAD -- "$state_rel" "$planner_rel"; then
    selected_checkout=
    selected_commit_time=0
    consider_rehor_checkout() {
        local candidate="$1"
        local origin_url commit_time
        [ "$candidate" = "$rehor_checkout" ] && return 0
        [ -f "$candidate/packages/agent-dispatcher/src/preflight-engine-ts.ts" ] || return 0
        grep -Fq "$current_marker" "$candidate/$state_rel" || return 0
        grep -Fq 'const splitRecommendations =' "$candidate/$planner_rel" || return 0
        git -C "$candidate" diff --quiet HEAD -- \
            packages/agent-dispatcher/src packages/preflights/src packages/memory-server/src || return 0
        commit_time=$(git -C "$candidate" log -1 --format=%ct 2>/dev/null || printf '0')
        if [ "$commit_time" -ge "$selected_commit_time" ]; then
            selected_checkout=$candidate
            selected_commit_time=$commit_time
        fi
    }
    while IFS= read -r candidate; do
        consider_rehor_checkout "$candidate"
    done < <(git -C "$rehor_checkout" worktree list --porcelain | sed -n 's/^worktree //p')
    for search_root in /private/tmp "$HOME/Projects"; do
        [ -d "$search_root" ] || continue
        for candidate in "$search_root"/rehor-*; do
            [ -d "$candidate" ] || continue
            consider_rehor_checkout "$candidate"
        done
    done
    if [ -n "$selected_checkout" ]; then
        rehor_checkout=$selected_checkout
        printf 'Using clean current Rehor worktree %s; the default checkout has local preflight edits.\n' \
            "$rehor_checkout" >&2
    else
        printf 'The default Rehor checkout has local preflight edits that conflict with the compatibility patches. Set REHOR_CHECKOUT to a clean Rehor worktree.\n' >&2
        exit 1
    fi
fi

JIRA_USERNAME=$(locauthn --context=tokens:JIRA_USER_REHOR)
JIRA_API_TOKEN=$(locauthn --context=tokens:JIRA_API_TOKEN_REHOR)
JIRA_URL=$(locauthn --context=tokens:JIRA_URL)
GH_TOKEN=$(locauthn --context=tokens:GITHUB_TOKEN_REHOR)
export JIRA_USERNAME JIRA_API_TOKEN JIRA_URL GH_TOKEN

AGENTS_CONFIG_PATH=${AGENTS_CONFIG_PATH:-https://gitlab.cee.redhat.com/project-kessel/ddr-context/-/blob/main/dev-bots/shared-agents.yaml}
if [ "$mode" = dispatch ]; then
    OPENAI_API_KEY=$(locauthn --context=tokens:OPENAI_API_KEY)
    GITLAB_TOKEN=$(locauthn --context=tokens:GITLAB_TOKEN_DDR)
    GL_USERNAME=$(locauthn --context=tokens:GITLAB_USERNAME)
    export OPENAI_API_KEY GITLAB_TOKEN GL_USERNAME
fi

build_dir=$(mktemp -d)
catalog_dir=
starting_services=false
compose_files=(-f compose.yaml)
if [ "$mode" = dispatch ]; then
    compose_files+=(-f compose.dispatch.yaml)
fi
compose() {
    podman compose "${compose_files[@]}" "$@"
}
build_images() {
    # Buildah needs space to stage layers while committing them.
    local service
    for service in "$@"; do
        compose build "$service" || return
    done
}
cleanup() {
    if [ "$starting_services" = true ]; then
        compose down >&2 || true
    fi
    rm -rf -- "$build_dir"
    if [ -n "$catalog_dir" ]; then
        rm -rf -- "$catalog_dir"
    fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

cp "$runner_dir/Containerfile" "$runner_dir/preflight.mjs" "$runner_dir/dispatcher.mjs" "$runner_dir/local-profile.mjs" \
    "$runner_dir/gateway.mjs" "$build_dir/"
cp "$rehor_checkout/package.json" "$rehor_checkout/package-lock.json" "$build_dir/"
for package in agent-dispatcher preflights memory-server; do
    source_dir="$rehor_checkout/packages/$package"
    target_dir="$build_dir/packages/$package"
    mkdir -p "$target_dir"
    cp "$source_dir/package.json" "$source_dir/tsconfig.json" "$target_dir/"
    cp -R "$source_dir/src" "$target_dir/"
done
# Use the same interval for the local poll and Rehor's per-profile cooldown.
patch -s -t -F 0 "$build_dir/packages/agent-dispatcher/src/dispatcher-cycle.ts" >&2 <<PATCH
--- dispatcher-cycle.ts
+++ dispatcher-cycle.ts
@@ -87,7 +87,7 @@
 // Per-agent check cooldowns. Preflight runs are per agent and in-process
 // (the TS engine), so one agent's preflight never blocks another's.
 const lastChecks = new WeakMap<SessionDispatcher, Map<string, number>>();
-const intervalMs = 5 * 60_000;
+export const intervalMs = ${local_poll_seconds}_000;

 /** Best-effort per-profile preflight error log; isolated from logger failures. */
 const defaultLogger = isolateLifecycleLogger(createLifecycleLogger());
PATCH
# Rehor checkouts can already contain either of the local preflight fixes.
apply_rehor_patch() {
    local patch_file="$1"
    if ! patch -s -f -C -R -F 0 -d "$build_dir" -p1 < "$patch_file" >/dev/null 2>&1; then
        if ! patch -s -f -F 0 -d "$build_dir" -p1 < "$patch_file" >&2; then
            printf 'Could not apply %s to Rehor checkout %s.\n' "${patch_file##*/}" "$rehor_checkout" >&2
            return 1
        fi
    fi
}
state_preflight="$build_dir/packages/preflights/src/preflights/fabric-project-state/index.ts"
# The current Rehor implementation supersedes the local compatibility patches.
if ! grep -Fq "$current_marker" "$state_preflight"; then
    if ! grep -Fq 'import { isPausedTask } from "../../shared/memory-server.js";' "$state_preflight"; then
        apply_rehor_patch "$runner_dir/fabric-project-state-task-state.patch"
    fi
    apply_rehor_patch "$runner_dir/fabric-project-state.patch"
    apply_rehor_patch "$runner_dir/fabric-project-state-refinements.patch"
    apply_rehor_patch "$runner_dir/fabric-project-state-lifecycle.patch"
    apply_rehor_patch "$runner_dir/fabric-project-state-observation.patch"
    apply_rehor_patch "$runner_dir/fabric-project-state-new-comments.patch"
    reset_patch="$runner_dir/fabric-project-state-reset.patch"
    if ! git -C "$build_dir" apply --reverse --check "$reset_patch" >/dev/null 2>&1; then
        git -C "$build_dir" apply "$reset_patch" >&2
    fi
    python3 - "$build_dir/packages/preflights/src/preflights/fabric-project-state/snapshot.ts" <<'PYTHON'
import sys
from pathlib import Path

snapshot = Path(sys.argv[1])

def update_pattern(source, command, expected, older):
    if source.count(expected) == 1:
        return source
    matches = [pattern for pattern in older if source.count(pattern) == 1]
    if len(matches) != 1:
        raise SystemExit(f"Cannot update {command} routing in the staged Rehor preflight.")
    return source.replace(matches[0], expected, 1)

# Existing Rehor revisions can already support approval or continuation.
planner_start = r"/^(?:planner:[ \t]*)?\/coord[ \t]+plan"
planner_end = r"(?:[ \t]+(.+))?$/i"
source = update_pattern(
    snapshot.read_text(), "/coord plan",
    planner_start + r"(?![ \t]+(?:approve|continue)(?:[ \t]|$))" + planner_end,
    (planner_start + planner_end, planner_start + r"(?![ \t]+approve(?:[ \t]|$))" + planner_end),
)
source = update_pattern(
    source, "/coord placement",
    r"/^\/coord[ \t]+placement[ \t]+(?:approve|status|check)$/i",
    (r"/^\/coord[ \t]+placement[ \t]+(?:approve|check)$/i",),
)
snapshot.write_text(source)
PYTHON
fi
if ! grep -Fq 'const allowedBlockers = new Set([...sourceBlockers, ...plannedDependencies(key)]);' \
    "$build_dir/packages/preflights/src/preflights/fabric-project-state/planner.ts"; then
    apply_rehor_patch "$runner_dir/fabric-project-state-open-tickets.patch"
fi
if ! grep -Fq 'const deferredPlacement = new Set(planner_plan.deferred_placement_keys);' "$state_preflight"; then
    apply_rehor_patch "$runner_dir/fabric-project-state-active-tickets.patch"
    apply_rehor_patch "$runner_dir/fabric-project-state-partial-placement.patch"
fi
if grep -Fq 'await ctx.memory.archiveClosedJiraTask(' "$state_preflight"; then
    apply_rehor_patch "$runner_dir/fabric-project-state-archive-routing.patch"
fi
if ! grep -Fq 'const splitRecommendations =' "$build_dir/packages/preflights/src/preflights/fabric-project-state/planner.ts"; then
    apply_rehor_patch "$runner_dir/fabric-project-state-placement-evidence.patch"
fi

sdk_dir="$rehor_checkout/packages/openshell-sdk"
mkdir -p "$build_dir/packages/openshell-sdk"
cp -R "$sdk_dir/package.json" "$sdk_dir/dist" "$build_dir/packages/openshell-sdk/"
memory_package="$rehor_checkout/packages/memory-server"
mkdir -p "$build_dir/packages/memory-server/scripts" "$build_dir/memory-server/bot_memory_server"
cp "$memory_package/scripts/fetch-model.mjs" "$memory_package/scripts/model-manifest.json" \
    "$build_dir/packages/memory-server/scripts/"
# Rehor moved the schema when it removed the Python memory server. Stage both
# paths so the TypeScript server can resolve the path used by its own revision.
memory_schema="$memory_package/schema.sql"
if [ ! -f "$memory_schema" ]; then
    memory_schema="$rehor_checkout/memory-server/bot_memory_server/schema.sql"
fi
cp "$memory_schema" "$build_dir/packages/memory-server/schema.sql"
cp "$memory_schema" "$build_dir/memory-server/bot_memory_server/schema.sql"

catalog_dir=$(mktemp -d "$runner_dir/.catalog.XXXXXX")
export REHOR_LOCAL_CATALOG_FILE="$catalog_dir/shared-agents.yaml"
catalog_loader="$runner_dir/../agent/workflows/project-coordinator"
PYTHONPATH="$catalog_loader" python3 -B - "$AGENTS_CONFIG_PATH" "$REHOR_LOCAL_CATALOG_FILE" <<'PYTHON'
import sys
import os
import subprocess
from pathlib import Path

from fabric_agent_catalog import (
    CatalogError,
    MAX_CATALOG_BYTES,
    fetch_gitlab_catalog_over_ssh,
    gitlab_location,
)

def fetch_gitlab_catalog_with_token(source: str) -> bytes:
    token = os.environ.get("GITLAB_TOKEN", "").strip()
    if not token:
        raise CatalogError("GITLAB_TOKEN is unavailable for HTTPS fallback")
    gitlab_location(source)
    raw_source = source.replace("/-/blob/", "/-/raw/", 1)
    escaped_token = token.replace("\\", "\\\\").replace('"', '\\"')
    config = f'url = "{raw_source}"\nheader = "PRIVATE-TOKEN: {escaped_token}"\n'
    try:
        result = subprocess.run(
            [
                "curl",
                "--location",
                "--fail",
                "--silent",
                "--show-error",
                "--max-time",
                "20",
                "--max-filesize",
                str(MAX_CATALOG_BYTES),
                "--proto",
                "=https",
                "--proto-redir",
                "=https",
                "--config",
                "-",
            ],
            input=config.encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=25,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise CatalogError("Cannot fetch the GitLab catalog over HTTPS") from error
    if result.returncode:
        raise CatalogError("Cannot fetch the GitLab catalog over HTTPS")
    if len(result.stdout) > MAX_CATALOG_BYTES:
        raise CatalogError("GitLab catalog exceeds the size limit")
    return result.stdout

source = sys.argv[1]
try:
    if "://" in source:
        try:
            content = fetch_gitlab_catalog_over_ssh(source)
        except CatalogError:
            content = fetch_gitlab_catalog_with_token(source)
    else:
        with Path(source).open("rb") as stream:
            content = stream.read(MAX_CATALOG_BYTES + 1)
        if len(content) > MAX_CATALOG_BYTES:
            raise CatalogError("Local catalog exceeds the size limit")
except OSError:
    raise SystemExit("Cannot read the configured local shared agent catalog") from None
except CatalogError as error:
    raise SystemExit(f"Cannot load the configured shared agent catalog: {error}") from None

path = Path(sys.argv[2])
path.write_bytes(content)
path.chmod(0o644)
PYTHON
if [ "$mode" = dispatch ]; then
    mkdir -p "$build_dir/dev-bot" "$build_dir/instance/rbac-project-coordinator"
    mkdir -p "$build_dir/dashboard"
    dashboard_dir="$rehor_checkout/dashboard"
    cp "$dashboard_dir/package.json" "$dashboard_dir/package-lock.json" "$dashboard_dir/index.html" \
        "$dashboard_dir/tsconfig.json" "$dashboard_dir/vite.config.ts" "$build_dir/dashboard/"
    cp -R "$dashboard_dir/src" "$dashboard_dir/e2e" "$dashboard_dir/public" "$build_dir/dashboard/"
    cp -R "$rehor_checkout/shared" "$build_dir/"
    tar -C "$rehor_checkout" --exclude=node_modules --exclude=dist --exclude=.env \
        --exclude=__pycache__ --exclude=proxy/executor/server -cf - \
        coordinator proxy bot dev-proxy presets .claude .mcp.json config.json pyproject.toml uv.lock \
        Dockerfile.runner scripts/package-sandbox-runtime.py scripts/sandbox-bootstrap.py |
        tar -C "$build_dir/dev-bot" -xf -
    cp "$rehor_checkout/entrypoint.sh" "$build_dir/dev-bot/"
    python3 - "$build_dir/dev-bot/config.json" "$local_poll_seconds" <<'PYTHON'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
seconds = int(sys.argv[2])
config = json.loads(path.read_text(encoding="utf-8"))
config["polling"].update(intervalSeconds=seconds, idleIntervalSeconds=seconds)
path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
PYTHON
    cp -R "$runner_dir/../agent" "$runner_dir/../opencode-deployment.json" \
        "$build_dir/instance/rbac-project-coordinator/"
    # The Planner imports the sibling review workflow and reads its repository configuration.
    tar -C "$runner_dir/../../.." --exclude=__pycache__ --exclude=tests -cf - \
        instance/rbac-config-review/agent/workflows/review-only \
        instance/rbac-config-review/agent/{project-repos.json,review-context.yaml,skills/dimensional-review/dimensions.yaml} |
        tar -C "$build_dir" -xf -
    cp "$runner_dir/coordinator-entrypoint.sh" "$runner_dir/coordinator-service.mjs" "$build_dir/"
    printf '#!/bin/sh\n' > "$build_dir/setup.sh"
    cat >> "$build_dir/dev-bot/Dockerfile.runner" <<'DOCKERFILE'

COPY coordinator-service.mjs /local/coordinator-service.mjs
COPY coordinator-entrypoint.sh /opt/rehor/app/entrypoint.sh
DOCKERFILE
fi

cd "$runner_dir"
export REHOR_PREFLIGHT_BUILD_CONTEXT="$build_dir"
BOT_MEMORY_TOKEN=$(openssl rand -hex 32)
export BOT_MEMORY_TOKEN
if [ "$mode" = preflight ]; then
    build_images coordinator-preflight memory-server >&2
    starting_services=true
    compose run --rm -T coordinator-preflight
else
    BOT_MEMORY_DASHBOARD_PORT=${BOT_MEMORY_DASHBOARD_PORT:-18080}
    export BOT_MEMORY_DASHBOARD_PORT
    log_file="$runner_dir/coordinator-$(date -u +%Y%m%dT%H%M%S)-$$.log"
    (umask 077; touch "$log_file")
    printf 'Dashboard http://127.0.0.1:%s/\nLog file %s\n' "$BOT_MEMORY_DASHBOARD_PORT" "$log_file" >&2
    build_images coordinator-preflight memory-server runtime-proxy coordinator 2>&1 | tee -a "$log_file"
    starting_services=true
    compose up --no-build --no-color --exit-code-from dispatcher dispatcher coordinator 2>&1 | tee -a "$log_file"
fi

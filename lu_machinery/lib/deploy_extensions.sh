#!/bin/bash
# deploy_extensions.sh — fail-honest agent-extensions deploy for launchers.
#
# Primary launches check the installed outputs. Linked worktrees still
# need their own initial deployment because those outputs are ignored.
#
# This helper runs the deploy with output captured, prints one line on
# success, and on failure prints a loud banner plus the tail of the real
# output. It returns non-zero when npm or the deploy script is missing and the
# npm exit code otherwise; the shared launcher core refuses to launch on failure.
#
# Usage: deploy_agent_extensions <project_dir> <npm_script>
# Load-bearing tests: scripts/agent_deploy/test_deploy_extensions.sh (wrapped by
# tests/test_deploy_extensions.py in the required pytest gate).

# The deploy-status helper runs under the project interpreter resolved by
# scripts/lib/project_interpreter.sh (primary checkout's .venv; never trusts a
# worktree-controlled gitfile — #9118). Failure prints "project interpreter
# not found: <paths tried>" and is never a silent fall back to system python3.
# shellcheck source=scripts/lib/project_interpreter.sh
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/project_interpreter.sh"

deploy_agent_extensions() {
    local project_dir="$1"
    local npm_script="$2"

    if ! command -v npm >/dev/null 2>&1; then
        echo "Error: npm not found; cannot deploy agent extensions (targets may be stale)." >&2
        return 1
    fi
    if [ ! -f "$project_dir/package.json" ] \
        || ! grep -q "\"$npm_script\"" "$project_dir/package.json" 2>/dev/null; then
        echo "Error: npm script '$npm_script' not found in $project_dir/package.json; cannot deploy agent extensions." >&2
        return 1
    fi

    # npm documents usage as showing help instead of executing the command:
    # https://docs.npmjs.com/cli/v11/using-npm/config/#usage
    # Pin it false as well as the script and workspace controls below.
    # Command-line values override every npm config source (environment, user,
    # global and project npmrc), so ambient config cannot skip the deploy script,
    # swap its shell, or select a workspace package instead of the root (a
    # workspace selector then refuses rather than running another package).
    local log_file
    log_file="$(mktemp "${TMPDIR:-/tmp}/agents-deploy.XXXXXX")" || {
        echo "⚠️  mktemp failed — running deploy without output capture"
        (cd "$project_dir" && npm run --silent --usage=false --if-present=false --script-shell=/bin/sh --workspaces=false "$npm_script")
        return $?
    }

    local exit_code=0
    (cd "$project_dir" && npm run --silent --usage=false --if-present=false --script-shell=/bin/sh --workspaces=false "$npm_script" >"$log_file" 2>&1) || exit_code=$?

    local status_python

    # The interpreter belongs to the checkout being deployed (its primary's
    # .venv, or the configured LEARN_UKRAINIAN_PYTHON), never to this helper's
    # own location: an installed helper sits in site-packages.
    # A missing interpreter must not read as an unsafe .agent root: the
    # resolver prints its own "project interpreter not found" line. The helper
    # exits 1 only when it refuses the .agent root (its stderr says why); any
    # other non-zero exit is a crash or usage error.
    status_python="$(project_interpreter_resolve "$project_dir")" || status_python=""
    deploy_agent_report "$project_dir" "npm run $npm_script" "$npm_script" "$exit_code" "$log_file" "$status_python"
}

# deploy_agent_report <project_dir> <reproduce> <label> <exit_code> <log_file> <status_python>
# Reports one finished deploy: prints the success line or the failure banner and
# records the verdict under <project_dir>/.agent with <status_python> (empty when
# no interpreter resolved). Removes <log_file>. Returns the deploy's exit code, or
# 1 when a successful deploy's breadcrumb cannot be cleared.
deploy_agent_report() {
    local project_dir="$1" reproduce="$2" label="$3" exit_code="$4" log_file="$5" status_python="$6"
    # Durable status breadcrumb. Printing the banner to the terminal is NOT
    # enough: the launcher hands the terminal to the agent CLI, which clears
    # it on start, so the operator never sees the banner and the agent boots
    # with no idea its own config is stale. Persist the verdict where
    # session-setup.sh can read it back into the session capsule.
    # .agent is concurrent agent-owned state. The helper opens it with
    # O_NOFOLLOW|O_DIRECTORY and updates leaves by dir_fd; plain shell
    # redirection/cp/rm here would reintroduce deploy's path-swap escape.
    local status_rc=0

    if [ "$exit_code" -eq 0 ]; then
        if [ -z "$status_python" ]; then
            echo "Error: agent extensions deployed but deploy-status cleanup could not run (project interpreter missing)." >&2
            rm -f "$log_file"
            return 1
        fi
        project_python_run "$status_python" -m "$PROJECT_PACKAGE.agent_deploy.update_agent_deploy_status" clear --agent-root "$project_dir/.agent" || status_rc=$?
        if [ "$status_rc" -eq 1 ]; then
            echo "Error: agent extensions deployed but deploy-status cleanup refused an unsafe .agent root." >&2
            rm -f "$log_file"
            return 1
        elif [ "$status_rc" -ne 0 ]; then
            echo "Error: agent extensions deployed but the deploy-status helper failed (exit $status_rc)." >&2
            rm -f "$log_file"
            return 1
        fi
        echo "Agent extensions deployed ($label)"
    else
        echo ""
        echo "⚠️⚠️  AGENT-EXTENSIONS DEPLOY FAILED ($reproduce, exit $exit_code)  ⚠️⚠️"
        echo "⚠️   Deploy targets (.claude/.codex/.agents/...) may be STALE."
        echo "──── last 15 lines of deploy output ────"
        tail -15 "$log_file"
        echo "────────────────────────────────────────"
        echo "Reproduce with: $reproduce"
        if [ -z "$status_python" ]; then
            echo "Error: deploy-status update skipped (project interpreter missing)." >&2
        else
            project_python_run "$status_python" -m "$PROJECT_PACKAGE.agent_deploy.update_agent_deploy_status" record-failure \
                --agent-root "$project_dir/.agent" \
                --script "$label" \
                --exit-code "$exit_code" \
                --failure-log "$log_file" || status_rc=$?
            if [ "$status_rc" -eq 1 ]; then
                echo "Error: deploy-status update refused an unsafe .agent root." >&2
            elif [ "$status_rc" -ne 0 ]; then
                echo "Error: deploy-status helper failed (exit $status_rc)." >&2
            fi
        fi
    fi
    rm -f "$log_file"
    return "$exit_code"
}

# Only a checkout proven distinct from its primary can deploy at startup.
linked_agent_checkout() {
    local primary
    [ -f "$1/.git" ] && primary="$(project_primary_root_resolve "$1")" && ! [ "$primary" -ef "$1" ]
}

verify_agent_extensions() {
    local -a repair=("$2" -I -m "$PROJECT_PACKAGE.agent_deploy" --project-root "$1")
    if ! project_python_run "$2" -m "$PROJECT_PACKAGE.agent_deploy" --project-root "$1" --check; then
        if [ ! -w "$1" ]; then
            repair=("$2" -I -m "$PROJECT_PACKAGE.hygiene.checkout_lock" run "$1" -- "${repair[@]}")
        fi
        {
            printf 'After reconciling the reported changes, the release owner can deploy with\n'
            printf ' %q' "${repair[@]}"
            printf '\n'
        } >&2
        return 1
    fi
}

# verify_agent_workspace <workspace> <python>
verify_agent_workspace() {
    local workspace="$1" python="$2"
    if ! project_python_run "$python" -m "$PROJECT_PACKAGE.agent_deploy" --workspace --project-root "$workspace" --check; then
        printf 'After reconciling the files named above, deploy explicitly with:\n  %q -I -m %s.agent_deploy --workspace --project-root %q\n' \
            "$python" "$PROJECT_PACKAGE" "$workspace" >&2
        return 1
    fi
}

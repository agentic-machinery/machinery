#!/usr/bin/env bash
# Worktree helper — build-aware worktree management for safe code changes.
#
# Usage:
#   scripts/wt.sh create <issue-number> [description]  — create worktree for an issue
#   scripts/wt.sh list                                  — list active worktrees
#   scripts/wt.sh merge <issue-number>                  — merge worktree branch to main (build-aware)
#   scripts/wt.sh clean <issue-number>                  — remove worktree and branch
#   scripts/wt.sh status                                — show build status + active worktrees
#
# Workflow:
#   1. scripts/wt.sh create 817 "fix v4 terminology"
#   2. cd ../learn-ukrainian-wt-817 && make changes
#   3. git add/commit/push, create PR, get reviews
#   4. scripts/wt.sh merge 817   (safe during builds, blocks new builds)
#   5. scripts/wt.sh clean 817

set -euo pipefail

# Resolve the shared repository root even when this script is run from a linked
# worktree. The common Git directory belongs to the primary checkout.
SCRIPT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# This script's checkout-relative path, from its own location, for the usage text.
WT_SELF="$(basename "$(cd "$(dirname "$0")" && pwd)")/wt.sh"
GIT_COMMON_DIR="$(git -C "$SCRIPT_ROOT" rev-parse --path-format=absolute --git-common-dir)"
REPO_ROOT="$(dirname "$GIT_COMMON_DIR")"
WT_BASE="$(dirname "$REPO_ROOT")"
API_BASE="${API_BASE:-http://localhost:8765}"

red()    { printf '\033[0;31m%s\033[0m\n' "$*"; }
green()  { printf '\033[0;32m%s\033[0m\n' "$*"; }
yellow() { printf '\033[0;33m%s\033[0m\n' "$*"; }
bold()   { printf '\033[1m%s\033[0m\n' "$*"; }

# Check for active builds via API.
# Returns: 0 = no builds, 2 = builds active
# Prints build info to stdout when builds detected
check_active_builds() {
    local found=0

    # API check (skip health pre-check — curl already handles timeouts)
    local active count=""
    active=$(curl -fsS --max-time 3 "$API_BASE/api/delegate/active" 2>/dev/null || true)
    if [ -n "$active" ] && command -v jq >/dev/null 2>&1; then
        count=$(printf '%s' "$active" | jq -r 'if (.total | type) == "number" then .total elif (.tasks | type) == "array" then (.tasks | length) else 0 end' 2>/dev/null || true)
    fi
    if [ -n "$count" ] && [ "$count" -gt 0 ] 2>/dev/null; then
        echo "  API reports $count active dispatch(es)"
        found=1
    fi

    if [ $found -eq 1 ]; then
        return 2  # builds active
    fi
    return 0
}

# The one project interpreter (R66). The checkout is this script's repository.
project_python() {
    local root
    root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
    # shellcheck disable=SC1091
    source "$root/lu_machinery/lib/project_interpreter.sh" || return 127
    project_interpreter_resolve "$root"
}

# Capture build check result — avoids duplicating set +e/set -e pattern
# Sets BUILD_INFO and BUILD_RC in caller's scope
run_build_check() {
    set +e
    BUILD_INFO=$(check_active_builds 2>&1)
    BUILD_RC=$?
    set -e
}

cmd_create() {
    local issue="$1"
    local desc="${2:-issue-$issue}"
    local branch="fix/$issue-$(echo "$desc" | tr ' ' '-' | tr '[:upper:]' '[:lower:]' | sed 's/[^a-z0-9-]//g')"
    local wt_dir="$WT_BASE/learn-ukrainian-wt-$issue"

    if [ -d "$wt_dir" ]; then
        red "Worktree already exists: $wt_dir"
        exit 1
    fi

    bold "Creating worktree for #$issue..."
    cd "$REPO_ROOT"
    git worktree add -b "$branch" "$wt_dir" main
    green "Worktree created:"
    echo "  Branch: $branch"
    echo "  Path:   $wt_dir"
    echo ""
    echo "Next steps:"
    echo "  cd $wt_dir"
    echo "  # make changes, commit, push"
    echo "  git push -u origin $branch"
    echo "  gh pr create --title 'fix: description (#$issue)'"
}

cmd_list() {
    cd "$REPO_ROOT"
    bold "Active worktrees:"
    git worktree list
    echo ""

    bold "Build status:"
    run_build_check
    if [ $BUILD_RC -eq 0 ]; then
        green "No active builds"
    else
        yellow "Active builds:"
        echo "$BUILD_INFO"
    fi
}

cmd_merge() {
    local issue="$1"
    local wt_dir="$WT_BASE/learn-ukrainian-wt-$issue"
    local branch

    if [ ! -d "$wt_dir" ]; then
        red "No worktree found at $wt_dir"
        exit 1
    fi

    branch=$(git -C "$wt_dir" rev-parse --abbrev-ref HEAD)

    bold "Merging $branch to main..."

    # Check for uncommitted changes in worktree (single git call)
    if ! git -C "$wt_dir" diff --quiet HEAD 2>/dev/null; then
        red "Worktree has uncommitted changes. Commit or stash first."
        exit 1
    fi

    # Build awareness: merging is safe during builds, but inform the user
    run_build_check
    if [ $BUILD_RC -eq 2 ]; then
        yellow "Builds detected (merge is safe — code already loaded):"
        echo "$BUILD_INFO"
        yellow "Do NOT start new builds until merge + push completes."
        echo ""
        read -p "Continue merge? [y/N] " confirm
        if [ "${confirm:-n}" != "y" ] && [ "${confirm:-n}" != "Y" ]; then
            echo "Aborted."
            exit 0
        fi
    fi

    # Merge to main
    cd "$REPO_ROOT"
    git fetch origin main 2>/dev/null || true
    if ! git merge "$branch" --no-ff -m "Merge $branch into main

Closes #$issue"; then
        red "Merge failed — resolve conflicts, then: git merge --continue"
        exit 1
    fi

    green "Merged $branch into main"
    echo ""
    if [ $BUILD_RC -eq 2 ]; then
        red "REMINDER: Builds are running. Push now, but do NOT start new builds until current ones finish."
    fi
    echo "  git push origin main"
}

cmd_clean() {
    local issue="$1"
    local wt_dir="$WT_BASE/learn-ukrainian-wt-$issue"

    if [ ! -d "$wt_dir" ]; then
        yellow "No worktree at $wt_dir (may already be cleaned)"
    else
        local branch
        branch=$(git -C "$wt_dir" rev-parse --abbrev-ref HEAD)
        cd "$REPO_ROOT"
        # The guarded remover refuses (exit 3) while an unfinished dispatch
        # task claims the checkout, and waits for any dispatch attaching it (#8610).
        local interpreter rc=0
        interpreter=$(project_python)
        "$interpreter" -m lu_machinery.orchestration.worktree_claims remove "$wt_dir" --reason "wt.sh clean $issue" || rc=$?
        if [ $rc -ne 0 ]; then
            red "Worktree not removed: $wt_dir"
            exit $rc
        fi
        git branch -d "$branch" 2>/dev/null || yellow "Branch $branch not deleted (may not be merged)"
        green "Worktree removed: $wt_dir"
    fi
}

cmd_status() {
    cmd_list

    echo ""
    bold "Recent commits on main:"
    cd "$REPO_ROOT"
    git log --oneline -5
}

# Main dispatch
case "${1:-help}" in
    create)
        [ -z "${2:-}" ] && { echo "Usage: wt.sh create <issue-number> [description]"; exit 1; }
        cmd_create "$2" "${3:-}"
        ;;
    list)
        cmd_list
        ;;
    merge)
        [ -z "${2:-}" ] && { echo "Usage: wt.sh merge <issue-number>"; exit 1; }
        cmd_merge "$2"
        ;;
    clean)
        [ -z "${2:-}" ] && { echo "Usage: wt.sh clean <issue-number>"; exit 1; }
        cmd_clean "$2"
        ;;
    status)
        cmd_status
        ;;
    *)
        echo "Usage: $WT_SELF {create|list|merge|clean|status}"
        echo ""
        echo "Commands:"
        echo "  create <issue> [desc]  Create worktree + branch for issue"
        echo "  list                   Show worktrees + build status"
        echo "  merge <issue>          Merge worktree branch to main"
        echo "  clean <issue>          Remove worktree + branch"
        echo "  status                 Full status overview"
        ;;
esac

#!/usr/bin/env bash
# Keep Semgrep's directory scan so its normal ignore, size, language and rule
# filters still apply. Root-anchored literal includes only narrow that scan.
scan_args_for_diff() {
  local base=$1 changed=$2 mode=$3
  local path pattern
  local -a includes=()
  : > "$changed"
  if [[ -n "$base" ]]; then
    git diff -z --no-renames --name-only "$base" HEAD > "$changed"
  fi
  if [[ "$mode" != --pull-request && "$mode" != --changed-only ]]; then
    printf '%s\0' full .
    return
  fi
  while IFS= read -r -d '' path; do
    if [[ "$mode" == --pull-request ]]; then
      case "$path" in
        .github/workflows/ci-gate.yml|.github/workflows/semgrep-check.sh|.github/workflows/semgrep_baseline.py|\
        .github/workflows/semgrep-baseline.json|.github/workflows/pins.txt|.github/actions/uv-python/*|\
        .python-version|pyproject.toml|uv.lock|.semgrepignore|*/.semgrepignore|.gitignore|*/.gitignore)
          printf '%s\0' full .
          return
          ;;
      esac
    fi
    # The baseline also needs deleted paths. Only regular files in the tested
    # tree go to the scanner, which does not follow symlinks in a directory scan.
    if [[ -f "$path" && ! -L "$path" ]]; then
      pattern=${path//\\/\\\\}
      pattern=${pattern//\*/\\*}
      pattern=${pattern//\?/\\?}
      pattern=${pattern//\[/\\[}
      includes+=("--include=/$pattern")
    fi
  done < "$changed"
  # With no surviving targets, let Semgrep load/validate the pinned rules and
  # produce its normal empty JSON report for the baseline checker.
  if (( ${#includes[@]} == 0 )); then
    includes+=("--exclude=*")
  fi
  printf '%s\0' changed-files "${includes[@]}" .
}

if [[ ${BASH_SOURCE[0]} != "$0" ]]; then
  return
fi
set -euo pipefail

# Only git fetch needs the optional CI token.
rules_token=${SEMGREP_RULES_TOKEN:-}
unset SEMGREP_RULES_TOKEN

# GitHub Actions (both hosted and self-hosted runners) always populates these
# five job variables; agent and local shells do not set them together.
is_ci_job() {
  [[ "${GITHUB_ACTIONS:-}" == true &&
     "${GITHUB_RUN_ID:-}" =~ ^[1-9][0-9]*$ &&
     -n "${GITHUB_REPOSITORY:-}" &&
     -n "${GITHUB_WORKFLOW:-}" &&
     -n "${RUNNER_TEMP:-}" && -d "${RUNNER_TEMP}" ]]
}

repo_slug_from_origin() {
  local url slug
  url="$(git remote get-url origin 2>/dev/null || true)"
  case "$url" in
    https://github.com/*|http://github.com/*)
      slug="${url#*://github.com/}"
      ;;
    https://*@github.com/*|http://*@github.com/*)
      slug="${url#*@github.com/}"
      ;;
    ssh://git@github.com/*)
      slug="${url#ssh://git@github.com/}"
      ;;
    git@github.com:*)
      slug="${url#git@github.com:}"
      ;;
    *)
      return 1
      ;;
  esac
  slug="${slug%/}"
  slug="${slug%.git}"
  [[ "$slug" =~ ^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$ ]] || return 1
  printf '%s\n' "$slug"
}

verify_failed_run() {
  local run_id=$1
  local repo jobs_json status
  if ! repo="$(repo_slug_from_origin)"; then
    echo "Refusing: cannot determine the GitHub repository from origin to verify run ${run_id}." >&2
    exit 1
  fi
  if ! command -v gh > /dev/null 2>&1 || ! command -v jq > /dev/null 2>&1; then
    echo "Refusing: gh and jq are required to verify failed run ${run_id} in ${repo}." >&2
    exit 1
  fi
  local gh_cmd=(gh api "repos/${repo}/actions/runs/${run_id}/jobs?per_page=100")
  if command -v timeout > /dev/null 2>&1; then
    gh_cmd=(timeout 30 "${gh_cmd[@]}")
  fi
  if ! jobs_json="$("${gh_cmd[@]}" 2>/dev/null)"; then
    echo "Refusing: could not read run ${run_id} in ${repo} from GitHub." >&2
    exit 1
  fi
  if ! jq -e 'type == "object" and (.jobs | type) == "array"' <<< "$jobs_json" > /dev/null 2>&1; then
    echo "Refusing: could not parse jobs for run ${run_id} in ${repo}." >&2
    exit 1
  fi
  if jq -e --arg run_id "$run_id" 'any(.jobs[];
        .name == "SAST (Semgrep CE)"
        and ((.run_id | tostring) == $run_id)
        and .status == "completed"
        and .conclusion == "failure")' <<< "$jobs_json" > /dev/null 2>&1; then
    return 0
  fi
  status="$(jq -r '
    [.jobs[] | select(.name == "SAST (Semgrep CE)") | "\(.status)/\(.conclusion // "none")"]
    | if length == 0 then "missing" else join(",") end
  ' <<< "$jobs_json" 2>/dev/null || printf 'unknown')"
  echo "Refusing: run ${run_id} in ${repo} has no failed 'SAST (Semgrep CE)' job (${status})." >&2
  exit 1
}

acquire_server_lock() {
  local run_id=$1
  local lock_file="/tmp/machinery-semgrep-check-${EUID}.lock"
  local holder="" holder_desc=""
  if ! command -v flock > /dev/null 2>&1; then
    echo "Refusing: flock is required to run Semgrep locally." >&2
    exit 1
  fi
  exec 9>>"$lock_file"
  if ! flock -n 9; then
    IFS= read -r holder < "$lock_file" || true
    if [[ -n "$holder" ]]; then
      echo "Refusing: another Semgrep scan is already running on this server (${holder})." >&2
    else
      echo "Refusing: another Semgrep scan is already running on this server (${lock_file})." >&2
    fi
    exit 1
  fi
  holder_desc="pid=$$ run=${run_id} cwd=${PWD}"
  if [[ -n "${LEARN_UKRAINIAN_DISPATCH_TASK_ID:-}" ]]; then
    holder_desc="task=${LEARN_UKRAINIAN_DISPATCH_TASK_ID} ${holder_desc}"
  fi
  printf '%s\n' "$holder_desc" > "$lock_file"
}

has_failed_run=0
failed_run=""
pull_request=0
has_base=0
base=""
bad_args=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --pull-request)
      pull_request=1
      shift
      ;;
    --failed-run)
      has_failed_run=1
      if [[ $# -lt 2 ]]; then
        failed_run=""
        shift
      else
        failed_run=$2
        shift 2
      fi
      ;;
    --failed-run=*)
      has_failed_run=1
      failed_run=${1#--failed-run=}
      shift
      ;;
    -*)
      bad_args=1
      shift
      ;;
    *)
      if (( has_base )); then
        bad_args=1
      else
        base=$1
        has_base=1
      fi
      shift
      ;;
  esac
done

if (( ! has_failed_run )) && ! is_ci_job; then
  echo "GitHub scans every pull request; to reproduce a failed scan, give the number of the failed run: bash .github/workflows/semgrep-check.sh origin/main --failed-run <run-id>." >&2
  exit 1
fi

if (( bad_args || ! has_base )); then
  echo "Usage: $0 BASE [--pull-request] [--failed-run NUMBER]" >&2
  exit 2
fi

if (( has_failed_run )); then
  if [[ ! "$failed_run" =~ ^[1-9][0-9]*$ ]]; then
    echo "Refusing: --failed-run requires a positive numeric workflow run ID, got '${failed_run}'." >&2
    exit 2
  fi
  if [[ -z "$base" ]]; then
    echo "Refusing: --failed-run requires a base commit so only changed files are scanned." >&2
    exit 1
  fi
fi

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
if (( ! has_failed_run && pull_request )) && [[ -z "$base" ]]; then
  echo "::error::Semgrep pull-request scan requires a base commit; failing closed" >&2
  exit 1
fi
if [[ -n "$base" ]]; then
  if ! base=$(git rev-parse --verify --end-of-options "${base}^{commit}"); then
    echo "::error::Semgrep base commit is not in the checkout; failing closed" >&2
    exit 1
  fi
fi

if (( has_failed_run )); then
  verify_failed_run "$failed_run"
  acquire_server_lock "$failed_run"
fi

pins=.github/workflows/pins.txt
semgrep_version="$(sed -n 's/^SEMGREP_VERSION=//p' "$pins")"
rules_commit="$(sed -n 's/^SEMGREP_RULES_COMMIT=//p' "$pins")"
configs_text="$(sed -n 's/^SEMGREP_CONFIGS=//p' "$pins")"
read -r -a configs <<< "$configs_text"
if [[ ! "$semgrep_version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ||
      ! "$rules_commit" =~ ^[0-9a-f]{40}$ ||
      "$configs_text" == *$'\n'* || ${#configs[@]} -eq 0 ]]; then
  echo "::error::Invalid Semgrep pins in $pins" >&2
  exit 1
fi

work="$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/semgrep.XXXXXXXX")"
trap 'rm -rf -- "$work"' EXIT
venv="$work/venv"
rules="$work/rules"

if (( has_failed_run )); then
  diff_mode=--changed-only
elif (( pull_request )); then
  diff_mode=--pull-request
else
  diff_mode=""
fi

scan_args_for_diff "$base" "$work/changed" "$diff_mode" > "$work/scan-args"
mapfile -d '' -t selection < "$work/scan-args"
scan_mode=${selection[0]}
scan_args=("${selection[@]:1}")
echo "Semgrep scan mode: ${scan_mode}."

UV_PROJECT_ENVIRONMENT="$venv" uv sync --locked --no-build --only-group semgrep 9>&-
mkdir -p "$venv/home"
reported="$(env -i PATH="$venv/bin:/usr/bin:/bin" HOME="$venv/home" PYTHONSAFEPATH=1 \
  SEMGREP_SEND_METRICS=off SEMGREP_ENABLE_VERSION_CHECK=0 \
  "$venv/bin/semgrep" --version 9>&-)"
if [[ "$reported" != "$semgrep_version" ]]; then
  echo "::error::Expected semgrep ${semgrep_version}, got: ${reported}"
  exit 1
fi

git init --quiet "$rules" 9>&-
echo "Fetching semgrep-rules@${rules_commit}."
(
  export GIT_TERMINAL_PROMPT=0
  export GIT_CONFIG_COUNT=2
  export GIT_CONFIG_KEY_0=http.https://github.com/.extraheader
  export GIT_CONFIG_VALUE_0=''
  export GIT_CONFIG_KEY_1=credential.helper
  export GIT_CONFIG_VALUE_1=''
  if [[ -n "$rules_token" ]]; then
    basic="$(printf 'x-access-token:%s' "$rules_token" | base64 -w 0)"
    export GIT_CONFIG_COUNT=3
    export GIT_CONFIG_KEY_2=http.https://github.com/.extraheader
    export GIT_CONFIG_VALUE_2="AUTHORIZATION: basic ${basic}"
  fi
  git -C "$rules" fetch --quiet --depth 1 --no-tags \
    https://github.com/semgrep/semgrep-rules.git "$rules_commit"
) 9>&-
unset rules_token
git -C "$rules" -c advice.detachedHead=false checkout --quiet FETCH_HEAD 9>&-
checked_out="$(git -C "$rules" rev-parse HEAD)"
if [[ "$checked_out" != "$rules_commit" ]]; then
  echo "::error::semgrep-rules is at ${checked_out}, expected ${rules_commit}"
  exit 1
fi

args=()
for config in "${configs[@]}"; do
  dir="$rules/$config"
  if [ ! -d "$dir" ] || [ -z "$(find "$dir" -name '*.yaml' -print -quit)" ]; then
    echo "::error::Rule config ${config} is missing from the semgrep-rules checkout"
    exit 1
  fi
  args+=(--config "$dir")
done

mkdir -p "$work/home" "$work/tmp"
results="$work/results.json"
diagnostics="$work/stderr.log"
# Scanner stderr can quote repository content, so it goes to a file
# that is never printed; only its line count reaches the log.
set +e
env -i PATH="$venv/bin:/usr/bin:/bin" HOME="$work/home" TMPDIR="$work/tmp" \
  PYTHONSAFEPATH=1 SEMGREP_SEND_METRICS=off SEMGREP_ENABLE_VERSION_CHECK=0 \
  "$venv/bin/semgrep" scan "${args[@]}" \
  --metrics=off --disable-version-check --error --timeout 30 --jobs 2 \
  --json --output "$results" --quiet "${scan_args[@]}" 2> "$diagnostics" 9>&-
rc=$?
set -e
echo "Semgrep exited ${rc}; $(wc -l < "$diagnostics") stderr line(s) withheld from this log."

# Exactly one JSON object with results and errors arrays and a list of
# scanned paths; anything else (missing file, other JSON, several
# values) fails. jq's own error text can quote the input, so it is
# discarded.
if ! jq -s -e 'length == 1 and (.[0] | type == "object"
      and (.results | type) == "array" and (.errors | type) == "array"
      and (.paths.scanned | type) == "array")' \
      "$results" > /dev/null 2>&1; then
  echo "::error::Semgrep output is missing or malformed (exit ${rc}); failing closed"
  exit 1
fi
scanned="$(jq '.paths.scanned | length' "$results")"
scanned_python="$(jq '[.paths.scanned[] | select(type == "string" and endswith(".py"))] | length' "$results")"
echo "Semgrep scanned ${scanned} file(s), ${scanned_python} of them Python."
if [[ "$scan_mode" == full && ( "$scanned" -eq 0 || "$scanned_python" -eq 0 ) ]]; then
  echo "::error::Semgrep scanned no Python files; failing closed"
  exit 1
fi
if [ "$rc" -ne 0 ] && [ "$rc" -ne 1 ]; then
  echo "::error::Semgrep exited ${rc} (scan error); failing closed"
  exit 1
fi
baseline=.github/workflows/semgrep-baseline.json
checker=.github/workflows/semgrep_baseline.py
if [ ! -f "$baseline" ] || [ ! -f "$checker" ]; then
  echo "::error::The Semgrep baseline or its checker is missing; failing closed"
  exit 1
fi
"$venv/bin/python" -I -B "$checker" check --results "$results" --root . --rules-dir "$rules" \
  --baseline "$baseline" --changed "$work/changed" --base "$base" \
  --semgrep-version "$semgrep_version" --rules-commit "$rules_commit" \
  --configs "${configs[*]}" 9>&-

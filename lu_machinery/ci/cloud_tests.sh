#!/usr/bin/env bash
# Run machinery tests inside a Claude cloud session the way tests.yml runs them.
#
#   cloud_tests.sh RUN COMMIT SHARD SHARDS [TEST_PATH...]
#
# Ask a session to run the command again until it prints the last part. The first call with a run
# ID (run- and 12 hexadecimal digits) starts the run in the background. Every call then waits up to nine minutes (a session stops a
# command after ten) and prints one line:
#
#   CLOUD-TESTS RUN running 540s
#   CLOUD-TESTS RUN part 1/3 <base64>     call again for the next part
#   CLOUD-TESTS RUN part 3/3 <base64>     the last part
#
# The parts joined are zlib-compressed JSON. They are short because a session log keeps only
# the start of a command's output.
#
# The session machine has an older Git and PostgreSQL than CI and no bubblewrap, so the
# tests run in a container of CI's Ubuntu release, as an ordinary user, from an installed
# wheel and with an empty environment.
set -euo pipefail

case "${1:-}" in
  in-container | as-runner) readonly state=/work ;; # the same folder; some tests hide /tmp
  *) readonly state=/tmp/cloud-tests-v2 ;;          # not-a-parameter: a folder of the throwaway session machine
esac
readonly ca_bundle=/etc/ssl/certs/ca-certificates.crt # not-a-parameter: Ubuntu's own path
readonly local_bin=/usr/local/bin                     # not-a-parameter: setup_bubblewrap.sh installs there
readonly image=ubuntu:26.04
readonly browsers=/opt/pw-browsers        # not-a-parameter: the session image's Chromium
# uv's own mirror is not reachable from a session.
readonly python_url=https://github.com/astral-sh/python-build-standalone/releases/download
readonly node_url=https://nodejs.org/dist # not-a-parameter: the publisher of the pinned archive
readonly call_seconds=540 # not-a-parameter: a session stops a command after ten minutes
readonly run_seconds=3300 # not-a-parameter: ends before the caller's hour does
self="$(readlink -f -- "${BASH_SOURCE[0]}")"
readonly self

pin() { sed -n "s/^$1=//p" "$state/repo/.github/workflows/pins.txt"; }

fetch_archive() { # URL SHA256 DESTINATION
  curl -fsSL --retry 3 --max-time 120 -o "$3" "$1" # not-a-parameter: one small download
  printf '%s  %s\n' "$2" "$3" | sha256sum --check --quiet
}

# On the session machine: fetch the commit as actions/checkout does, then enter the container.
run_host() {
  local commit="$1" origin ca variable
  local -a passed=()
  origin="$(git remote get-url origin)"
  # Mount only these children. The session state itself stays private to the host user.
  mkdir "$state/repo" "$state/runner"
  git init --quiet "$state/repo"
  git -C "$state/repo" remote add origin "$origin"
  git -C "$state/repo" fetch --quiet --depth 1 origin "$commit"
  git -C "$state/repo" -c advice.detachedHead=false checkout --quiet FETCH_HEAD
  [ "$(git -C "$state/repo" rev-parse HEAD)" = "$commit" ]

  docker info > /dev/null 2>&1 || (dockerd > "$state/dockerd.log" 2>&1 &)
  timeout 60 bash -c 'until docker info > /dev/null 2>&1; do sleep 1; done' # not-a-parameter: a local daemon's start

  ca="${SSL_CERT_FILE:-$ca_bundle}"
  for variable in http_proxy https_proxy no_proxy HTTP_PROXY HTTPS_PROXY NO_PROXY; do
    [ -z "${!variable:-}" ] || passed+=(--env "$variable")
  done
  # As on a runner: the first PID namespace (process liveness is proven only there), temporary
  # folders on a disk that can hold an overlay mount, and as many open files as the session allows.
  mkdir -m 1777 "$state/tmp" "$state/var-tmp"
  local -a temporary=(--volume "$state/tmp:/tmp" --volume "$state/var-tmp:/var/tmp") # not-a-parameter: Linux's own paths
  docker run --rm --cidfile "$state/container" --privileged --network host --pid host --ulimit "nofile=$(ulimit -Hn)" "${passed[@]}" \
    "${temporary[@]}" --volume "$browsers:$browsers:ro" \
    --volume "$state/repo:/work/repo" --volume "$state/runner:/work/runner" \
    --volume "$self:/cloud_tests.sh:ro" --volume "$ca:/session-ca.crt:ro" \
    "$image" bash /cloud_tests.sh in-container "$@"
}

# In the container, as root: the tools of the hosted runner image that the tests use.
run_container() {
  export DEBIAN_FRONTEND=noninteractive RUNNER_TEMP="$state/runner"
  export LEARN_UKRAINIAN_CP_PG_DSN=postgresql://postgres:postgres@localhost:5432/lu
  apt-get update -qq
  apt-get install -qq -y --no-install-recommends bubblewrap ca-certificates curl file gh git git-lfs jq libatomic1 lsof make \
    openssh-client openssh-server postgresql procps python3 rsync shellcheck strace sudo tmux unzip xz-utils zip \
    libasound2t64 libatk-bridge2.0-0t64 libcairo2 libcups2t64 libgbm1 libnss3 libpango-1.0-0 libxcomposite1 \
    libxdamage1 libxfixes3 libxkbcommon0 libxrandr2 > /dev/null # the last two lines: Chromium's libraries
  ln -s "$browsers/chromium" /usr/bin/chromium
  cat /session-ca.crt >> "$ca_bundle"
  printf '[global]\ncert = %s\n' "$ca_bundle" > /etc/pip.conf # not-a-parameter: pip's own path
  export SSL_CERT_FILE="$ca_bundle" NODE_EXTRA_CA_CERTS=/session-ca.crt

  # start_postgres.sh starts the cluster through systemd, which a container does not have.
  mkdir "$RUNNER_TEMP/shim"
  printf '#!/bin/sh\nexec pg_ctlcluster 18 main start\n' > "$RUNNER_TEMP/shim/systemctl"
  chmod +x "$RUNNER_TEMP/shim/systemctl"
  sed 's/^sudo systemctl start postgresql.service$/systemctl start postgresql.service/' \
    "$state/repo/lu_machinery/ci/start_postgres.sh" > "$state/repo/lu_machinery/ci/.start_postgres.sh"
  PATH="$RUNNER_TEMP/shim:$PATH" bash "$state/repo/lu_machinery/ci/.start_postgres.sh"
  rm "$state/repo/lu_machinery/ci/.start_postgres.sh"

  fetch_archive "https://github.com/astral-sh/uv/releases/download/$(pin UV_VERSION)/uv-x86_64-unknown-linux-gnu.tar.gz" \
    "$(pin UV_LINUX_X86_64_SHA256)" "$RUNNER_TEMP/uv.tar.gz"
  tar -xzf "$RUNNER_TEMP/uv.tar.gz" -C "$local_bin" --strip-components=1
  fetch_archive "$node_url/v$(pin NODE_VERSION)/node-v$(pin NODE_VERSION)-linux-x64.tar.xz" \
    "$(pin NODE_LINUX_X64_SHA256)" "$RUNNER_TEMP/node.tar.xz"
  mkdir "$RUNNER_TEMP/node"
  tar -xJf "$RUNNER_TEMP/node.tar.xz" -C "$RUNNER_TEMP/node" --strip-components=1

  useradd --create-home --uid 1001 --shell /bin/bash runner
  chown -R runner: "$state/repo" "$RUNNER_TEMP"
  # Not runuser: PAM would copy the open-files limit of the session's first process.
  setpriv --reuid=runner --regid=runner --init-groups env HOME="$(getent passwd runner | cut -d: -f6)" \
    PATH="$RUNNER_TEMP/node/bin:$local_bin:/usr/bin:/bin" bash /cloud_tests.sh as-runner "$@"
}

# In the container, as the ordinary user: tests.yml's install steps and its pytest command.
run_tests() {
  local commit="$1" shard="$2" shards="$3" venv="$RUNNER_TEMP/test-venv" work="$RUNNER_TEMP/pytest"
  local dist="$RUNNER_TEMP/dist" prefix path started code=0
  shift 3
  [[ "$RUNNER_TEMP" == "$state/runner" ]]
  cd "$state/repo"
  export UV_PYTHON_PREFERENCE=only-managed UV_PYTHON_INSTALL_MIRROR="$python_url"
  UV_PROJECT_ENVIRONMENT="$venv" uv sync --quiet --locked --no-build --no-install-project --all-extras \
    --group test --group typecheck
  UV_PROJECT_ENVIRONMENT="$RUNNER_TEMP/build-venv" uv sync --quiet --locked --no-build --only-group build
  mkdir "$RUNNER_TEMP/src"
  mkdir -p "$work/home" "$work/tmp" "$work/toolchain"
  git archive --format=tar HEAD | tar -x -C "$RUNNER_TEMP/src"
  "$RUNNER_TEMP/build-venv/bin/python" -I -m build --wheel --no-isolation --outdir "$dist" "$RUNNER_TEMP/src" > /dev/null
  "$venv/bin/python" -I -m pip install --quiet --no-index --no-deps "$dist"/*.whl
  prefix="$("$venv/bin/python" -I -c 'from lu_machinery.agent_runtime.adapters.acpx import prepare_node_dependencies as p; print(p() or "")')"
  if [ -n "$prefix" ]; then
    npm ci --silent --ignore-scripts --no-audit --no-fund --prefix="$prefix" --cache="$RUNNER_TEMP/npm"
    "$venv/bin/python" -I -c 'import pathlib, sys; from lu_machinery.agent_runtime.adapters.acpx import seal_node_dependencies as s; s(cache=pathlib.Path(sys.argv[1]))' "$RUNNER_TEMP/npm"
  fi

  # The manifest's [run] files, as in tests.yml: all of them, or those named or in a named folder.
  awk '$0 == "# [run]" {run = 1; next} /^# \[[a-z]+\]$/ {run = 0} run && /^tests\//' tests/machinery_tests.txt |
    sort > "$work/all"
  if [ "$#" -gt 0 ]; then
    for path in "$@"; do
      awk -v path="${path%/}" '$0 == path || index($0, path "/") == 1' "$work/all" > "$work/match"
      if [ ! -s "$work/match" ]; then
        echo "$path names no [run] file of tests/machinery_tests.txt" >&2
        return 1
      fi
      cat "$work/match"
    done | sort -u > "$work/chosen"
    mv "$work/chosen" "$work/all"
  fi
  "$venv/bin/python" -I -B -m lu_machinery.ci.split_tests split --shard "$shard" --of "$shards" \
    --durations tests/pytest_shard_weights.json --history /dev/null < "$work/all" > "$work/files"
  mapfile -t files < "$work/files"
  [ "${#files[@]}" -gt 0 ]

  local -a scanners=()
  if grep -Fxq tests/packaging/test_machinery_prepublication_gate.py "$work/files"; then
    mkdir "$RUNNER_TEMP/trufflehog"
    fetch_archive "https://github.com/trufflesecurity/trufflehog/releases/download/v$(pin TRUFFLEHOG_VERSION)/trufflehog_$(pin TRUFFLEHOG_VERSION)_linux_amd64.tar.gz" \
      "$(pin TRUFFLEHOG_LINUX_AMD64_SHA256)" "$RUNNER_TEMP/trufflehog.tar.gz"
    tar -xzf "$RUNNER_TEMP/trufflehog.tar.gz" -C "$RUNNER_TEMP/trufflehog" trufflehog
    UV_PROJECT_ENVIRONMENT="$RUNNER_TEMP/semgrep-venv" uv sync --quiet --locked --no-build --only-group semgrep
    git init --quiet "$RUNNER_TEMP/semgrep-rules"
    git -C "$RUNNER_TEMP/semgrep-rules" fetch --quiet --depth 1 "$(pin SEMGREP_RULES_REPOSITORY).git" "$(pin SEMGREP_RULES_COMMIT)"
    git -C "$RUNNER_TEMP/semgrep-rules" -c advice.detachedHead=false checkout --quiet FETCH_HEAD
    scanners=(MACHINERY_GATE_SEMGREP_VENV="$RUNNER_TEMP/semgrep-venv" MACHINERY_GATE_RULES_SOURCE="$RUNNER_TEMP/semgrep-rules")
  fi

  ln -s "$RUNNER_TEMP/node/bin/node" "$RUNNER_TEMP/node/bin/npm" "$local_bin/bwrap" "$work/toolchain/"
  # Only the fresh clone and archive made for this container can shadow the installed wheel.
  rm -r -- lu_machinery "$RUNNER_TEMP/src"
  started=$SECONDS
  local -a limits=(-o timeout=120 -o timeout_method=thread -o xfail_strict=true) # not-a-parameter: the values of tests.yml
  env -i PATH="$work/toolchain:/usr/bin:/bin:$RUNNER_TEMP/trufflehog" HOME="$work/home" TMPDIR="$work/tmp" \
    LU_TEST_WHEEL="$(echo "$dist"/*.whl)" LEARN_UKRAINIAN_CP_PG_DSN="$LEARN_UKRAINIAN_CP_PG_DSN" \
    LEARN_UKRAINIAN_PYTHON="$venv/bin/python" "${scanners[@]}" \
    "$venv/bin/python" -I -B -m pytest -n logical --dist=worksteal --max-worker-restart=0 -p no:cacheprovider \
    --rootdir="$PWD" -o addopts= "${limits[@]}" -o faulthandler_timeout=0 \
    -W ignore::DeprecationWarning -q --tb=short --junitxml="$work/pytest.xml" "${files[@]}" || code=$?
  "$venv/bin/python" -I - "$commit" "$shard" "$shards" "$code" "$((SECONDS - started))" "$work/files" \
    "$work/pytest.xml" "$local_bin/bwrap" "$@" > "$RUNNER_TEMP/result.json" <<'PY'
import collections
import json
import pathlib
import subprocess
import sys

from lu_machinery.ci import pg_skip_guard
from lu_machinery.ci.junit_results import parse_junit

commit, shard, shards, code, seconds, files, junit, bwrap, *paths = sys.argv[1:]
results = parse_junit([pathlib.Path(junit)])
files = pathlib.Path(files).read_text().splitlines()
bad = [(r.node_id, r.outcome, r.message) for r in results if r.outcome in ("failed", "error")]
# As tests.yml: a file without a passing test, or a skipped Postgres test, fails the run.
# parse_junit reads a class whose name does not start with "Test" as one more folder of the path, so a name that is
# no file belongs to the file above it.
names = {r.node_id.split("::")[0] for r in results if r.outcome == "passed"}
passed = {next((file for file in (name, *(f"{folder}.py" for folder in pathlib.Path(name).parents))
                if pathlib.Path(file).is_file()), name) for name in names}
silent = [(path, "error", "no test of this file passed") for path in files if path not in passed]
skips = pg_skip_guard.check(results, pg_skip_guard.postgres_test_files(pathlib.Path.cwd()))[0]
bad = [*silent, *(("Postgres tests", "error", problem) for problem in skips), *bad]
tools = [["git", "--version"], [bwrap, "--version"], ["psql", "--version"], [sys.executable, "--version"]]
print(json.dumps({
    "commit": commit, "shard": int(shard), "shards": int(shards), "paths": paths, "exit": int(code) or int(bool(bad)), "test_seconds": int(seconds),
    "files": len(files), "counts": collections.Counter(r.outcome for r in results),
    "failures": [{"test": test, "outcome": outcome, "reason": " ".join(reason.split())[:240 if len(bad) > 20 else 1200]}
                 for test, outcome, reason in bad[:150]],
    "failures_omitted": max(0, len(bad) - 150),
    "tools": [subprocess.run(t, capture_output=True, text=True, check=True).stdout.strip() for t in tools],
}))
PY
}

# The detached run: whatever happens, leave a result to report.
run_detached() {
  local began=$SECONDS container left stopped=true
  timeout --kill-after=10 "$run_seconds" bash "$self" on-host "$@" > "$state/log" 2>&1 || true
  # A container outlives its killed client. Only Docker's own answer that it is gone lets the session be used again.
  if [ -e "$state/container" ]; then
    container="$(cat "$state/container")"
    timeout 60 docker rm --force "$container" > /dev/null 2>&1 || true # not-a-parameter: Docker kills after ten seconds
    left="$(timeout 60 docker ps --all --quiet --filter "id=$container" 2>&1)" && [ -z "$left" ] || stopped=false # not-a-parameter: one local query
  fi
  python3 - "$state" "$((SECONDS - began))" "$stopped" "$@" <<'PY'
import base64
import json
import pathlib
import re
import sys
import zlib

state, seconds, stopped, commit, shard, shards = pathlib.Path(sys.argv[1]), *sys.argv[2:7]
try:
    result = json.loads((state / "runner" / "result.json").read_text())
except (OSError, ValueError):
    tail = (state / "log").read_text(errors="replace")[-3000:]
    result = {"commit": commit, "shard": int(shard), "shards": int(shards), "error": re.sub(r"//[^@/\s]*@", "//", tail)}
result |= {"seconds": int(seconds), "stopped": stopped == "true"}
while True:
    text = base64.b64encode(zlib.compress(json.dumps(result).encode(), 9)).decode()
    # A session log keeps about 200 events, two for each part, so 40 parts are there even when it is read late.
    if len(text) <= 40 * 300 or not result.get("failures"):
        break
    del result["failures"][-1]
    result["failures_omitted"] += 1
parts = [text[i:i + 300] for i in range(0, len(text), 300)]
(state / "parts.new").write_text("".join(f"part {n}/{len(parts)} {p}\n" for n, p in enumerate(parts, 1)))
(state / "parts.new").rename(state / "parts")
PY
}

case "${1:-}" in
  detached) shift; run_detached "$@" ;;
  on-host) shift; run_host "$@" ;;
  in-container) shift; run_container "$@" ;;
  as-runner) shift; run_tests "$@" ;;
  *)
    if [ "${CLAUDE_CODE_REMOTE:-}" != true ]; then
      echo "cloud_tests.sh runs only in a Claude cloud session" >&2
      exit 2
    fi
    if ! [[ "$#" -ge 4 && "$1" =~ ^run-[0-9a-f]{12}$ && "$2" =~ ^[0-9a-f]{40}$ &&
      "$3" =~ ^[1-9][0-9]?$ && "$4" =~ ^[1-9][0-9]?$ && "$3" -le "$4" ]]; then
      echo "usage: cloud_tests.sh RUN COMMIT SHARD SHARDS [TEST_PATH...]" >&2
      exit 2
    fi
    # A new run ID starts a new run; the same one asks for the next part of its result.
    run="$1"
    shift
    # Reuse only private state created by this script. Older sessions used a different,
    # unmarked directory. Never adopt it or follow a pre-existing link under /tmp.
    previous=
    if [[ -e "$state" || -L "$state" ]]; then
      if [[ -L "$state" || ! -d "$state" || ! -O "$state" || "$(stat -c %a -- "$state")" != 700 ||
            ! -f "$state/.cloud-tests" || -L "$state/.cloud-tests" || ! -f "$state/run" || -L "$state/run" ]]; then
        echo "refusing to reuse unrecognized cloud test state" >&2
        exit 1
      fi
      previous="$(cat "$state/run")"
      [[ "$previous" =~ ^run-[0-9a-f]{12}$ ]]
      if [ "$previous" != "$run" ]; then
        rm -r -- "$state"
      fi
    fi
    if [ "$previous" != "$run" ]; then
      mkdir -m 700 "$state"
      touch "$state/.cloud-tests"
      echo "$run" > "$state/run"
      date +%s > "$state/started"
      setsid nohup bash "$self" detached "$@" > /dev/null 2>&1 < /dev/null &
    fi
    deadline=$((SECONDS + call_seconds))
    until [ -f "$state/parts" ] || [ "$SECONDS" -ge "$deadline" ]; do sleep 1; done
    if [ ! -f "$state/parts" ]; then
      echo "CLOUD-TESTS $run running $(($(date +%s) - $(cat "$state/started")))s"
      exit 0
    fi
    # Hand out the next part, and the last one again on any further call.
    next=$(($(cat "$state/next" 2> /dev/null || echo 0) + 1))
    total="$(wc -l < "$state/parts")"
    [ "$next" -le "$total" ] || next=$total
    echo "$next" > "$state/next"
    echo "CLOUD-TESTS $run $(sed -n "${next}p" "$state/parts")"
    ;;
esac

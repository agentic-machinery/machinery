#!/usr/bin/env bash
# Steps of .github/workflows/test-prune-evidence.yml (CI runners only; never on a shared host).
#
# The environment mirrors .github/workflows/tests.yml: uv.lock dependencies, the wheel built from
# the base checkout installed with --no-deps, the checkout's lu_machinery removed so tests and their children import
# the wheel, and pytest under `env -i` with a temporary HOME and TMPDIR.
#
# Usage: ci_test_env.sh install | node-pins | node-seal | coverage SHARD SHARDS | mutate LEG LEGS | report
# Run from the root of the base checkout; the skill scripts come from $PRUNE_TOOLS (the head checkout).
set -euo pipefail

work="$RUNNER_TEMP/prune"
venv="$RUNNER_TEMP/test-venv"
MANIFEST="${MANIFEST:?the workflow sets MANIFEST}"
# Time limit of one mutate leg. Worst case per pass: budget + one in-flight mutant and its kill
# confirmation (2 x 300 s), twice (base and merge commit), plus about 15 minutes of setup and
# collection, under the workflow's mutate timeout-minutes (200): 2 x (45 + 10) + 15 = 125 minutes.
MUTATE_BUDGET=2700
tools="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

die() {
  echo "::error::$*"
  exit 1
}

install_env() {
  rm -rf "$venv"
  UV_PROJECT_ENVIRONMENT="$venv" uv sync --locked --no-build --no-install-project --all-extras \
    --group test --group typecheck
  "$venv/bin/python" -I -m pip check --disable-pip-version-check
  local build="$RUNNER_TEMP/installed-wheel"
  rm -rf "$build"
  mkdir -p "$build/src" "$build/dist"
  git archive --format=tar HEAD | tar -x -C "$build/src"
  python -I -m venv "$build/build-venv"
  cat > "$build/build-requirements.txt" <<'REQUIREMENTS'
build==1.6.1 \
    --hash=sha256:ecd351a4be9d35a9eaaba244a7687143c9c7d4aea6ac964e7e7ddab20cbcf4e7
packaging==26.3 \
    --hash=sha256:d7193f7c8e4e93f444fde0262bf90af30e16fa0ad0ad44cb553c87339b23cd1c
pyproject-hooks==1.2.0 \
    --hash=sha256:9e5c6bfa8dcc30091c74b0cf803c81fdd29d94f01992a7707bc97babb1141913
setuptools==84.1.0 \
    --hash=sha256:5231689c6ac8156cd155cfb98c3fd6fb252c3e7e9bd3d78b64d3c55f132624c9
REQUIREMENTS
  "$build/build-venv/bin/python" -I -m pip install --no-cache-dir --disable-pip-version-check \
    --no-input --require-hashes --only-binary=:all: --requirement "$build/build-requirements.txt"
  "$build/build-venv/bin/python" -I -m build --sdist --wheel --no-isolation --outdir "$build/dist" "$build/src"
  local wheel version digest
  wheel="$(find "$build/dist" -maxdepth 1 -name 'lu_machinery-*-py3-none-any.whl')"
  [ "$(printf '%s\n' "$wheel" | grep -c .)" = 1 ] || die "expected one wheel, got: ${wheel}"
  version="$(python -I -c 'import sys, tomllib; print(tomllib.load(open(sys.argv[1], "rb"))["project"]["version"])' "$build/src/pyproject.toml")"
  digest="$(sha256sum "$wheel" | cut -d' ' -f1)"
  printf 'lu-machinery==%s \\\n    --hash=sha256:%s\n' "$version" "$digest" > "$build/wheel.lock"
  "$venv/bin/python" -I -m pip install --no-cache-dir --disable-pip-version-check --no-input \
    --no-index --find-links "$build/dist" --no-deps --require-hashes --requirement "$build/wheel.lock"
  "$venv/bin/python" -I -m pip check --disable-pip-version-check
}

node_pins() {
  LC_ALL=C awk -F= '
    $1 == "NODE_VERSION" || $1 == "NPM_VERSION" {
      if (NF != 2 || $2 !~ /^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$/ || $1 in versions)
        invalid = 1
      versions[$1] = $2
    }
    END {
      if (invalid || !("NODE_VERSION" in versions) || !("NPM_VERSION" in versions))
        exit 1
      printf "node=%s\nnpm=%s\n", versions["NODE_VERSION"], versions["NPM_VERSION"]
    }
  ' .github/workflows/pins.txt || die "expected exactly one Node and one npm patch version in pins.txt"
}

node_seal() {
  umask 022
  local prefix cache="$RUNNER_TEMP/acp-npm-cache"
  prefix="$(cd "$RUNNER_TEMP" && env -u PYTHONPATH "$venv/bin/python" -I -c 'from lu_machinery.agent_runtime.adapters.acpx import prepare_node_dependencies; print(prepare_node_dependencies() or "")')"
  if [ -n "$prefix" ]; then
    (cd "$RUNNER_TEMP" && npm ci --ignore-scripts --no-audit --no-fund --prefix="$prefix" --cache="$cache")
    (cd "$RUNNER_TEMP" && env -u PYTHONPATH "$venv/bin/python" -I -c 'from pathlib import Path; import sys; from lu_machinery.agent_runtime.adapters.acpx import seal_node_dependencies; print(seal_node_dependencies(cache=Path(sys.argv[1])))' "$cache")
  fi
}

# The [run] files of a manifest, sorted so every directory stays contiguous (tests.yml).
run_files() {
  python -I -B - "$1" <<'PY'
import re
import sys

section = None
files = []
for line in open(sys.argv[1], encoding="utf-8").read().splitlines():
    header = re.fullmatch(r"# \[(\w+)\]", line)
    if header:
        section = header.group(1)
    elif section == "run" and line.strip() and not line.startswith("#"):
        files.append(line.strip())
if not files:
    sys.exit("the manifest lists no [run] file")
print("\n".join(sorted(files)))
PY
}

# Remove the checkout's package so tests import the wheel; link the launcher toolchain.
prepare_tests() {
  mkdir -p "$work/home" "$work/tmp" "$work/toolchain"
  rm -rf lu_machinery "$RUNNER_TEMP/installed-wheel/src"
  local tool found
  for tool in node npm; do
    found="$(command -v "$tool")" || die "${tool} is not on the runner PATH"
    ln -sfn "$found" "$work/toolchain/$tool"
  done
  ln -sfn /usr/local/bin/bwrap "$work/toolchain/bwrap"
  site="$("$venv/bin/python" -I -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"
  cp "$tools/prune_pytest_plugin.py" "$site/prune_pytest_plugin.py"
  wheel_path="$(find "$RUNNER_TEMP/installed-wheel/dist" -name '*.whl')"
  pytest_env=(env -i PATH="$work/toolchain:/usr/bin:/bin" HOME="$work/home" TMPDIR="$work/tmp"
    LU_TEST_WHEEL="$wheel_path" LEARN_UKRAINIAN_CP_PG_DSN="$LEARN_UKRAINIAN_CP_PG_DSN"
    LEARN_UKRAINIAN_PYTHON="$venv/bin/python")
  pytest_cmd=("$venv/bin/python" -I -B -m pytest -p no:cacheprovider --rootdir="$PWD" -o addopts=
    -o timeout=120 -o timeout_method=thread -o faulthandler_timeout=0 -W ignore::DeprecationWarning)
}

coverage_shard() {
  local shard="$1" shards="$2"
  mkdir -p "$work/out/cov"
  run_files "$MANIFEST" > "$work/all-run-files"
  "$venv/bin/python" -I -B -m lu_machinery.ci.split_tests split --shard "$shard" --of "$shards" \
    --durations lu_machinery/ci/pytest-file-durations.json --history /dev/null \
    < "$work/all-run-files" > "$work/run-files"
  mapfile -t files < "$work/run-files"
  [ "${#files[@]}" -gt 0 ] || die "shard ${shard} has no file"
  prepare_tests
  # Every Python process of the test venv runs this hook at start ("python -I" and "env -i" too):
  # a process started by a test measures itself under that test's node id (prune_pytest_plugin.py).
  local children="$work/children" hook="$site/prune_child_coverage.pth"
  mkdir -p "$children"
  "$venv/bin/python" -I -S -c 'import json, sys; open(sys.argv[1], "w").write(
    "import prune_pytest_plugin; prune_pytest_plugin.child_startup(%s)\n" % json.dumps(sys.argv[2]))' "$hook" "$children"
  set +e
  "${pytest_env[@]}" PRUNE_COV_DATA="$work/out/cov/coverage" PRUNE_COV_SOURCE=lu_machinery,agents_extensions \
    PRUNE_CHILD_DIR="$children" \
    "${pytest_cmd[@]}" -p prune_pytest_plugin -n logical --max-worker-restart=0 -q --tb=no -rN \
    --junitxml="$work/out/pytest.xml" "${files[@]}"
  local rc=$?
  set -e
  rm -f "$hook"
  echo "$rc" > "$work/out/pytest-exit"
  # Test failures are evidence; a run without a report or coverage data is not.
  [ -f "$work/out/pytest.xml" ] || die "pytest (exit ${rc}) wrote no JUnit report"
  local data records
  mapfile -t data < <(find "$work/out/cov" -name 'coverage.*' ! -name '*.json' | sort)
  [ "${#data[@]}" -gt 0 ] || die "pytest (exit ${rc}) wrote no coverage data"
  # One data file per measured process (thousands of children): combine them into one for upload.
  printf '%s\0' "${data[@]}" | xargs -0 "$venv/bin/python" -I -m coverage combine --append \
    --data-file="$work/out/cov/coverage.shard-${shard}"
  # One JSON line per measuring process; a record that was cut off mid-write stays a ".partial".
  find "$work/out/cov" -name 'coverage.process.*.json' -print0 | sort -z | xargs -0 cat > "$work/out/processes.jsonl"
  records="$(find "$work/out/cov" -name 'coverage.process.*.json' | wc -l)"
  find "$work/out/cov" -name 'coverage.process.*.json' -delete
  [ "$records" -gt 0 ] || die "pytest (exit ${rc}) wrote no process record"
  echo "shard ${shard}: pytest exit ${rc}, ${#files[@]} file(s), ${#data[@]} data file(s), ${records} process record(s)"
}

collect_ids() {
  # Node ids of the manifest's [run] files in the tests/ tree currently in place, collected in the
  # same six slices the coverage shards ran, so every collection session matches a CI session.
  # A module that fails to collect is printed and recorded; the caller then refuses the after-score.
  local manifest="$1" out="$2" label="$3" shard rc
  run_files "$manifest" > "$work/collect-all"
  : > "$out.raw"
  for shard in 1 2 3 4 5 6; do
    "$venv/bin/python" -I -B -m lu_machinery.ci.split_tests split --shard "$shard" --of 6 \
      --durations "$work/durations.json" --history /dev/null \
      < "$work/collect-all" > "$work/collect-slice"
    mapfile -t files < "$work/collect-slice"
    [ "${#files[@]}" -gt 0 ] || continue
    set +e
    "${pytest_env[@]}" "${pytest_cmd[@]}" --collect-only -q --continue-on-collection-errors "${files[@]}" \
      > "$work/collect.txt" 2>&1
    rc=$?
    set -e
    grep '::' "$work/collect.txt" >> "$out.raw" || true
    if [ "$rc" != 0 ]; then
      echo "::warning::${label} collection slice ${shard} exited ${rc}; its tail follows"
      tail -n 40 "$work/collect.txt"
      { grep -E '^ERROR ' "$work/collect.txt" || echo "slice ${shard}: exit ${rc}"; } >> "$work/out/collect-errors-${label}.txt"
    fi
  done
  sort -u "$out.raw" > "$out"
  [ -s "$out" ] || die "collection found no test for ${manifest}"
}

mutate_leg() {
  local leg="$1" legs="$2" out="$work/out"
  mkdir -p "$out"
  local pr_head="false" comparable="true"
  if [ "$GITHUB_EVENT_NAME" = pull_request ]; then
    pr_head="true"
    # Only tests and the skill's own files may differ, or the after-score compares different
    # code and is reported as not comparable.
    python -I -B - . prune-head > "$out/tree-diff.txt" <<'PY'
import hashlib
import os
import sys
from pathlib import Path

ALLOWED = ("tests/", "agents_extensions/shared/skills/test-prune/", ".github/workflows/test-prune-evidence.yml",
           "MANIFEST.in", "lu_machinery/agent_deploy/release.v1.json")


def tree(root):
    out = {}
    for base, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in (".git", "prune-head")]
        for name in names:
            path = Path(base, name)
            if not path.is_symlink():
                out[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


base, head = tree(sys.argv[1]), tree(sys.argv[2])
for path in sorted(set(base) | set(head)):
    if base.get(path) != head.get(path):
        print(("allowed " if path.startswith(ALLOWED) else "outside ") + path)
PY
    if grep -q '^outside ' "$out/tree-diff.txt"; then
      comparable="false"
    fi
  fi
  # prepare_tests removes the checkout's lu_machinery: keep the split weights first.
  cp lu_machinery/ci/pytest-file-durations.json "$work/durations.json"
  prepare_tests
  mapfile -t data < <(find "$work/shards" -path '*/cov/coverage.*' ! -name '*.json' | sort)
  [ "${#data[@]}" -gt 0 ] || die "no coverage data downloaded"
  "$venv/bin/python" -I -m coverage combine --keep --data-file="$work/combined" "${data[@]}"
  if [ "$leg" = 1 ]; then
    mapfile -t processes < <(find "$work/shards" -name processes.jsonl | sort)
    mapfile -t junit < <(find "$work/shards" -name pytest.xml | sort)
    "$venv/bin/python" -I "$tools/prune_evidence.py" redundancy --data "$work/combined" --repo-root . \
      --processes "${processes[@]}" --junit "${junit[@]}" --out "$out/redundancy.json"
  fi
  collect_ids "$MANIFEST" "$work/base-ids.txt" base
  : > "$out/deleted.txt"
  : > "$out/added.txt"
  if [ "$pr_head" = true ]; then
    mv tests "$work/tests.base"
    cp -a prune-head/tests tests
    collect_ids "$MANIFEST" "$work/head-ids.txt" head
    rm -rf tests
    mv "$work/tests.base" tests
    if compgen -G "$out/collect-errors-*.txt" > /dev/null; then
      # A module that did not collect hides its tests from both lists: no deletion evidence.
      comparable="false"
    fi
    comm -23 "$work/base-ids.txt" "$work/head-ids.txt" > "$out/deleted.txt"
    comm -13 "$work/base-ids.txt" "$work/head-ids.txt" > "$out/added.txt"
  fi
  local command
  # xdist with the plugin's isolated-worker hook (inert without PRUNE_COV_DATA), as in coverage.
  command="$(printf '%q ' "${pytest_env[@]}" "${pytest_cmd[@]}" -p prune_pytest_plugin -n logical \
    --max-worker-restart=0 -q --tb=no -rN)"
  "$venv/bin/python" -I "$tools/prune_evidence.py" mutate --package-root "$site" --package lu_machinery \
    --coverage "$work/combined" --focus "$out/deleted.txt" --available "$work/base-ids.txt" \
    --seed "$PRUNE_SEED" --slice "$leg" --of "$legs" --budget "$MUTATE_BUDGET" \
    --pytest-command "$command" \
    --out "$out/before.json"
  if [ "$pr_head" = true ] && [ "$comparable" = true ] && { [ -s "$out/deleted.txt" ] || [ -s "$out/added.txt" ]; }; then
    mv tests "$work/tests.base"
    cp -a prune-head/tests tests
    "$venv/bin/python" -I "$tools/prune_evidence.py" mutate --package-root "$site" --package lu_machinery \
      --reuse "$out/before.json" --exclude "$out/deleted.txt" --available "$work/head-ids.txt" \
      --added "$out/added.txt" --seed "$PRUNE_SEED" --budget "$MUTATE_BUDGET" \
      --pytest-command "$command" \
      --out "$out/after.json"
    rm -rf tests
    mv "$work/tests.base" tests
  fi
  printf '{"leg": %s, "pull_request": %s, "comparable": %s, "base_tests": %s, "deleted": %s, "added": %s}\n' \
    "$leg" "$pr_head" "$comparable" "$(wc -l < "$work/base-ids.txt")" "$(wc -l < "$out/deleted.txt")" \
    "$(wc -l < "$out/added.txt")" > "$out/meta.json"
}

report() {
  # The report job activates no venv: the runner image's python3 runs this standard-library tool.
  local legs="$work/legs" dest="$work/report"
  mkdir -p "$dest"
  mapfile -t before < <(find "$legs" -name before.json | sort)
  mapfile -t after < <(find "$legs" -name after.json | sort)
  [ "${#before[@]}" -gt 0 ] || die "no leg wrote a before report"
  python3 -I -B "$tools/prune_evidence.py" merge "${before[@]}" --out "$dest/before.json"
  cp "$(find "$legs" -name redundancy.json | head -n 1)" "$dest/redundancy.json"
  cp "$(find "$legs" -name deleted.txt | head -n 1)" "$dest/deleted.txt"
  cp "$(find "$legs" -name added.txt | head -n 1)" "$dest/added.txt"
  cat "$(find "$legs" -name meta.json | sort | head -n 1)" > "$dest/meta.json"
  if [ "${#after[@]}" -gt 0 ]; then
    [ "${#after[@]}" = "${#before[@]}" ] || die "only ${#after[@]} of ${#before[@]} legs wrote an after report"
    python3 -I -B "$tools/prune_evidence.py" merge "${after[@]}" --out "$dest/after.json"
    python3 -I -B "$tools/prune_evidence.py" compare --before "$dest/before.json" --after "$dest/after.json" \
      --focus "$dest/deleted.txt" --out "$dest/compare.json"
  fi
  python3 -I -B "$tools/prune_evidence.py" summary --dir "$dest" --out "$dest/summary.md"
  cat "$dest/summary.md" >> "$GITHUB_STEP_SUMMARY"
}

case "${1:-}" in
  install) install_env ;;
  node-pins) node_pins ;;
  node-seal) node_seal ;;
  coverage) coverage_shard "$2" "$3" ;;
  mutate) mutate_leg "$2" "$3" ;;
  report) report ;;
  *) die "usage: ci_test_env.sh install | node-pins | node-seal | coverage SHARD SHARDS | mutate LEG LEGS | report" ;;
esac

"""The sast checker accepts a changed file's scan error only through the diff and the baseline.

A Semgrep scan error in a file the change touches passes only when each of its spans lies on
lines the PR diff leaves unchanged and the baseline records the same (path, error type, span
text), at most as many times as recorded. Everything else fails closed.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import importlib.util
import json
import os
import pty
import select
import shlex
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

_CHECKER = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "semgrep_baseline.py"
_SCAN = _CHECKER.with_name("semgrep-check.sh")
_META = ["--semgrep-version", "1.183.0", "--rules-commit", "0" * 40, "--configs", "bash/lang"]
_PATH = "lib/scope.sh"
_BASE_TEXT = "".join(
    [
        "#!/bin/bash\n",
        "set -euo pipefail\n",
        "check() {\n",
        "  (( 10#$A > 0 )) || return 1\n",
        "  echo ok\n",
        "  (( 10#$B > 0 )) || return 1\n",
        "}\n",
        "tail() {\n",
        "  echo done\n",
        "}\n",
    ]
)


def _load_checker():
    spec = importlib.util.spec_from_file_location("semgrep_baseline", _CHECKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(repo: Path, *args: str) -> str:
    command = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    return subprocess.run([*command, *args], check=True, capture_output=True, text=True, timeout=15).stdout.strip()


def _commit(repo: Path, text: str) -> str:
    target = repo / _PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "change")
    return _git(repo, "rev-parse", "HEAD")


def _results(tmp: Path, name: str, spans: list[tuple[int, int, int]], kind: str = "PartialParsing") -> Path:
    """A Semgrep JSON result with one error in _PATH whose spans are (line, column, length) on one line each."""
    rows = [
        {
            "file": _PATH,
            "start": {"line": line, "col": col, "offset": 0},
            "end": {"line": line, "col": col + n, "offset": n},
        }
        for line, col, n in spans
    ]
    error = {"code": 3, "level": "warn", "type": [kind, rows], "message": "x", "path": _PATH, "spans": rows}
    path = tmp / name
    path.write_text(json.dumps({"results": [], "errors": [error], "paths": {"scanned": ["a.py"]}}), encoding="utf-8")
    return path


def _run(argv: list[str]) -> int:
    try:
        return _load_checker().main(argv)
    except SystemExit as exc:
        return int(exc.code)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    return root


def _write_baseline(tmp: Path, repo: Path, spans: list[tuple[int, int, int]]) -> Path:
    rules = tmp / "rules"
    rules.mkdir(exist_ok=True)
    out = tmp / "baseline.json"
    argv = ["write", "--results", str(_results(tmp, "base.json", spans)), "--root", str(repo)]
    assert _run([*argv, "--rules-dir", str(rules), "--out", str(out), *_META]) == 0
    return out


def _check(tmp: Path, repo: Path, base: str, baseline: Path, results: Path) -> int:
    changed = tmp / "changed"
    changed.write_bytes(subprocess.run(
        ["git", "-C", str(repo), "diff", "-z", "--no-renames", "--name-only", base, "HEAD"],
        check=True, capture_output=True, timeout=15,
    ).stdout)  # fmt: skip
    argv = ["check", "--results", str(results), "--root", str(repo), "--rules-dir", str(tmp / "rules")]
    return _run([*argv, "--baseline", str(baseline), "--changed", str(changed), "--base", base, *_META])


def test_pr_selection_keeps_changed_and_renamed_python_and_excludes_deletions(tmp_path: Path, repo: Path) -> None:
    """Defect class: the PR target list drops a changed Python file or sends a deletion to Semgrep."""
    config = repo / ".github/workflows/pins.txt"
    config.parent.mkdir(parents=True)
    config.write_text("SEMGREP_VERSION=1.183.0\n", encoding="utf-8")
    for path in ("changed [x]*?.py", "deleted.py", "old.py", "untouched.py"):
        (repo / path).write_text("value = 1\n", encoding="utf-8")
    base = _commit(repo, _BASE_TEXT)
    changed = tmp_path / "changed.z"

    def scan_args(mode: str = "--pull-request") -> list[bytes]:
        command = [
            "bash", "-euo", "pipefail", "-c", 'source "$1"; scan_args_for_diff "$2" "$3" "$4"',
            "bash", str(_SCAN), base, str(changed), mode,
        ]  # fmt: skip
        return subprocess.check_output(command, cwd=repo, timeout=15).split(b"\0")[:-1]

    (repo / "deleted.py").unlink()
    _commit(repo, _BASE_TEXT)
    assert scan_args() == [b"changed-files", b"--exclude=*", b"."]

    (repo / "old.py").rename(repo / "renamed.py")
    _commit(repo, _BASE_TEXT)
    assert scan_args() == [b"changed-files", b"--include=/renamed.py", b"."]

    (repo / "changed [x]*?.py").write_text("value = 2\n", encoding="utf-8")
    _commit(repo, _BASE_TEXT)
    assert scan_args() == [b"changed-files", rb"--include=/changed \[x]\*\?.py", b"--include=/renamed.py", b"."]
    assert set(changed.read_bytes().split(b"\0")[:-1]) == {
        b"changed [x]*?.py",
        b"deleted.py",
        b"old.py",
        b"renamed.py",
    }
    assert scan_args("") == [b"full", b"."]

    config.unlink()
    _commit(repo, _BASE_TEXT)
    assert scan_args() == [b"full", b"."]
    assert scan_args("--changed-only") == [
        b"changed-files",
        rb"--include=/changed \[x]\*\?.py",
        b"--include=/renamed.py",
        b".",
    ]


def test_recorded_error_in_untouched_lines_of_a_changed_file_passes(tmp_path: Path, repo: Path) -> None:
    """Defect class: a recorded parse error in unchanged code blocks every edit to its file."""
    base = _commit(repo, _BASE_TEXT)
    baseline = _write_baseline(tmp_path, repo, [(4, 6, 3), (6, 6, 3)])
    head_text = "# header\n# more\n" + _BASE_TEXT.replace("echo done", "echo finished")
    _commit(repo, head_text)
    assert _check(tmp_path, repo, base, baseline, _results(tmp_path, "head.json", [(6, 6, 3), (8, 6, 3)])) == 0


def test_recorded_error_text_on_an_added_line_fails(tmp_path: Path, repo: Path, capsys) -> None:
    """Defect class: a content-hash match accepts a new error that reuses recorded span text.

    The change removes one recorded occurrence and adds the same text on a new line, so the
    counts still match the baseline; only the diff mapping catches it.
    """
    base = _commit(repo, _BASE_TEXT)
    baseline = _write_baseline(tmp_path, repo, [(4, 6, 3), (6, 6, 3)])
    head_text = _BASE_TEXT.replace("  (( 10#$B > 0 )) || return 1\n", "").replace(
        "  echo done\n", "  echo done\n  (( 10#$C > 0 )) || return 1\n"
    )
    _commit(repo, head_text)
    assert _check(tmp_path, repo, base, baseline, _results(tmp_path, "head.json", [(4, 6, 3), (9, 6, 3)])) == 1
    assert "lib/scope.sh:9: a span touches an added or modified line" in capsys.readouterr().out


def test_one_occurrence_more_than_recorded_fails(tmp_path: Path, repo: Path, capsys) -> None:
    """Defect class: multiplicity is ignored, so n recorded occurrences excuse n + 1 reported ones."""
    base = _commit(repo, _BASE_TEXT)
    baseline = _write_baseline(tmp_path, repo, [(4, 6, 3)])
    _commit(repo, _BASE_TEXT.replace("echo done", "echo finished"))
    assert _check(tmp_path, repo, base, baseline, _results(tmp_path, "head.json", [(4, 6, 3), (6, 6, 3)])) == 1
    assert "lib/scope.sh:6: a span is not recorded in the baseline, or occurs more often" in capsys.readouterr().out


@pytest.mark.parametrize("broken", ["missing-baseline", "crashed-scan"])
def test_missing_baseline_or_crashed_scan_output_fails(tmp_path: Path, repo: Path, broken: str) -> None:
    """Defect class: a missing baseline or truncated scanner output is read as a clean scan."""
    base = _commit(repo, _BASE_TEXT)
    baseline = _write_baseline(tmp_path, repo, [(4, 6, 3), (6, 6, 3)])
    _commit(repo, _BASE_TEXT.replace("echo done", "echo finished"))
    results = _results(tmp_path, "head.json", [(4, 6, 3), (6, 6, 3)])
    if broken == "missing-baseline":
        baseline.unlink()
    else:
        results.write_text(results.read_text(encoding="utf-8")[:40], encoding="utf-8")
    assert _check(tmp_path, repo, base, baseline, results) == 1


def _kill_process_group(proc: subprocess.Popen[bytes]) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=5)


def _run_under_pty(command: list[str], *, cwd: Path, env: dict[str, str], timeout: float = 10.0) -> tuple[int, str]:
    master_fd, slave_fd = pty.openpty()
    proc: subprocess.Popen[bytes] | None = None
    chunks: list[bytes] = []
    try:
        proc = subprocess.Popen(
            command,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            cwd=cwd,
            env=env,
            start_new_session=True,
            close_fds=True,
        )
        os.close(slave_fd)
        slave_fd = -1
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _kill_process_group(proc)
                output = b"".join(chunks).decode("utf-8", "replace")
                pytest.fail(f"semgrep-check.sh did not exit within {timeout:.1f}s under a PTY:\n{output}")
            ready, _, _ = select.select([master_fd], [], [], remaining)
            if not ready:
                continue
            try:
                data = os.read(master_fd, 4096)
            except OSError as exc:
                if exc.errno == errno.EIO:
                    break
                raise
            if not data:
                break
            chunks.append(data)
        remaining = max(0.1, deadline - time.monotonic())
        try:
            returncode = proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            _kill_process_group(proc)
            output = b"".join(chunks).decode("utf-8", "replace")
            pytest.fail(f"semgrep-check.sh did not exit within {timeout:.1f}s under a PTY:\n{output}")
        return returncode, b"".join(chunks).decode("utf-8", "replace")
    finally:
        if slave_fd >= 0:
            os.close(slave_fd)
        os.close(master_fd)
        if proc is not None and proc.poll() is None:
            _kill_process_group(proc)


def test_cleanup_removes_write_protected_work_dir_under_pty_without_prompting(tmp_path: Path, repo: Path) -> None:
    """Defect class: EXIT cleanup prompts on write-protected files under a PTY or alters exit status."""
    rules_origin = tmp_path / "rules-origin"
    rules_origin.mkdir()
    _git(rules_origin, "init", "-q")
    rule_file = rules_origin / "bash" / "lang" / "rule.yaml"
    rule_file.parent.mkdir(parents=True)
    rule_file.write_text("rules: []\n", encoding="utf-8")
    _git(rules_origin, "add", "-A")
    _git(rules_origin, "commit", "-q", "-m", "rules")
    rules_commit = _git(rules_origin, "rev-parse", "HEAD")
    _git(rules_origin, "config", "uploadpack.allowReachableSHA1InWant", "true")

    workflows = repo / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "semgrep-check.sh").symlink_to(_SCAN)
    (workflows / "semgrep_baseline.py").symlink_to(_CHECKER)
    (workflows / "pins.txt").write_text(
        f"SEMGREP_VERSION=1.183.0\nSEMGREP_RULES_COMMIT={rules_commit}\nSEMGREP_CONFIGS=bash/lang\n",
        encoding="utf-8",
    )
    empty_results = tmp_path / "empty-results.json"
    empty_results.write_text(
        json.dumps({"results": [], "errors": [], "paths": {"scanned": ["a.py"]}}),
        encoding="utf-8",
    )
    assert (
        _run(
            [
                "write",
                "--results",
                str(empty_results),
                "--root",
                str(repo),
                "--rules-dir",
                str(rules_origin),
                "--out",
                str(workflows / "semgrep-baseline.json"),
                "--semgrep-version",
                "1.183.0",
                "--rules-commit",
                rules_commit,
                "--configs",
                "bash/lang",
            ]
        )
        == 0
    )
    (repo / "a.py").write_text("value = 1\n", encoding="utf-8")
    _commit(repo, _BASE_TEXT)

    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text(
        f'[url "{rules_origin.as_uri()}"]\n\tinsteadOf = https://github.com/semgrep/semgrep-rules.git\n',
        encoding="utf-8",
    )
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    sentinel = runner_temp / "keep.txt"
    sentinel.write_text("keep\n", encoding="utf-8")
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    uv_stub = bin_dir / "uv"
    uv_stub.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"\n'
        "printf 'ro\\n' > \"$UV_PROJECT_ENVIRONMENT/readonly.txt\"\n"
        'chmod 0444 "$UV_PROJECT_ENVIRONMENT/readonly.txt"\n'
        "cat > \"$UV_PROJECT_ENVIRONMENT/bin/python\" <<'EOF'\n"
        "#!/usr/bin/env bash\n"
        f'exec {shlex.quote(sys.executable)} "$@"\n'
        "EOF\n"
        'chmod 0755 "$UV_PROJECT_ENVIRONMENT/bin/python"\n'
        "results_q=$(printf '%q' \"$TEST_SEMGREP_RESULTS\")\n"
        "marker_q=$(printf '%q' \"$TEST_SEMGREP_MARKER\")\n"
        "rc_q=$(printf '%q' \"$TEST_SEMGREP_RC\")\n"
        'cat > "$UV_PROJECT_ENVIRONMENT/bin/semgrep" <<EOF\n'
        "#!/usr/bin/env bash\n"
        'if [[ "\\${1:-}" == --version ]]; then\n'
        "  printf '%s\\n' '1.183.0'\n"
        "  exit 0\n"
        "fi\n"
        'out=""\n'
        "while [[ \\$# -gt 0 ]]; do\n"
        '  if [[ "\\$1" == --output ]]; then\n'
        '    out="\\$2"\n'
        "    shift 2\n"
        "  else\n"
        "    shift\n"
        "  fi\n"
        "done\n"
        "printf 'ran\\n' > ${marker_q}\n"
        'cp -- ${results_q} "\\$out"\n'
        "exit ${rc_q}\n"
        "EOF\n"
        'chmod 0755 "$UV_PROJECT_ENVIRONMENT/bin/semgrep"\n',
        encoding="utf-8",
    )
    uv_stub.chmod(0o755)

    ran_marker = tmp_path / "semgrep-ran"
    base_env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(home_dir),
        "RUNNER_TEMP": str(runner_temp),
        "TMPDIR": str(runner_temp),
        "GITHUB_ACTIONS": "true",
        "GITHUB_RUN_ID": "12345",
        "GITHUB_REPOSITORY": "agentic-machinery/machinery",
        "GITHUB_WORKFLOW": "CI Gate",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": str(gitconfig),
        "TEST_SEMGREP_RESULTS": str(empty_results),
        "TEST_SEMGREP_MARKER": str(ran_marker),
    }

    for semgrep_rc, expected_rc in (("0", 0), ("2", 1)):
        ran_marker.unlink(missing_ok=True)
        rc, output = _run_under_pty(
            ["bash", str(workflows / "semgrep-check.sh"), ""],
            cwd=repo,
            env={**base_env, "TEST_SEMGREP_RC": semgrep_rc},
            timeout=10.0,
        )
        assert ran_marker.exists(), output
        assert rc == expected_rc, output
        assert list(runner_temp.iterdir()) == [sentinel], output
        assert sentinel.read_text(encoding="utf-8") == "keep\n"


@pytest.fixture
def local_scan_lock_slot(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Serialize tests that acquire the per-server semgrep-check lock across xdist workers."""
    serial_lock = tmp_path_factory.getbasetemp().parent / "semgrep-check-lock-test.serial"
    serial_lock.parent.mkdir(parents=True, exist_ok=True)
    with serial_lock.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _setup_scan_harness(tmp_path: Path, repo: Path) -> dict[str, Path | str]:
    rules_origin = tmp_path / "rules-origin"
    rules_origin.mkdir()
    _git(rules_origin, "init", "-q")
    rule_file = rules_origin / "bash" / "lang" / "rule.yaml"
    rule_file.parent.mkdir(parents=True)
    rule_file.write_text("rules: []\n", encoding="utf-8")
    _git(rules_origin, "add", "-A")
    _git(rules_origin, "commit", "-q", "-m", "rules")
    rules_commit = _git(rules_origin, "rev-parse", "HEAD")
    _git(rules_origin, "config", "uploadpack.allowReachableSHA1InWant", "true")

    _git(repo, "remote", "add", "origin", "https://github.com/agentic-machinery/machinery.git")
    workflows = repo / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "semgrep-check.sh").symlink_to(_SCAN)
    (workflows / "semgrep_baseline.py").symlink_to(_CHECKER)
    (workflows / "pins.txt").write_text(
        f"SEMGREP_VERSION=1.183.0\nSEMGREP_RULES_COMMIT={rules_commit}\nSEMGREP_CONFIGS=bash/lang\n",
        encoding="utf-8",
    )
    empty_results = tmp_path / "empty-results.json"
    empty_results.write_text(
        json.dumps({"results": [], "errors": [], "paths": {"scanned": ["a.py"]}}),
        encoding="utf-8",
    )
    assert (
        _run(
            [
                "write",
                "--results",
                str(empty_results),
                "--root",
                str(repo),
                "--rules-dir",
                str(rules_origin),
                "--out",
                str(workflows / "semgrep-baseline.json"),
                "--semgrep-version",
                "1.183.0",
                "--rules-commit",
                rules_commit,
                "--configs",
                "bash/lang",
            ]
        )
        == 0
    )
    (repo / "a.py").write_text("value = 1\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text("[project]\nname = 'test'\n", encoding="utf-8")
    base = _commit(repo, _BASE_TEXT)

    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text(
        f'[url "{rules_origin.as_uri()}"]\n\tinsteadOf = https://github.com/semgrep/semgrep-rules.git\n',
        encoding="utf-8",
    )
    scratch_tmp = tmp_path / "scratch-tmp"
    scratch_tmp.mkdir()
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uv_log = tmp_path / "uv.log"
    gh_log = tmp_path / "gh.log"
    semgrep_args_file = tmp_path / "semgrep-args.z"

    uv_stub = bin_dir / "uv"
    uv_stub.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'printf "%s\\n" "$*" >> "$TEST_UV_LOG"\n'
        'if [[ "${TEST_UV_HOLD:-0}" == 1 ]]; then\n'
        "  printf 'UV_LOCK_HELD\\n'\n"
        "  read -r _ || true\n"
        "fi\n"
        'mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"\n'
        "cat > \"$UV_PROJECT_ENVIRONMENT/bin/python\" <<'EOF'\n"
        "#!/usr/bin/env bash\n"
        f'exec {shlex.quote(sys.executable)} "$@"\n'
        "EOF\n"
        'chmod 0755 "$UV_PROJECT_ENVIRONMENT/bin/python"\n'
        "results_q=$(printf '%q' \"$TEST_SEMGREP_RESULTS\")\n"
        "args_q=$(printf '%q' \"$TEST_SEMGREP_ARGS\")\n"
        'cat > "$UV_PROJECT_ENVIRONMENT/bin/semgrep" <<EOF\n'
        "#!/usr/bin/env bash\n"
        'if [[ "\\${1:-}" == --version ]]; then\n'
        "  printf '%s\\n' '1.183.0'\n"
        "  exit 0\n"
        "fi\n"
        "printf '%s\\0' \"\\$@\" > ${args_q}\n"
        'out=""\n'
        "while [[ \\$# -gt 0 ]]; do\n"
        '  if [[ "\\$1" == --output ]]; then\n'
        '    out="\\$2"\n'
        "    shift 2\n"
        "  else\n"
        "    shift\n"
        "  fi\n"
        "done\n"
        'cp -- ${results_q} "\\$out"\n'
        "exit 0\n"
        "EOF\n"
        'chmod 0755 "$UV_PROJECT_ENVIRONMENT/bin/semgrep"\n',
        encoding="utf-8",
    )
    uv_stub.chmod(0o755)

    gh_stub = bin_dir / "gh"
    gh_stub.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'printf "%s\\n" "$*" >> "$TEST_GH_LOG"\n'
        'if [[ "${TEST_GH_RC:-0}" != 0 ]]; then\n'
        '  printf "%s\\n" "${TEST_GH_STDERR:-gh error}" >&2\n'
        '  exit "${TEST_GH_RC}"\n'
        "fi\n"
        'printf "%s\\n" "${TEST_GH_STDOUT:-}"\n',
        encoding="utf-8",
    )
    gh_stub.chmod(0o755)

    return {
        "script": workflows / "semgrep-check.sh",
        "base": base,
        "scratch_tmp": scratch_tmp,
        "home_dir": home_dir,
        "bin_dir": bin_dir,
        "gitconfig": gitconfig,
        "empty_results": empty_results,
        "uv_log": uv_log,
        "gh_log": gh_log,
        "semgrep_args": semgrep_args_file,
    }


def _local_env(harness: dict[str, Path | str], **extra: str) -> dict[str, str]:
    env = {
        "PATH": f"{harness['bin_dir']}:{os.environ['PATH']}",
        "HOME": str(harness["home_dir"]),
        "TMPDIR": str(harness["scratch_tmp"]),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": str(harness["gitconfig"]),
        "TEST_SEMGREP_RESULTS": str(harness["empty_results"]),
        "TEST_UV_LOG": str(harness["uv_log"]),
        "TEST_GH_LOG": str(harness["gh_log"]),
        "TEST_SEMGREP_ARGS": str(harness["semgrep_args"]),
    }
    env.update(extra)
    return env


def _ci_env(harness: dict[str, Path | str], **extra: str) -> dict[str, str]:
    env = _local_env(
        harness,
        GITHUB_ACTIONS="true",
        GITHUB_RUN_ID="12345",
        GITHUB_REPOSITORY="agentic-machinery/machinery",
        GITHUB_WORKFLOW="CI Gate",
        RUNNER_TEMP=str(harness["scratch_tmp"]),
        TEST_GH_RC="99",
    )
    env.update(extra)
    return env


def _read_recorded_semgrep_args(path: Path) -> list[str]:
    raw = path.read_bytes()
    assert raw.endswith(b"\0")
    return [item.decode("utf-8") for item in raw.split(b"\0")[:-1]]


def _failed_sast_payload(run_id: int, *, status: str = "completed", conclusion: str | None = "failure") -> str:
    return json.dumps(
        {
            "total_count": 2,
            "jobs": [
                {"id": 1, "run_id": run_id, "name": "Ruff", "status": "completed", "conclusion": "success"},
                {
                    "id": 2,
                    "run_id": run_id,
                    "name": "SAST (Semgrep CE)",
                    "status": status,
                    "conclusion": conclusion,
                },
            ],
        }
    )


def test_plain_call_outside_ci_refuses_immediately_without_downloads(tmp_path: Path, repo: Path) -> None:
    """Defect class: a plain call outside CI downloads Semgrep/rules instead of refusing at once."""
    harness = _setup_scan_harness(tmp_path, repo)
    script = str(harness["script"])
    base = str(harness["base"])
    scratch_tmp = Path(harness["scratch_tmp"])
    uv_log = Path(harness["uv_log"])
    gh_log = Path(harness["gh_log"])

    cases: list[tuple[list[str], dict[str, str]]] = [
        ([base, "--pull-request"], {}),
        ([base], {}),
        ([""], {}),
        ([], {}),
        ([base, "--pull-request"], {"CI": "true"}),
        ([base, "--pull-request"], {"GITHUB_ACTIONS": "true"}),
        ([base, "--pull-request"], {"RUNNER_TEMP": str(scratch_tmp)}),
    ]
    for argv, extra_env in cases:
        start = time.monotonic()
        proc = subprocess.run(
            ["bash", script, *argv],
            cwd=repo,
            env=_local_env(harness, **extra_env),
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        elapsed = time.monotonic() - start
        assert proc.returncode != 0, f"expected refusal for {argv} {extra_env}: {proc.stdout} {proc.stderr}"
        assert elapsed < 1.0, f"refusal took {elapsed:.2f}s for {argv}"
        lines = [line for line in proc.stderr.splitlines() if line.strip()]
        assert len(lines) == 1, f"expected one sentence on stderr, got: {proc.stderr!r}"
        assert "--failed-run" in lines[0], lines[0]
        assert not uv_log.exists(), f"uv was called before refusal for {argv}"
        assert not gh_log.exists(), f"gh was called before refusal for {argv}"
        assert list(scratch_tmp.iterdir()) == [], f"scratch workdir created before refusal for {argv}"


def test_failed_run_scans_only_changed_files_even_when_full_scan_input_changes(
    tmp_path: Path, repo: Path, local_scan_lock_slot: None
) -> None:
    """Defect class: --failed-run escalates to a full-tree scan or reads GitHub more than once."""
    harness = _setup_scan_harness(tmp_path, repo)
    base = str(harness["base"])
    (repo / "changed.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text("[project]\nname = 'changed'\n", encoding="utf-8")
    _commit(repo, _BASE_TEXT)

    env = _local_env(harness, TEST_GH_STDOUT=_failed_sast_payload(98765))
    proc = subprocess.run(
        ["bash", str(harness["script"]), base, "--failed-run", "98765"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert "Semgrep scan mode: changed-files." in proc.stdout

    gh_calls = Path(harness["gh_log"]).read_text(encoding="utf-8").splitlines()
    assert gh_calls == ["api repos/agentic-machinery/machinery/actions/runs/98765/jobs?per_page=100"]

    args = _read_recorded_semgrep_args(Path(harness["semgrep_args"]))
    quiet_idx = args.index("--quiet")
    assert args[quiet_idx + 1 :] == ["--include=/changed.py", "--include=/pyproject.toml", "."]

    # An empty base with --failed-run must also refuse without reading GitHub or downloading.
    Path(harness["gh_log"]).unlink()
    Path(harness["uv_log"]).unlink()
    empty_base = subprocess.run(
        ["bash", str(harness["script"]), "", "--failed-run", "98765"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    assert empty_base.returncode != 0
    assert not Path(harness["gh_log"]).exists()
    assert not Path(harness["uv_log"]).exists()


@pytest.mark.parametrize(
    ("case", "gh_rc", "gh_stdout", "gh_stderr"),
    [
        ("passed", "0", _failed_sast_payload(98765, status="completed", conclusion="success"), ""),
        ("in-progress", "0", _failed_sast_payload(98765, status="in_progress", conclusion=None), ""),
        (
            "no-sast-job",
            "0",
            json.dumps(
                {
                    "total_count": 1,
                    "jobs": [
                        {"id": 1, "run_id": 98765, "name": "Ruff", "status": "completed", "conclusion": "failure"}
                    ],
                }
            ),
            "",
        ),
        ("not-found", "1", "", "gh: Not Found (HTTP 404)"),
        ("unreadable", "1", "", "gh: network error"),
        ("malformed-json", "0", "not-json", ""),
    ],
)
def test_failed_run_refuses_when_run_passed_missing_or_unreadable(
    tmp_path: Path,
    repo: Path,
    case: str,
    gh_rc: str,
    gh_stdout: str,
    gh_stderr: str,
) -> None:
    """Defect class: --failed-run accepts a non-failing, missing, or unreadable run, or downloads first."""
    harness = _setup_scan_harness(tmp_path, repo)
    env = _local_env(harness, TEST_GH_RC=gh_rc, TEST_GH_STDOUT=gh_stdout, TEST_GH_STDERR=gh_stderr)
    proc = subprocess.run(
        ["bash", str(harness["script"]), str(harness["base"]), "--failed-run", "98765"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    assert proc.returncode != 0, f"{case}: expected refusal, got stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert Path(harness["gh_log"]).exists(), f"{case}: expected one gh api read before refusal"
    assert len(Path(harness["gh_log"]).read_text(encoding="utf-8").splitlines()) == 1
    assert not Path(harness["uv_log"]).exists(), f"{case}: uv ran before refusal"
    assert list(Path(harness["scratch_tmp"]).iterdir()) == [], f"{case}: workdir created before refusal"


def test_second_local_scan_refuses_naming_holder_and_lock_frees_on_sigkill(
    tmp_path: Path, repo: Path, local_scan_lock_slot: None
) -> None:
    """Defect class: a concurrent local scan is not refused naming the holder, or SIGKILL leaves a stale lock."""
    harness = _setup_scan_harness(tmp_path, repo)
    base = str(harness["base"])
    (repo / "changed.py").write_text("x = 1\n", encoding="utf-8")
    _commit(repo, _BASE_TEXT)

    env1 = _local_env(
        harness,
        TEST_GH_STDOUT=_failed_sast_payload(98765),
        TEST_UV_HOLD="1",
        LEARN_UKRAINIAN_DISPATCH_TASK_ID="task-first-holder",
    )
    proc1 = subprocess.Popen(
        ["bash", str(harness["script"]), base, "--failed-run", "98765"],
        cwd=repo,
        env=env1,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        assert proc1.stdout is not None
        deadline = time.monotonic() + 10.0
        buf = b""
        while b"UV_LOCK_HELD\n" not in buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                pytest.fail(f"first scan did not reach lock-held point; stdout={buf!r}")
            ready, _, _ = select.select([proc1.stdout], [], [], remaining)
            if not ready:
                continue
            chunk = os.read(proc1.stdout.fileno(), 4096)
            if not chunk:
                stderr1 = proc1.stderr.read().decode("utf-8", "replace") if proc1.stderr else ""
                pytest.fail(f"first scan exited early (rc={proc1.poll()}): stdout={buf!r} stderr={stderr1!r}")
            buf += chunk

        uv_log2 = tmp_path / "uv2.log"
        scratch_tmp2 = tmp_path / "scratch-tmp-2"
        scratch_tmp2.mkdir()
        env2 = _local_env(
            harness,
            TEST_GH_STDOUT=_failed_sast_payload(98765),
            TEST_UV_LOG=str(uv_log2),
            TMPDIR=str(scratch_tmp2),
        )
        proc2 = subprocess.run(
            ["bash", str(harness["script"]), base, "--failed-run", "98765"],
            cwd=repo,
            env=env2,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        assert proc2.returncode != 0, f"second scan should refuse: stdout={proc2.stdout!r} stderr={proc2.stderr!r}"
        assert f"pid={proc1.pid}" in proc2.stderr, proc2.stderr
        assert "task=task-first-holder" in proc2.stderr, proc2.stderr
        assert not uv_log2.exists(), "second scan ran uv before refusing on lock"
        assert list(scratch_tmp2.iterdir()) == [], "second scan created workdir before refusing on lock"

        # Kill the holder abruptly with SIGKILL; the kernel must release the lock without traps running.
        os.killpg(proc1.pid, signal.SIGKILL)
        proc1.wait(timeout=5)
    finally:
        if proc1.poll() is None:
            _kill_process_group(proc1)
        for stream in (proc1.stdin, proc1.stdout, proc1.stderr):
            if stream is not None:
                stream.close()

    uv_log3 = tmp_path / "uv3.log"
    env3 = _local_env(harness, TEST_GH_STDOUT=_failed_sast_payload(98765), TEST_UV_LOG=str(uv_log3))
    proc3 = subprocess.run(
        ["bash", str(harness["script"]), base, "--failed-run", "98765"],
        cwd=repo,
        env=env3,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc3.returncode == 0, f"third scan failed after SIGKILL: stdout={proc3.stdout!r} stderr={proc3.stderr!r}"
    assert uv_log3.exists()


def test_ci_call_passes_same_scanner_arguments_as_before(tmp_path: Path, repo: Path) -> None:
    """Defect class: local refusal logic alters the arguments passed to Semgrep in CI."""
    harness = _setup_scan_harness(tmp_path, repo)
    base = str(harness["base"])
    (repo / "changed.py").write_text("x = 1\n", encoding="utf-8")
    _commit(repo, _BASE_TEXT)

    # 1. PR narrowed scan in CI
    proc_pr = subprocess.run(
        ["bash", str(harness["script"]), base, "--pull-request"],
        cwd=repo,
        env=_ci_env(harness),
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc_pr.returncode == 0, f"stdout:\n{proc_pr.stdout}\nstderr:\n{proc_pr.stderr}"
    args_pr = _read_recorded_semgrep_args(Path(harness["semgrep_args"]))
    assert args_pr[0] == "scan"
    assert args_pr[1] == "--config"
    assert args_pr[2].endswith("/rules/bash/lang")
    assert args_pr[3:10] == [
        "--metrics=off",
        "--disable-version-check",
        "--error",
        "--timeout",
        "30",
        "--jobs",
        "2",
    ]
    assert args_pr[10:12] == ["--json", "--output"]
    assert args_pr[12].endswith("/results.json")
    assert args_pr[13:] == ["--quiet", "--include=/changed.py", "."]
    assert not Path(harness["gh_log"]).exists()

    # 2. PR scan when a full-scan input changes in CI still scans the full tree
    (repo / "pyproject.toml").write_text("[project]\nname = 'full-trigger'\n", encoding="utf-8")
    _commit(repo, _BASE_TEXT)
    proc_pr_full = subprocess.run(
        ["bash", str(harness["script"]), base, "--pull-request"],
        cwd=repo,
        env=_ci_env(harness),
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc_pr_full.returncode == 0, f"stdout:\n{proc_pr_full.stdout}\nstderr:\n{proc_pr_full.stderr}"
    args_pr_full = _read_recorded_semgrep_args(Path(harness["semgrep_args"]))
    assert args_pr_full[13:] == ["--quiet", "."]

    # 3. Non-PR full scan in CI (workflow_dispatch empty base)
    proc_full = subprocess.run(
        ["bash", str(harness["script"]), ""],
        cwd=repo,
        env=_ci_env(harness),
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc_full.returncode == 0, f"stdout:\n{proc_full.stdout}\nstderr:\n{proc_full.stderr}"
    args_full = _read_recorded_semgrep_args(Path(harness["semgrep_args"]))
    assert args_full[13:] == ["--quiet", "."]
    assert not Path(harness["gh_log"]).exists()

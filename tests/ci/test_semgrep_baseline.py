"""The sast checker accepts a changed file's scan error only through the diff and the baseline.

A Semgrep scan error in a file the change touches passes only when each of its spans lies on
lines the PR diff leaves unchanged and the baseline records the same (path, error type, span
text), at most as many times as recorded. Everything else fails closed.
"""

from __future__ import annotations

import contextlib
import errno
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

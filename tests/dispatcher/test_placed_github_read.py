"""Placed PR reviews need CI evidence inside the read-only boundary (#3044)."""

import json
import os
from pathlib import Path

import pytest

from lu_machinery.dispatcher import agy_sandbox, write_boundary
from lu_machinery.dispatcher.types import Invocation, TaskSpec
from tests.dispatcher.test_write_boundary import _GITHUB_RANGE, _git
from tests.dispatcher.test_write_boundary import primary as primary


def test_placed_reviewer_reads_failed_checks_and_job_log_without_github_credentials(primary, tmp_path, monkeypatch):
    """A missing gh shim strands the reviewer behind the direct GitHub egress block."""
    repo, _, _ = primary
    _git(repo, "remote", "add", "origin", "https://github.com/owner/public.git")
    monkeypatch.setattr(agy_sandbox, "public_repository", lambda slug: slug == "owner/public")
    peer = tmp_path / "hands"
    run = peer / "runs" / ("a" * 24)
    view = run / "launches/1/out/.task"
    view.mkdir(parents=True)
    checkout = run / "checkout"
    _git(repo, "worktree", "add", "-q", "-b", "peer", str(checkout), "HEAD")
    options = {"pr": "42", "require_review_verdict": "True"}
    record = view / "task.json"
    record.write_text(json.dumps({
        "task_id": "wb-test", "agent": "claude", "mode": "read-only", "run_nonce": "a" * 32,
        "status": "running", "options": options,
    }))
    (Path.home() / ".claude").mkdir()
    # Only the host sees this executable and its login. The sandbox must use the socket.
    login = Path.home() / ".config/gh/hosts.yml"
    login.parent.mkdir(parents=True)
    login.write_text("fixture")
    monkeypatch.setenv("GH_CONFIG_DIR", str(login.parent))
    monkeypatch.setenv("GH_TOKEN", "fixture")
    gh = peer / "gh"
    gh.write_text("""#!/bin/sh
test -r "$GH_CONFIG_DIR/hosts.yml" || exit 2
case "$*" in
    "pr view --repo owner/public 42 --json number") echo '{"number":42}' ;;
    "pr checks --repo owner/public 42") echo "CI Gate fail"; exit 1 ;;
    "run view --repo owner/public --job 19 --log-failed") echo "test failed" ;;
    *) exit 2 ;;
esac
""")
    gh.chmod(0o700)
    monkeypatch.setenv("PATH", f"{peer}{os.pathsep}{os.environ['PATH']}")
    script = """
set -eu
test -z "${GH_TOKEN+x}${GH_CONFIG_DIR+x}"
test ! -r "$HOME/.config/gh/hosts.yml"
checks=$(gh pr checks 42) && exit 2 || test "$?" = 1
test "$checks" = "CI Gate fail"
test "$(gh pr view 42 --json number)" = '{"number":42}'
test "$(gh run view --job 19 --log-failed)" = "test failed"
! gh pr merge 42
! gh pr view 42 --repo owner/private
"""
    spec = TaskSpec("wb-test", "claude", "probe-model", "high", "read-only", checkout, view / "prompt",
                    view / "final", options=options)
    env = {name: os.environ[name] for name in ("PATH", "HOME")}
    invocation = Invocation(["/bin/sh", "-c", script], None, env, None)
    argv = write_boundary.launcher(spec, invocation, record, placement_launch=1, placement_state=peer,
                                   placement_networks=(_GITHUB_RANGE,))
    monkeypatch.setenv("LU_TASKS_DIR", str(view))
    code = write_boundary.main(argv[5:])
    receipt = json.loads(write_boundary.receipt_file(record).read_text())
    assert code == 0 and receipt["status"] == "ran", receipt
    reads = receipt["github_reads"]
    assert [row["returncode"] for row in reads[:3]] == [1, 0, 0]
    assert len(reads) == 5 and all(row["refused"] for row in reads[3:])


def test_placed_pr_does_not_enable_monitor_reads(tmp_path, capsys):
    """Sharing the gh relay must not grant placed launches access to host Monitor routes."""
    with pytest.raises(SystemExit) as exc:
        write_boundary.main([
            "--task-id", "wb-test", "--worktree", "/checkout", "--scratch", "/scratch",
            "--receipt", str(tmp_path / "receipt"),
            "--placement-launch", "1", "--placement-state", "/peer", "--placement-github-network", _GITHUB_RANGE,
            "--pr", "42", "--monitor-reads", "--", "/bin/true",
        ])
    assert exc.value.code == 2
    assert "--monitor-reads requires a local read-only launch" in capsys.readouterr().err

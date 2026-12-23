"""PR ownership decided from inside the AGY account sandbox's private PID namespace (#2465)."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys

import pytest

from lu_machinery.dispatcher import agy_sandbox, ownership, store, worker, write_boundary
from lu_machinery.fleet import pr_identity
from lu_machinery.orchestration import dead_worker_state
from lu_machinery.telemetry import emit

TASK = "account-writer"
BWRAP = ["bwrap", "--dev-bind", "/", "/", "--unshare-pid", "--proc", "/proc", "--die-with-parent"]

# Runs as AGY would: below the launcher, with only the broker to tell it about host processes.
CALLER = """
import json, os, sys
from datetime import UTC, datetime
from pathlib import Path
from lu_machinery import host_context
from lu_machinery.dispatcher import store
from lu_machinery.fleet.pr_identity import supervisor_liveness
from lu_machinery.orchestration import dead_worker_state, pr_ownership
from lu_machinery.orchestration.fleet_repos import load_fleet_repos

os.environ.pop(host_context.CONTEXT_ENV, None)
host_context.DEFAULT_PATH = Path(os.environ["LU_TASKS_DIR"]) / "absent-host-binding"
if sys.argv[1] == "simulated":
    dead_worker_state._pid_namespace = lambda process="self": "pid:[12345]"
assert dead_worker_state._pid_namespace() != dead_worker_state.INITIAL_PID_NAMESPACE
records = {name: store.read(name) for name in ("account-writer", "gone", "reused", "rival")}
stale = {**records["rival"], "run_nonce": "f" * 32}
verdicts = {name: supervisor_liveness(record) for name, record in {**records, "stale": stale}.items()}

def accept(successor, *others):
    try:
        pr_ownership.accept(
            pr_ownership._empty(), repo="agentic-machinery/machinery", number=42, successor=successor,
            pr={"state": "OPEN", "headRefOid": "a" * 40, "headRefName": "codex/x", "isCrossRepository": False},
            records=[records["account-writer"], *(records[name] for name in others)], predecessor=None, custody=False,
            now=datetime.now(UTC), rerun="unspent", repos=load_fleet_repos(),
        )
    except pr_ownership.OwnershipError as exc:
        return str(exc)
    return "accepted"

print(json.dumps({
    "verdicts": verdicts,
    "after dead owners": accept("account-writer", "gone", "reused"),
    "beside a live owner": accept("account-writer", "rival"),
    "dead successor": accept("gone", "gone"),
}))
"""


@pytest.mark.parametrize("isolation", ["bwrap", "simulated"])
def test_sandboxed_caller_gets_the_host_verdict_for_every_owner(tmp_path, monkeypatch, capfd, isolation):
    """Defect class: a caller in a private PID namespace cannot tell a live supervisor from a dead or reused PID.

    It then refuses its own live task as a successor, or keeps a dead owner blocking the PR. A run whose nonce
    moved on stays unknown, so custody is kept.
    """
    if isolation == "bwrap" and (agy_sandbox.unavailable() or subprocess.run(
            [*BWRAP, "--", "/bin/true"], capture_output=True, check=False, timeout=30).returncode):
        pytest.skip("bubblewrap cannot create a PID namespace here")
    worktree, tasks, scratch = (tmp_path / name for name in ("worktree", "tasks", "scratch"))
    for path in (worktree, tasks, scratch):
        path.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setenv("LU_TASK_SCRATCH", str(scratch))
    monkeypatch.setenv(ownership.TASK_ID_ENV, TASK)
    monkeypatch.delenv(ownership.PLACED_WORKTREE_ENV, raising=False)
    # The launcher's side is the host, even when this test itself runs in a container or review sandbox.
    monkeypatch.setattr(dead_worker_state, "_pid_namespace", lambda process="self": dead_worker_state.INITIAL_PID_NAMESPACE)

    me = {"pid": os.getpid(), "process_start": worker._identity(os.getpid())}
    with subprocess.Popen(["/bin/cat"], stdin=subprocess.PIPE) as child:
        gone = {"pid": child.pid, "process_start": worker._identity(child.pid)}
    assert me["process_start"] and gone["process_start"]
    boot, ticks = me["process_start"].rsplit(":", 1)
    supervisors = {
        TASK: me, "gone": gone, "rival": me,
        "reused": {**me, "process_start": f"{boot}:{int(ticks) + 1}"},
    }
    for index, (name, supervisor) in enumerate(supervisors.items()):
        record = {"task_id": name, "run_nonce": f"{index:032x}", "agent": "agy", "mode": "workspace-write",
                  "status": "running", "agy_account": "b", "worktree_path": str(worktree), "publish_branch": "codex/x",
                  "worktree_branch": "codex/x", "repository": "agentic-machinery/machinery",
                  "trace_id": "b" * 32, "span_id": "c" * 16, **supervisor}
        store.record_path(name).write_text(json.dumps(record), encoding="utf-8")
        if name == TASK:
            monkeypatch.setenv(emit.TRACEPARENT_ENV, emit.traceparent(record))

    prefix = BWRAP if isolation == "bwrap" else ["/usr/bin/env"]
    monkeypatch.setattr(agy_sandbox, "_account_argv", lambda _label, command, _env, **_: ([*prefix, "--", *command], []))
    if isolation == "simulated":
        popen = subprocess.Popen
        monkeypatch.setattr(subprocess, "Popen", lambda argv, **kwargs: popen(argv[argv.index("--") + 1:], **kwargs))
    assert agy_sandbox.account_main([
        "--agy-account", "b", "--worktree", str(worktree), "--", sys.executable, "-c", CALLER, isolation,
    ]) == 0
    assert json.loads(capfd.readouterr().out) == {
        "verdicts": {TASK: True, "gone": False, "reused": False, "rival": True, "stale": None},
        "after dead owners": "accepted",
        "beside a live owner": "one owner at a time: rival may still own this PR",
        "dead successor": "successor gone is not live",
    }


@pytest.mark.parametrize("stdout", [None, "[" * 50, "[]", '{"alive": "yes"}'], ids=["stalled", "deep", "list", "text"])
def test_broker_without_a_clear_answer_is_unknown(tmp_path, monkeypatch, stdout):
    """Defect class: a stalled or malformed host reply blocks the PR ownership lock, raises, or reads as a verdict."""
    monkeypatch.setattr(dead_worker_state, "_pid_namespace", lambda: "pid:[12345]")
    path = tmp_path / "broker.sock"
    monkeypatch.setenv(write_boundary.AGY_REVIEW_BROKER_ENV, str(path))
    record = {"task_id": TASK, "run_nonce": "a" * 32, "status": "running", "pid": 7, "process_start": "boot:1"}
    if stdout is not None:
        monkeypatch.setattr(write_boundary, "broker_call", lambda *_a, **_k: {"returncode": 0, "stdout": stdout})
        assert pr_identity.supervisor_liveness(record) is None
        return
    monkeypatch.setattr(pr_identity, "_HOST_LIVENESS_TIMEOUT_SECONDS", 0.2)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        with monkeypatch.context() as context:
            context.chdir(tmp_path)  # sockaddr_un is short; pytest's directory may not be
            server.bind(path.name)
        server.listen(1)  # the kernel accepts the connection; nobody ever replies
        assert pr_identity.supervisor_liveness(record) is None

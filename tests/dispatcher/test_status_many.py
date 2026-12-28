"""Batch status must preserve the identity and authority of each individual lookup."""

import json
import os
import subprocess
import sys
import time

from lu_machinery.dispatcher import cli, store
from tests.dispatcher.test_placed_coordinator_relay import CHILD_NONCE, COORD_NONCE, COORD_TASK
from tests.dispatcher.test_placed_coordinator_relay import placed_coordinator_env as placed_coordinator_env
from tests.dispatcher.test_placed_relay import NONCE, TASK
from tests.dispatcher.test_placed_relay import placed as placed


def test_missing_damaged_and_stale_tasks_do_not_hide_later_answers(monkeypatch, capsys):
    monkeypatch.delenv("LU_PLACED_WORKTREE", raising=False)
    task = {"task_id": "again", "run_nonce": "live", "status": "failed", "error": "job failure"}
    store.record_path("again").write_text(json.dumps(task))
    store.record_path("broken").write_text("{")
    assert cli.main(["status", "again", "--run-nonce", "live"]) == 0
    expected = json.loads(capsys.readouterr().out)
    assert cli.main(["status", "again:old", "missing", "again", "broken", "again:live"]) == 2
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == [
        {"task_id": "again", "error": "run_nonce_mismatch"},
        {"task_id": "missing", "error": "task_not_found"},
        expected,
        {"task_id": "broken", "error": "status_unavailable"},
        expected,
    ]


def test_placed_status_cannot_read_other_tasks_or_stale_grants(placed, capsys):
    assert cli.main(["status", TASK, "--run-nonce", NONCE]) == 0
    expected = json.loads(capsys.readouterr().out)
    assert cli.main(["status", "other", f"{TASK}:{'d' * 32}", f"{TASK}:{NONCE}"]) == 2
    other, stale, live = map(json.loads, capsys.readouterr().out.splitlines())
    assert other["error"] and stale["error"]
    assert "owned_paths" not in other and "owned_paths" not in stale
    assert live == expected


def test_placed_lead_cannot_read_unowned_child_or_local_copy(placed_coordinator_env, capsys):
    child = dict(schema_version=2, task_id="child", run_nonce=CHILD_NONCE, status="done",
                 parent_task_id=COORD_TASK, parent_run_nonce=COORD_NONCE)
    (placed_coordinator_env.tasks / "child.json").write_text(json.dumps(child))
    (placed_coordinator_env.peer_tasks / "other.json").write_text(json.dumps(dict(child, task_id="other")))
    assert cli.main(["status", "other", f"child:{CHILD_NONCE}"]) == 2
    refused, answer = map(json.loads, capsys.readouterr().out.splitlines())
    assert refused == {"task_id": "other", "error": "status_unavailable"}
    assert answer["task_id"] == "child" and answer["status"] == "done"


def test_one_dispatch_returns_all_200_runs_in_order(tmp_path):
    """A dropped, reordered or misbound run must fail even if the process exits zero."""
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    tasks = state / "batch_state" / "tasks"
    tasks.mkdir(parents=True)
    binding = tmp_path / "context.json"
    binding.write_text(json.dumps({"schema": "machinery.sandbox-state.v1", "state_root": str(state)}))
    binding.chmod(0o600)
    runs = [(f"task-{i}", f"{i:032x}", "done" if i % 2 else "failed") for i in range(200)]
    for task, nonce, status in runs:
        (tasks / f"{task}.json").write_text(json.dumps(dict(schema_version=2, task_id=task, run_nonce=nonce, status=status)))
    args = [sys.executable, "-m", "lu_machinery.dispatch", "status", *(f"{t}:{n}" for t, n, _ in runs)]
    load = os.getloadavg()
    start = time.monotonic()
    result = subprocess.run(args, env={"LU_HOST_CONTEXT": str(binding), "HOME": str(tmp_path)},
                            capture_output=True, text=True, timeout=30, check=False)
    elapsed = time.monotonic() - start
    assert result.returncode == 0, result.stderr
    rows = map(json.loads, result.stdout.splitlines())
    assert [(row["task_id"], row["run_nonce"], row["status"]) for row in rows] == runs
    print(f"200 answers in {elapsed:.3f}s, load {load}")

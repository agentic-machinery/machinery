"""Verification tests for handing sealed task results between tasks by name (#2908)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from lu_machinery.common.repo_root import machinery_path
from lu_machinery.dispatcher import (
    agy_sandbox,
    checks,
    cli,
    git,
    host_admission,
    runtime_context,
    store,
    task_inputs,
    worker,
)
from lu_machinery.telemetry import emit
from tests.dispatcher.test_agy_readonly_inputs import _bwrap_usable, _launch, _linked_worktree
from tests.dispatcher.test_providers_b import _bind_agy_test_host
from tests.helpers import current_sol
from tests.helpers.product_tree import configured_roots  # noqa: F401
from tests.host_context.conftest import host_layout as host_layout

_CTO_ENV_KEYS = ("SESSION_SEAT", "SESSION_EPIC", "LEARN_UKRAINIAN_DISPATCH_TASK_ID",
                 "LU_WRITE_BOUNDARY_BROKER", "LU_PLACED_LAUNCH", "LU_AGY_REVIEW_BROKER",
                 "LU_INBOX_WORKER", "TRACEPARENT")


def _clean_caller_env(monkeypatch: pytest.MonkeyPatch, **extra: str) -> None:
    for key in _CTO_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    for key, value in extra.items():
        monkeypatch.setenv(key, value)


def _write_task(
    tasks: Path,
    task_id: str,
    *,
    run_nonce: str,
    status: str = "done",
    mode: str = "read-only",
    agent: str = "codex",
    provider: str | None = None,
    result_bytes: bytes | None = b"sealed reply\n",
    result_sha256: str | None = None,
    result_file: str | None = None,
    parent_task_id: str | None = None,
    parent_run_nonce: str | None = None,
    archived: bool = False,
    extra: dict | None = None,
) -> tuple[Path, Path]:
    directory = tasks / "archive" if archived else tasks
    directory.mkdir(parents=True, exist_ok=True)
    record_path = directory / f"{task_id}.json"
    reply_path = directory / f"{task_id}.result"
    digest = result_sha256
    if result_bytes is not None:
        reply_path.write_bytes(result_bytes)
        if digest is None:
            digest = hashlib.sha256(result_bytes).hexdigest()
    record: dict = {
        "schema_version": 2,
        "task_id": task_id,
        "run_nonce": run_nonce,
        "status": status,
        "finished_at": store.now() if status == "done" else None,
        "mode": mode,
        "agent": agent,
        "provider": provider,
        "repo": "public",
        "result_file": result_file if result_file is not None else str(tasks / f"{task_id}.result"),
        "result_sha256": digest,
    }
    if parent_task_id is not None:
        record["parent_task_id"] = parent_task_id
    if parent_run_nonce is not None:
        record["parent_run_nonce"] = parent_run_nonce
    if extra:
        record.update(extra)
    record_path.write_text(json.dumps(record), encoding="utf-8")
    return record_path, reply_path


def test_coordinator_can_stage_a_settled_child_despite_retained_grant_fence(sandbox):
    """Defect class: the grant cutoff permanently hides a completed child's sealed result."""
    _write_task(
        sandbox.tasks, "turn-owner", run_nonce="1" * 32, status="running", mode="workspace-write",
        result_bytes=None, extra={"orchestrator": {"stream": "epic:10"}},
    )
    sandbox.env.pop("LU_PLACEMENT_SETTINGS", None)
    sandbox.env["LEARN_UKRAINIAN_DISPATCH_TASK_ID"] = "turn-owner"
    sandbox.env["LU_INBOX_WORKER"] = f"turn-owner-{'1' * 32}"
    child = sandbox.dispatch()
    record = sandbox.settle(child)
    assert record["status"] == "done" and record["settling_at"] and record["finished_at"]
    args = ("stage-result", child[0], "--run-nonce", child[1], "--to", "turn-owner")
    receipt = json.loads(sandbox.cli(*args).stdout)
    assert receipt["status"] == "staged"
    staged = sandbox.tasks / "turn-owner.inputs" / f"{child[0]}.{child[1]}.result"
    data = staged.read_bytes()
    assert data == b"literal final response"
    assert hashlib.sha256(data).hexdigest() == receipt["sha256"] == record["result_sha256"]
    before = staged.stat()
    assert json.loads(sandbox.cli(*args).stdout)["status"] == "unchanged"
    after = staged.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_source_integrity_and_state_refusals(tmp_path, monkeypatch, capsys):
    """Defect class: tampered digests, wrong nonces, unfinished or non-done tasks are accepted as inputs (AC-01)."""
    tasks = tmp_path / "tasks"
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    _clean_caller_env(monkeypatch, SESSION_SEAT="cto")
    _write_task(tasks, "live-target", run_nonce="2" * 32, status="running", mode="workspace-write", result_bytes=None)

    # Tampered result bytes after sealing.
    _, tampered_reply = _write_task(tasks, "tampered", run_nonce="a" * 32, result_bytes=b"original\n")
    tampered_reply.write_bytes(b"mutated\n")
    assert cli.main(["stage-result", "tampered", "--run-nonce", "a" * 32, "--to", "live-target"]) == 2
    assert "task_input_refused: result_digest_mismatch" in capsys.readouterr().err

    # Wrong run nonce.
    _write_task(tasks, "good", run_nonce="b" * 32, result_bytes=b"ok\n")
    assert cli.main(["stage-result", "good", "--run-nonce", "c" * 32, "--to", "live-target"]) == 2
    assert "task_input_refused: run_nonce_mismatch" in capsys.readouterr().err

    # Missing digest on source record.
    _write_task(tasks, "no-digest", run_nonce="d" * 32, result_bytes=b"ok\n", result_sha256="")
    assert cli.main(["stage-result", "no-digest", "--run-nonce", "d" * 32, "--to", "live-target"]) == 2
    assert "task_input_refused: missing_result_digest" in capsys.readouterr().err

    # Unfinished (spawning, running, settling) and non-done terminal statuses.
    for status, expected in (
        ("spawning", "source_task_unfinished"),
        ("running", "source_task_unfinished"),
        ("failed", "source_task_not_done"),
        ("timeout", "source_task_not_done"),
        ("cancelled", "source_task_not_done"),
        ("crashed", "source_task_not_done"),
        ("no_deliverable", "source_task_not_done"),
        ("rate_limited", "source_task_not_done"),
    ):
        _write_task(tasks, f"src-{status}", run_nonce="e" * 32, status=status, result_bytes=b"partial\n")
        assert cli.main(["stage-result", f"src-{status}", "--run-nonce", "e" * 32, "--to", "live-target"]) == 2
        assert f"task_input_refused: {expected}" in capsys.readouterr().err

    cutoff = "2026-12-17T00:00:00+00:00"
    for fields in (
        {"status": "running", "settling_at": cutoff},
        {"status": "failed", "settling_at": cutoff, "finished_at": cutoff},
        {"settling_at": cutoff, "finished_at": None},
        {"settling_at": cutoff, "finished_at": "2026-12-16T23:59:59Z"},
        {"settling_at": "invalid", "finished_at": cutoff},
        {"finished_at": None},
        {"finished_at": "2026-02-30T00:00:00Z"},
    ):
        _write_task(tasks, "settling", run_nonce="f" * 32, extra=fields)
        assert cli.main(["stage-result", "settling", "--run-nonce", "f" * 32, "--to", "live-target"]) == 2, fields
        assert "task_input_refused: source_task_unfinished" in capsys.readouterr().err

    _, directory = _write_task(tasks, "not-regular", run_nonce="1" * 32)
    directory.unlink()
    directory.mkdir()
    assert cli.main(["stage-result", "not-regular", "--run-nonce", "1" * 32, "--to", "live-target"]) == 2
    assert "task_input_refused: not a regular file" in capsys.readouterr().err

    # Malformed --input-from-task selector.
    for bad in ("no-colon", "a:b:c", ":nonce", "task:", "../escape:12345678", "task:bad/nonce"):
        with pytest.raises(ValueError, match="task_input_refused: invalid_source_spec"):
            task_inputs.parse_source_spec(bad)

    assert not (tasks / "live-target.inputs").exists()


def test_archived_source_verifies_only_with_archived_sibling_result(tmp_path, monkeypatch, capsys):
    """Defect class: an archived task reads a stray hot result file instead of its archived sibling."""
    tasks = tmp_path / "tasks"
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    _clean_caller_env(monkeypatch, SESSION_SEAT="cto")
    _write_task(tasks, "live-target", run_nonce="2" * 32, status="running", mode="workspace-write", result_bytes=None)

    _write_task(tasks, "archived-ok", run_nonce="1" * 32, archived=True, result_bytes=b"archived payload\n")
    assert cli.main(["stage-result", "archived-ok", "--run-nonce", "1" * 32, "--to", "live-target"]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "staged"
    assert Path(receipt["path"]).read_bytes() == b"archived payload\n"

    # Archived record without archived sibling .result must not fall back to a hot .result file.
    _, archived_reply = _write_task(tasks, "archived-missing", run_nonce="3" * 32, archived=True, result_bytes=b"hot\n")
    archived_reply.unlink()
    (tasks / "archived-missing.result").write_bytes(b"hot\n")
    assert cli.main(["stage-result", "archived-missing", "--run-nonce", "3" * 32, "--to", "live-target"]) == 2
    assert "task_input_refused: result_path_mismatch" in capsys.readouterr().err


def test_caller_authorization_enforces_seat_or_source_starter(tmp_path, monkeypatch, capsys):
    """Defect class: an unauthorized caller, spoofed worker, or wrong turn run stages another task's result (AC-02)."""
    tasks = tmp_path / "tasks"
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    turn_nonce = "1" * 32
    other_nonce = "2" * 32
    child_nonce = "3" * 32
    sibling_nonce = "4" * 32
    _write_task(
        tasks, "turn-owner", run_nonce=turn_nonce, status="running", mode="workspace-write",
        result_bytes=None, extra={"orchestrator": {"stream": "epic:10"}},
    )
    _write_task(
        tasks, "turn-other", run_nonce=other_nonce, status="running", mode="workspace-write",
        result_bytes=None, extra={"orchestrator": {"stream": "epic:20"}},
    )
    _write_task(
        tasks, "child-a", run_nonce=child_nonce, status="done", result_bytes=b"child-a-data\n",
        parent_task_id="turn-owner", parent_run_nonce=turn_nonce,
    )
    _write_task(
        tasks, "child-live", run_nonce=sibling_nonce, status="running", mode="workspace-write",
        result_bytes=None, parent_task_id="turn-owner", parent_run_nonce=turn_nonce,
    )

    # Anonymous non-seat shell is refused.
    _clean_caller_env(monkeypatch)
    assert cli.main(["stage-result", "child-a", "--run-nonce", child_nonce, "--to", "turn-owner"]) == 2
    assert "task_input_refused: caller_unauthorized" in capsys.readouterr().err

    # Unrelated worker is refused, even if it sets SESSION_SEAT=cto and --initiator claude-cto.
    _clean_caller_env(
        monkeypatch,
        LEARN_UKRAINIAN_DISPATCH_TASK_ID="turn-other",
        SESSION_SEAT="cto",
        SESSION_EPIC="epics",
    )
    assert cli.main([
        "stage-result", "child-a", "--run-nonce", child_nonce, "--to", "turn-other", "--initiator", "claude-cto",
    ]) == 2
    assert "task_input_refused: caller_not_source_starter" in capsys.readouterr().err

    # Empty worker marker never falls through to CTO seat.
    _clean_caller_env(monkeypatch, LEARN_UKRAINIAN_DISPATCH_TASK_ID="", SESSION_SEAT="cto")
    assert cli.main(["stage-result", "child-a", "--run-nonce", child_nonce, "--to", "turn-owner"]) == 2
    assert "task_input_refused: caller_unauthorized" in capsys.readouterr().err

    # Sandboxed / placed / brokered markers are always refused.
    for marker in ("LU_WRITE_BOUNDARY_BROKER", "LU_PLACED_LAUNCH", "LU_AGY_REVIEW_BROKER"):
        _clean_caller_env(monkeypatch, LEARN_UKRAINIAN_DISPATCH_TASK_ID="turn-owner", **{marker: "1"})
        assert cli.main(["stage-result", "child-a", "--run-nonce", child_nonce, "--to", "turn-owner"]) == 2
        assert "task_input_refused: caller_unauthorized" in capsys.readouterr().err

    # Coordinator cannot stage its own child into another coordinator's live turn.
    _clean_caller_env(monkeypatch, LEARN_UKRAINIAN_DISPATCH_TASK_ID="turn-owner")
    assert cli.main(["stage-result", "child-a", "--run-nonce", child_nonce, "--to", "turn-other"]) == 2
    assert "task_input_refused: caller_not_target_owner" in capsys.readouterr().err

    # Stale LU_INBOX_WORKER (different run nonce) is refused.
    _clean_caller_env(
        monkeypatch,
        LEARN_UKRAINIAN_DISPATCH_TASK_ID="turn-owner",
        LU_INBOX_WORKER=f"turn-owner-{'9' * 32}",
    )
    assert cli.main(["stage-result", "child-a", "--run-nonce", child_nonce, "--to", "turn-owner"]) == 2
    assert "task_input_refused: caller_identity_mismatch" in capsys.readouterr().err

    # Reused parent task ID with a different parent_run_nonce is refused.
    _write_task(
        tasks, "stale-child", run_nonce="5" * 32, status="done", result_bytes=b"old\n",
        parent_task_id="turn-owner", parent_run_nonce="0" * 32,
    )
    _clean_caller_env(monkeypatch, LEARN_UKRAINIAN_DISPATCH_TASK_ID="turn-owner")
    assert cli.main(["stage-result", "stale-child", "--run-nonce", "5" * 32, "--to", "turn-owner"]) == 2
    assert "task_input_refused: caller_not_source_starter" in capsys.readouterr().err

    # Coordinator stages its own child into itself and into its own running child without the CTO seat.
    _clean_caller_env(
        monkeypatch,
        LEARN_UKRAINIAN_DISPATCH_TASK_ID="turn-owner",
        LU_INBOX_WORKER=f"turn-owner-{turn_nonce}",
    )
    assert cli.main(["stage-result", "child-a", "--run-nonce", child_nonce, "--to", "turn-owner"]) == 0
    self_receipt = json.loads(capsys.readouterr().out)
    assert self_receipt["status"] == "staged"
    assert Path(self_receipt["path"]).read_bytes() == b"child-a-data\n"

    assert cli.main(["stage-result", "child-a", "--run-nonce", child_nonce, "--to", "child-live"]) == 0
    child_receipt = json.loads(capsys.readouterr().out)
    assert child_receipt["status"] == "staged"
    assert Path(child_receipt["path"]).read_bytes() == b"child-a-data\n"

    # CTO seat may stage any finished task into any eligible live task.
    _clean_caller_env(monkeypatch, SESSION_SEAT="cto")
    assert cli.main(["stage-result", "child-a", "--run-nonce", child_nonce, "--to", "turn-other"]) == 0
    cto_receipt = json.loads(capsys.readouterr().out)
    assert cto_receipt["status"] == "staged"
    assert Path(cto_receipt["path"]).read_bytes() == b"child-a-data\n"


def test_size_link_credential_checkout_and_count_limits_hold(tmp_path, monkeypatch, capsys):
    """Defect class: oversized files, symlinks, hard links, credential paths, or excess inputs bypass limits (AC-03)."""
    tasks = tmp_path / "tasks"
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    home = tmp_path / "home"
    restricted_key_path = home / ".ssh" / "id_rsa"
    restricted_key_path.parent.mkdir(parents=True)
    restricted_key_path.write_bytes(b"restricted-fixture\n")
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setattr(agy_sandbox.Path, "home", staticmethod(lambda: home))
    monkeypatch.setattr(
        git, "resolve_repo", lambda _key=None: (checkout, {"key": "public", "github": "example/public"})
    )
    _clean_caller_env(monkeypatch, SESSION_SEAT="cto")
    _write_task(tasks, "live-target", run_nonce="2" * 32, status="running", mode="workspace-write", result_bytes=None)

    # Oversized result (> MAX_INPUT_BYTES).
    _, huge_reply = _write_task(tasks, "huge", run_nonce="a" * 32, result_bytes=b"x")
    os.truncate(huge_reply, agy_sandbox.MAX_INPUT_BYTES + 1)
    assert cli.main(["stage-result", "huge", "--run-nonce", "a" * 32, "--to", "live-target"]) == 2
    assert f"larger than {agy_sandbox.MAX_INPUT_BYTES} bytes" in capsys.readouterr().err

    # Symlink .result file.
    real_payload = tmp_path / "payload.txt"
    real_payload.write_bytes(b"linked\n")
    _, sym_reply = _write_task(tasks, "sym", run_nonce="b" * 32, result_bytes=b"linked\n")
    sym_reply.unlink()
    sym_reply.symlink_to(real_payload)
    assert cli.main(["stage-result", "sym", "--run-nonce", "b" * 32, "--to", "live-target"]) == 2
    assert "task_input_refused: symlink" in capsys.readouterr().err

    # Hard-linked .result file.
    _, hard_reply = _write_task(tasks, "hard", run_nonce="c" * 32, result_bytes=b"aliased\n")
    (tmp_path / "hard-alias.result").hardlink_to(hard_reply)
    assert cli.main(["stage-result", "hard", "--run-nonce", "c" * 32, "--to", "live-target"]) == 2
    assert "task_input_refused: hard link" in capsys.readouterr().err

    # Tampered result_file under a protected credential directory.
    _write_task(
        tasks, "cred", run_nonce="d" * 32, result_bytes=b"restricted-fixture\n",
        result_file=str(restricted_key_path),
    )
    assert cli.main(["stage-result", "cred", "--run-nonce", "d" * 32, "--to", "live-target"]) == 2
    assert "task_input_refused: path is under a credential directory" in capsys.readouterr().err

    # Tampered result_file inside the primary checkout.
    inside = checkout / "tracked.txt"
    inside.write_bytes(b"inside\n")
    _write_task(
        tasks, "inside", run_nonce="e" * 32, result_bytes=b"inside\n",
        result_file=str(inside),
    )
    assert cli.main(["stage-result", "inside", "--run-nonce", "e" * 32, "--to", "live-target"]) == 2
    assert "task_input_refused: path is inside the primary checkout" in capsys.readouterr().err

    # Symlink destination .inputs directory is refused.
    decoy = tmp_path / "decoy-inputs"
    decoy.mkdir()
    _write_task(tasks, "valid-src", run_nonce="f" * 32, result_bytes=b"good\n")
    (tasks / "live-target.inputs").symlink_to(decoy)
    assert cli.main(["stage-result", "valid-src", "--run-nonce", "f" * 32, "--to", "live-target"]) == 2
    assert "task_input_refused: unsafe_target_inputs_dir" in capsys.readouterr().err
    (tasks / "live-target.inputs").unlink()

    # Count limit: 8 distinct results succeed, 9th refuses.
    for index in range(agy_sandbox.MAX_INPUTS + 1):
        nonce = f"{index:032x}"
        _write_task(tasks, f"src-{index}", run_nonce=nonce, result_bytes=f"item-{index}\n".encode())
        rc = cli.main(["stage-result", f"src-{index}", "--run-nonce", nonce, "--to", "live-target"])
        out_err = capsys.readouterr()
        if index < agy_sandbox.MAX_INPUTS:
            assert rc == 0, out_err.err
        else:
            assert rc == 2
            assert f"more than {agy_sandbox.MAX_INPUTS} inputs" in out_err.err

    # Conflicting existing destination file is refused and left unmodified.
    existing = tasks / "live-target.inputs" / f"src-0.{'0' * 32}.result"
    existing.chmod(0o600)
    existing.write_bytes(b"different\n")
    existing.chmod(0o400)
    assert cli.main(["stage-result", "src-0", "--run-nonce", "0" * 32, "--to", "live-target"]) == 2
    assert "task_input_refused: destination_conflict" in capsys.readouterr().err
    assert existing.read_bytes() == b"different\n"

    # Non-.result files in .inputs and launch-time --input bindings count toward MAX_INPUTS.
    _write_task(
        tasks, "nonresult-target", run_nonce="3" * 32, status="running", mode="workspace-write", result_bytes=None,
    )
    (tasks / "nonresult-target.inputs").mkdir(mode=0o700)
    for idx in range(agy_sandbox.MAX_INPUTS):
        (tasks / "nonresult-target.inputs" / f"note-{idx}.md").write_text("note\n", encoding="utf-8")
    assert cli.main(["stage-result", "valid-src", "--run-nonce", "f" * 32, "--to", "nonresult-target"]) == 2
    assert f"more than {agy_sandbox.MAX_INPUTS} inputs" in capsys.readouterr().err

    _write_task(
        tasks, "bound-target", run_nonce="4" * 32, status="running", mode="workspace-write", result_bytes=None,
        extra={"options": {"inputs": json.dumps([{"mount": f"/in/{i}"} for i in range(agy_sandbox.MAX_INPUTS - 1)])}},
    )
    assert cli.main(["stage-result", "valid-src", "--run-nonce", "f" * 32, "--to", "bound-target"]) == 0
    capsys.readouterr()
    # Repeating the already-staged item at the cap succeeds without mutation; a new item is refused.
    assert cli.main(["stage-result", "valid-src", "--run-nonce", "f" * 32, "--to", "bound-target"]) == 0
    capsys.readouterr()
    _write_task(tasks, "extra-src", run_nonce="9" * 32, result_bytes=b"extra\n")
    assert cli.main(["stage-result", "extra-src", "--run-nonce", "9" * 32, "--to", "bound-target"]) == 2
    assert f"more than {agy_sandbox.MAX_INPUTS} inputs" in capsys.readouterr().err


def test_stage_result_idempotency_and_target_guards(tmp_path, monkeypatch, capsys):
    """Defect class: repeated staging mutates the file or stages into ineligible targets (AC-04)."""
    tasks = tmp_path / "tasks"
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    _clean_caller_env(monkeypatch, SESSION_SEAT="cto")
    nonce = "a" * 32
    _write_task(tasks, "src", run_nonce=nonce, result_bytes=b"stable result\n")
    _write_task(tasks, "live-write", run_nonce="b" * 32, status="running", mode="workspace-write", result_bytes=None)

    assert cli.main(["stage-result", "src", "--run-nonce", nonce, "--to", "live-write"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["status"] == "staged"
    dest = Path(first["path"])
    before = dest.stat()
    assert before.st_mode & 0o777 == 0o400

    # Repeating the exact step leaves inode, mtime, ctime and content untouched and succeeds.
    assert cli.main(["stage-result", "src", "--run-nonce", nonce, "--to", "live-write"]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["status"] == "unchanged"
    assert second["sha256"] == first["sha256"]
    after = dest.stat()
    assert (after.st_ino, after.st_mtime_ns, after.st_ctime_ns) == (before.st_ino, before.st_mtime_ns, before.st_ctime_ns)

    # Ineligible targets are refused: non-running, remote placed, muse, savant, isolated review, unmounted read-only.
    _write_task(tasks, "done-target", run_nonce="c" * 32, status="done", mode="workspace-write", result_bytes=b"x")
    assert cli.main(["stage-result", "src", "--run-nonce", nonce, "--to", "done-target"]) == 2
    assert "task_input_refused: target_task_not_running" in capsys.readouterr().err

    _write_task(
        tasks, "remote-target", run_nonce="d" * 32, status="running", mode="workspace-write",
        result_bytes=None, extra={"server": "peer-a", "placement": {"server": "peer-a"}},
    )
    assert cli.main(["stage-result", "src", "--run-nonce", nonce, "--to", "remote-target"]) == 2
    assert "task_input_refused: target_task_placed_remote" in capsys.readouterr().err

    _write_task(tasks, "muse-target", run_nonce="e" * 32, status="running", mode="read-only", agent="muse", result_bytes=None)
    assert cli.main(["stage-result", "src", "--run-nonce", nonce, "--to", "muse-target"]) == 2
    assert "task_input_refused: target_provider_unsupported" in capsys.readouterr().err

    _write_task(
        tasks, "savant-target", run_nonce="f" * 32, status="running", mode="read-only",
        agent="opencode", provider="subq", result_bytes=None,
    )
    assert cli.main(["stage-result", "src", "--run-nonce", nonce, "--to", "savant-target"]) == 2
    assert "task_input_refused: target_provider_unsupported" in capsys.readouterr().err

    _write_task(
        tasks, "ro-unmounted", run_nonce="1" * 32, status="running", mode="read-only",
        agent="codex", result_bytes=None,
    )
    assert cli.main(["stage-result", "src", "--run-nonce", nonce, "--to", "ro-unmounted"]) == 2
    assert "task_input_refused: target_inputs_not_mounted" in capsys.readouterr().err

    # Once a read-only target's .inputs folder exists (mounted at launch), staging succeeds.
    (tasks / "ro-unmounted.inputs").mkdir(mode=0o700)
    assert cli.main(["stage-result", "src", "--run-nonce", nonce, "--to", "ro-unmounted"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "staged"


def test_dispatch_input_from_task_stages_dedupes_rolls_back_and_preserves_advisory_binding(
    tmp_path, monkeypatch, capsys,
):
    """Defect class: --input-from-task mutates disk on dry-run, breaks advisory binding, or leaks files on failed start."""
    tasks = tmp_path / "tasks"
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    _clean_caller_env(monkeypatch, SESSION_SEAT="cto")
    monkeypatch.setattr(
        git, "resolve_repo", lambda _key=None: (checkout, {"key": "public", "github": "example/public"})
    )
    monkeypatch.setattr(git, "worktree_plan", lambda *args, **kwargs: (tmp_path / "wt", "codex/next", "a" * 40))
    monkeypatch.setattr(git, "create_worktree", Mock())
    monkeypatch.setattr(worker, "settle_left_worktrees", lambda: None)
    monkeypatch.setattr(agy_sandbox, "native_unavailable", lambda: None)
    monkeypatch.setattr(cli.providers, "read_only_refusal", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli.headroom, "check_plan", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli.headroom, "check_runtime", lambda *_a, **_kw: None)
    monkeypatch.setattr(host_admission, "precheck", lambda *_a, **_kw: None)
    monkeypatch.setattr(host_admission, "check_credit", lambda *_a, **_kw: None)

    src_nonce = "a" * 32
    _write_task(
        tasks, "finished-child", run_nonce=src_nonce, result_bytes=b"sealed answer\n",
        extra={"settling_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:00Z"},
    )

    # Omitting --input-from-task must keep vars(args) free of the key (advisory binding invariant).
    base_args = cli.build_parser().parse_args([
        "dispatch", "--agent", "codex", "--model", current_sol(), "--model-reason", "test", "--prompt", "hi",
    ])
    assert "input_from_task" not in vars(base_args)
    assert checks.advisory_binding(base_args, b"hi")[2] == checks.advisory_binding(base_args, b"hi")[2]

    # Dry-run verifies and reports planned task_inputs without creating any .inputs directory on disk.
    dry_cmd = [
        "dispatch", "--agent", "codex", "--model", current_sol(), "--model-reason", "test",
        "--task-id", "next-task",
        "--mode", "read-only",
        "--prompt", f"Read $LU_TASKS_DIR/next-task.inputs/finished-child.{src_nonce}.result",
        "--input-from-task", f"finished-child:{src_nonce}",
        "--input-from-task", f"finished-child:{src_nonce}",  # duplicate deduplicated (AC-04)
        "--dry-run",
    ]
    assert cli.main(dry_cmd) == 0, capsys.readouterr().err
    plan = json.loads(capsys.readouterr().out)
    assert len(plan["task_inputs"]) == 1
    assert plan["task_inputs"][0]["source_task_id"] == "finished-child"
    assert not (tasks / "next-task.inputs").exists()

    # If worker.start fails after staging, rollback removes newly-created staged files and empty .inputs dir.
    monkeypatch.setattr(worker, "start", Mock(side_effect=RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):
        cli.main([arg for arg in dry_cmd if arg != "--dry-run"])
    assert not (tasks / "next-task.inputs").exists()

    # Successful real dispatch stages the 0400 file, records task_inputs, and appends manifest to the prompt.
    captured: dict = {}

    def fake_start(spec, record, prompt, _timeout):
        captured["spec"] = spec
        captured["record"] = record
        captured["prompt"] = prompt
        store.create(record, prompt)

    monkeypatch.setattr(worker, "start", fake_start)
    assert cli.main([arg for arg in dry_cmd if arg != "--dry-run"]) == 0, capsys.readouterr().err
    staged = tasks / "next-task.inputs" / f"finished-child.{src_nonce}.result"
    assert staged.is_file()
    assert staged.stat().st_mode & 0o777 == 0o400
    assert staged.read_bytes() == b"sealed answer\n"
    assert captured["record"]["task_inputs"] == [{
        "source_task_id": "finished-child",
        "source_run_nonce": src_nonce,
        "relative_path": f"finished-child.{src_nonce}.result",
        "sha256": hashlib.sha256(b"sealed answer\n").hexdigest(),
        "bytes": len(b"sealed answer\n"),
    }]
    assert "input_from_task" not in captured["record"]["options"]
    assert f"$LU_TASKS_DIR/next-task.inputs/finished-child.{src_nonce}.result" in captured["prompt"].decode()

    # Providers that use --add-dir (claude/cursor) pick up the newly staged .inputs directory via worker_reads.
    reads = runtime_context.worker_reads("next-task", root=tasks)
    assert (tasks / "next-task.inputs") in reads

    # Private source task cannot be placed on a remote peer.
    _write_task(
        tasks, "priv-child", run_nonce="b" * 32, result_bytes=b"private\n",
        extra={"repo": "private-repo"},
    )
    monkeypatch.setattr(emit, "record_visibility", lambda record, *_a, **_kw: (
        emit.PRIVATE if record.get("task_id") == "priv-child" else emit.PUBLIC
    ))
    assert cli.main([
        "dispatch", "--agent", "codex", "--model", current_sol(), "--model-reason", "test",
        "--task-id", "peer-next", "--mode", "read-only", "--server", "peer-a",
        "--prompt", "Inspect staged input.", "--input-from-task", f"priv-child:{'b' * 32}", "--dry-run",
    ]) == 2
    assert "placement_repo_private_unsupported" in capsys.readouterr().err

    # Unsupported target providers and self-reference are refused before admission.
    assert cli.main([
        "dispatch", "--agent", "muse", "--model", "muse-wonder-full-1.0", "--model-reason", "test",
        "--task-id", "muse-next", "--mode", "read-only",
        "--prompt", "Inspect.", "--input-from-task", f"finished-child:{src_nonce}", "--dry-run",
    ]) == 2
    assert "task_input_refused: target_provider_unsupported" in capsys.readouterr().err

    assert cli.main([
        "dispatch", "--agent", "opencode", "--provider", "subq", "--model", "savant-1", "--model-reason", "test",
        "--task-id", "savant-next", "--mode", "read-only", "--data-class", "public-code",
        "--prompt", "Inspect.", "--input-from-task", f"finished-child:{src_nonce}", "--dry-run",
    ]) == 2
    assert "task_input_refused: target_provider_unsupported" in capsys.readouterr().err

    assert cli.main([
        "dispatch", "--agent", "codex", "--model", current_sol(), "--model-reason", "test",
        "--task-id", "finished-child", "--mode", "read-only",
        "--prompt", "Inspect.", "--input-from-task", f"finished-child:{src_nonce}", "--dry-run",
    ]) == 2
    assert "task_input_refused: source_and_target_same_task" in capsys.readouterr().err

    # Combined --input and --input-from-task count is capped at MAX_INPUTS.
    raw_input = tmp_path / "raw.txt"
    raw_input.write_bytes(b"raw\n")
    extra_flags: list[str] = ["--input", str(raw_input)]
    for index in range(agy_sandbox.MAX_INPUTS):
        nonce = f"{index + 10:032x}"
        _write_task(tasks, f"cap-{index}", run_nonce=nonce, result_bytes=b"ok\n")
        extra_flags += ["--input-from-task", f"cap-{index}:{nonce}"]
    assert cli.main([
        "dispatch", "--agent", "agy", "--model", "gemini-4-hydrogen-medium", "--model-reason", "test",
        "--task-id", "over-cap", "--mode", "read-only",
        "--prompt", "Inspect.", *extra_flags, "--dry-run",
    ]) == 2
    assert f"more than {agy_sandbox.MAX_INPUTS} inputs" in capsys.readouterr().err


def test_orchestrator_turn_accepts_input_from_task_on_dry_run(tmp_path, monkeypatch, capsys):
    """Defect class: --mode orchestrator refuses --input-from-task although turns consume sealed task results."""
    tasks = tmp_path / "tasks"
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    _clean_caller_env(monkeypatch, SESSION_SEAT="cto")
    monkeypatch.setattr(
        git, "resolve_repo", lambda _key=None: (checkout, {"key": "public", "github": "example/public"})
    )
    monkeypatch.setattr(git, "worktree_plan", lambda *args, **kwargs: (tmp_path / "wt", "codex/turn", "a" * 40))
    monkeypatch.setattr(worker, "settle_left_worktrees", lambda: None)
    monkeypatch.setattr(cli.headroom, "check_plan", lambda *_a, **_kw: None)
    monkeypatch.setattr(host_admission, "precheck", lambda *_a, **_kw: None)
    monkeypatch.setattr(host_admission, "check_credit", lambda *_a, **_kw: None)
    monkeypatch.setattr(host_admission, "check", lambda *_a, **_kw: {"ok": True})
    monkeypatch.setattr(host_admission, "turn_lease_probe", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli.checks, "check_model_admission", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        "lu_machinery.dispatcher.environment.orchestrator_identity",
        lambda *_a, **_kw: Mock(slot="codex-driver", session_epic="epics"),
    )
    monkeypatch.setattr(
        "lu_machinery.orchestration.dispatch_isolation.probe_isolation",
        lambda *_a, **_kw: Mock(ready=True, reason=None),
    )

    src_nonce = "c" * 32
    _write_task(tasks, "prior-audit", run_nonce=src_nonce, result_bytes=b"audit findings\n")
    assert cli.main([
        "dispatch", "--agent", "codex", "--model", current_sol(), "--model-reason", "test",
        "--mode", "orchestrator", "--stream", "epic:1122", "--initiator", "claude-cto",
        "--task-id", "turn-next", "--prompt", "Drive epic:1122 with the prior audit.",
        "--input-from-task", f"prior-audit:{src_nonce}", "--dry-run",
    ]) == 0, capsys.readouterr().err
    plan = json.loads(capsys.readouterr().out)
    assert plan["orchestrator"] == {"stream": "epic:1122"}
    assert plan["task_inputs"][0]["source_task_id"] == "prior-audit"
    assert not (tasks / "turn-next.inputs").exists()


def test_stage_result_help_documents_usage_outputs_and_exit_codes():
    """Defect class: stage-result --help drops required CLI help standard sections."""
    parser = cli.build_parser()
    subparsers = next(action for action in parser._actions if isinstance(action, cli.argparse._SubParsersAction))
    help_text = subparsers.choices["stage-result"].format_help()
    for required in ("Examples:", "Outputs:", "Side effects:", "Exit codes:", "Related:", "--run-nonce", "--to"):
        assert required in help_text


def test_coordinator_stages_child_result_and_sandbox_reads_it_readonly(
    tmp_path, monkeypatch, configured_roots, host_layout,  # noqa: F811
):
    """Defect class: a staged child result is unreadable inside the sandbox, writable inside it, or leaks sibling files."""
    if not _bwrap_usable():
        pytest.skip("needs a usable unprivileged bubblewrap")
    _, worktree = _linked_worktree(tmp_path)
    _bind_agy_test_host(monkeypatch, host_layout, configured_roots.product)
    tasks = Path(os.environ["LU_TASKS_DIR"])
    turn_nonce = "1" * 32
    child_nonce = "2" * 32
    _write_task(
        tasks, "turn-coord", run_nonce=turn_nonce, status="running", mode="workspace-write",
        agent="agy", result_bytes=None, extra={"orchestrator": {"stream": "epic:42"}},
    )
    _write_task(
        tasks, "child-1", run_nonce=child_nonce, status="done", result_bytes=b"verified child output\n",
        parent_task_id="turn-coord", parent_run_nonce=turn_nonce,
    )
    _write_task(
        tasks, "unrelated-task", run_nonce="9" * 32, status="done", result_bytes=b"must-stay-hidden\n",
    )

    # Coordinator stages its own child without the CTO seat.
    _clean_caller_env(
        monkeypatch,
        LEARN_UKRAINIAN_DISPATCH_TASK_ID="turn-coord",
        LU_INBOX_WORKER=f"turn-coord-{turn_nonce}",
    )
    receipt = task_inputs.stage_result("child-1", child_nonce, "turn-coord", env=os.environ)
    assert receipt["status"] == "staged"
    rel = receipt["relative_path"]

    # Launch a real read-only AGY bubblewrap sandbox for turn-coord to prove the staged input is visible
    # read-only inside the sandbox while sibling task records and source .result stay hidden.
    script = (
        "set -eu; "
        f'cat "$LU_TASKS_DIR/turn-coord.inputs/{rel}"; '
        f'if echo x >> "$LU_TASKS_DIR/turn-coord.inputs/{rel}" 2>/dev/null; then exit 4; fi; '
        'test ! -e "$LU_TASKS_DIR/child-1.result" || exit 5; '
        'test ! -e "$LU_TASKS_DIR/unrelated-task.result" || exit 6; '
        'test ! -e "$LU_TASKS_DIR/turn-coord.json" || exit 7; '
        "exit 0"
    )
    argv, env = _launch(tmp_path, worktree, "turn-coord", ["/bin/sh", "-c", script], [])
    run = subprocess.run(argv, env=env, cwd=worktree, capture_output=True, text=True, timeout=90, check=False)
    assert run.returncode == 0, run.stderr
    assert run.stdout == "verified child output\n"


def test_documented_stage_result_and_input_from_task_commands_parse():
    """Defect class: documented orchestrator commands drift from the real dispatcher CLI parser."""
    text = machinery_path("agents_extensions/shared/skills/drive-epic/references/orchestrator-turn.md").read_text(
        encoding="utf-8",
    )
    blocks = re.findall(r"^```bash\n(.*?)^```", text, re.M | re.S)
    staging_block = next(block for block in blocks if "stage-result" in block)
    lines = [line.strip() for line in staging_block.replace("\\\n", " ").splitlines() if line.strip()]
    assert len(lines) == 2
    subs = {
        "<child-task-id>": "child-1",
        "<nonce>": "a" * 32,
        '"$LEARN_UKRAINIAN_DISPATCH_TASK_ID"': "turn-1",
        "<agent>": "codex",
        "<model>": current_sol(),
        "<brief.md>": "brief.md",
    }
    for line in lines:
        for placeholder, value in subs.items():
            line = line.replace(placeholder, value)
        words = shlex.split(line)
        assert words[:3] == [".venv/bin/python", "-m", "lu_machinery.dispatch"]
        parsed = cli.build_parser().parse_args(words[3:])
        assert parsed.command in {"stage-result", "dispatch"}


def test_private_source_refused_for_opencode_and_propagates_across_hops(tmp_path, monkeypatch, capsys):
    """Defect class: private task results reach opencode or lose private visibility on a second hop."""
    tasks = tmp_path / "tasks"
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    _clean_caller_env(monkeypatch, SESSION_SEAT="cto")
    monkeypatch.setattr(
        git, "resolve_repo", lambda _key=None: (
            checkout, {"key": "machinery", "github": "agentic-machinery/machinery", "visibility": "public"},
        ),
    )
    monkeypatch.setattr(git, "worktree_plan", lambda *args, **kwargs: (tmp_path / "wt", "codex/hop", "a" * 40))
    monkeypatch.setattr(git, "create_worktree", Mock())
    monkeypatch.setattr(worker, "settle_left_worktrees", lambda: None)
    monkeypatch.setattr(agy_sandbox, "native_unavailable", lambda: None)
    monkeypatch.setattr(cli.providers, "read_only_refusal", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli.headroom, "check_plan", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli.headroom, "check_runtime", lambda *_a, **_kw: None)
    monkeypatch.setattr(host_admission, "precheck", lambda *_a, **_kw: None)
    monkeypatch.setattr(host_admission, "check_credit", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli.checks, "check_model_admission", lambda *_a, **_kw: None)

    priv_nonce = "a" * 32
    _write_task(
        tasks, "priv-child", run_nonce=priv_nonce, result_bytes=b"private payload\n",
        extra={"repo": "hramatka", "repository": "agentic-machinery/hramatka"},
    )
    assert emit.record_visibility(store.read("priv-child", tasks_root=tasks)) == emit.PRIVATE

    # Command 1: dispatch --input-from-task into opencode on a public repo is refused with zero staged files.
    assert cli.main([
        "dispatch", "--agent", "opencode", "--model", "deepseek-v4.1-flash", "--model-reason", "test", "--repo", "machinery",
        "--task-id", "leak-dispatch", "--mode", "read-only", "--prompt", "Inspect staged input.",
        "--input-from-task", f"priv-child:{priv_nonce}", "--dry-run",
    ]) == 2
    assert "task_input_refused: private_source_unsupported" in capsys.readouterr().err
    assert not (tasks / "leak-dispatch.inputs").exists()

    # Command 2: stage-result into a running opencode task is refused with zero staged files.
    _write_task(
        tasks, "live-opencode", run_nonce="b" * 32, status="running", agent="opencode", provider="deepseek",
        mode="workspace-write", result_bytes=None,
        extra={"repo": "machinery", "repository": "agentic-machinery/machinery"},
    )
    assert cli.main(["stage-result", "priv-child", "--run-nonce", priv_nonce, "--to", "live-opencode"]) == 2
    assert "task_input_refused: private_source_unsupported" in capsys.readouterr().err
    assert not (tasks / "live-opencode.inputs").exists()
    assert store.read("live-opencode", tasks_root=tasks).get("data_class") is None

    # First hop via dispatch --input-from-task into an eligible public codex task marks it private.
    captured: dict = {}

    def fake_start(_spec, record, prompt, _timeout):
        captured["record"] = record
        store.create(record, prompt)

    monkeypatch.setattr(worker, "start", fake_start)
    assert cli.main([
        "dispatch", "--agent", "codex", "--model", current_sol(), "--model-reason", "test", "--repo", "machinery",
        "--task-id", "hop-1-dispatch", "--mode", "read-only", "--prompt", "Inspect staged input.",
        "--input-from-task", f"priv-child:{priv_nonce}",
    ]) == 0, capsys.readouterr().err
    assert captured["record"]["data_class"] == task_inputs.PRIVATE_INPUT_DATA_CLASS
    assert emit.record_visibility(captured["record"]) == emit.PRIVATE

    # Seal hop-1-dispatch and confirm a second hop to opencode (both commands) and peer placement are refused.
    hop1_nonce = captured["record"]["run_nonce"]
    hop1_bytes = b"derived summary\n"
    (tasks / "hop-1-dispatch.result").write_bytes(hop1_bytes)
    captured["record"]["status"] = "done"
    captured["record"]["finished_at"] = store.now()
    captured["record"]["result_sha256"] = hashlib.sha256(hop1_bytes).hexdigest()
    store.replace(captured["record"], path=tasks / "hop-1-dispatch.json", require_existing=True)

    assert cli.main([
        "dispatch", "--agent", "opencode", "--model", "deepseek-v4.1-flash", "--model-reason", "test", "--repo", "machinery",
        "--task-id", "hop-2-opencode", "--mode", "read-only", "--prompt", "Inspect derived input.",
        "--input-from-task", f"hop-1-dispatch:{hop1_nonce}", "--dry-run",
    ]) == 2
    assert "task_input_refused: private_source_unsupported" in capsys.readouterr().err

    assert cli.main(["stage-result", "hop-1-dispatch", "--run-nonce", hop1_nonce, "--to", "live-opencode"]) == 2
    assert "task_input_refused: private_source_unsupported" in capsys.readouterr().err

    assert cli.main([
        "dispatch", "--agent", "codex", "--model", current_sol(), "--model-reason", "test", "--repo", "machinery",
        "--task-id", "hop-2-peer", "--mode", "read-only", "--server", "peer-a",
        "--prompt", "Inspect derived input.", "--input-from-task", f"hop-1-dispatch:{hop1_nonce}", "--dry-run",
    ]) == 2
    assert "placement_repo_private_unsupported" in capsys.readouterr().err

    # First hop via stage-result into a live public codex task marks the target record private on disk.
    live_nonce = "c" * 32
    _write_task(
        tasks, "hop-1-live", run_nonce=live_nonce, status="running", agent="codex", provider="codex",
        mode="workspace-write", result_bytes=None,
        extra={"repo": "machinery", "repository": "agentic-machinery/machinery"},
    )
    stale_supervisor_copy = store.read("hop-1-live", tasks_root=tasks)
    assert emit.record_visibility(stale_supervisor_copy) == emit.PUBLIC
    assert cli.main(["stage-result", "priv-child", "--run-nonce", priv_nonce, "--to", "hop-1-live"]) == 0
    capsys.readouterr()
    tainted = store.read("hop-1-live", tasks_root=tasks)
    assert tainted["data_class"] == task_inputs.PRIVATE_INPUT_DATA_CLASS
    assert emit.record_visibility(tainted) == emit.PRIVATE
    assert len(tainted["task_inputs"]) == 1

    # Repeat stage-result leaves both the staged file and the target record untouched (AC-04).
    rec_stat_before = (tasks / "hop-1-live.json").stat()
    assert cli.main(["stage-result", "priv-child", "--run-nonce", priv_nonce, "--to", "hop-1-live"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "unchanged"
    rec_stat_after = (tasks / "hop-1-live.json").stat()
    assert (rec_stat_after.st_ino, rec_stat_after.st_mtime_ns) == (rec_stat_before.st_ino, rec_stat_before.st_mtime_ns)

    # A stale supervisor copy written at settlement must preserve the private mark and task_inputs
    # (and cannot downgrade private back to a public data_class).
    live_bytes = b"live derived output\n"
    (tasks / "hop-1-live.result").write_bytes(live_bytes)
    stale_supervisor_copy["status"] = "done"
    stale_supervisor_copy["finished_at"] = store.now()
    stale_supervisor_copy["result_sha256"] = hashlib.sha256(live_bytes).hexdigest()
    store.replace(stale_supervisor_copy, path=tasks / "hop-1-live.json", require_existing=True)
    settled = store.read("hop-1-live", tasks_root=tasks)
    assert settled["data_class"] == task_inputs.PRIVATE_INPUT_DATA_CLASS
    assert emit.record_visibility(settled) == emit.PRIVATE
    assert len(settled["task_inputs"]) == 1
    assert settled["task_inputs"][0]["source_task_id"] == "priv-child"

    downgrade_attempt = dict(settled, data_class="public-code")
    store.replace(downgrade_attempt, path=tasks / "hop-1-live.json", require_existing=True)
    assert store.read("hop-1-live", tasks_root=tasks)["data_class"] == task_inputs.PRIVATE_INPUT_DATA_CLASS

    # Second hop from the settled live-tainted task to opencode is also refused.
    assert cli.main(["stage-result", "hop-1-live", "--run-nonce", live_nonce, "--to", "live-opencode"]) == 2
    assert "task_input_refused: private_source_unsupported" in capsys.readouterr().err

    # Other direction: a public source staged into a public task keeps the target public.
    pub_nonce = "d" * 32
    _write_task(
        tasks, "pub-child", run_nonce=pub_nonce, result_bytes=b"public payload\n",
        extra={"repo": "machinery", "repository": "agentic-machinery/machinery"},
    )
    assert emit.record_visibility(store.read("pub-child", tasks_root=tasks)) == emit.PUBLIC
    _write_task(
        tasks, "pub-live", run_nonce="e" * 32, status="running", agent="codex", provider="codex",
        mode="workspace-write", result_bytes=None,
        extra={"repo": "machinery", "repository": "agentic-machinery/machinery"},
    )
    assert cli.main(["stage-result", "pub-child", "--run-nonce", pub_nonce, "--to", "pub-live"]) == 0
    capsys.readouterr()
    pub_target = store.read("pub-live", tasks_root=tasks)
    assert pub_target.get("data_class") is None
    assert emit.record_visibility(pub_target) == emit.PUBLIC
    assert len(pub_target["task_inputs"]) == 1

    assert cli.main([
        "dispatch", "--agent", "codex", "--model", current_sol(), "--model-reason", "test", "--repo", "machinery",
        "--task-id", "pub-dispatched", "--mode", "read-only", "--prompt", "Inspect public input.",
        "--input-from-task", f"pub-child:{pub_nonce}",
    ]) == 0, capsys.readouterr().err
    assert captured["record"].get("data_class") is None
    assert emit.record_visibility(captured["record"]) == emit.PUBLIC


pytestmark = pytest.mark.usefixtures("configured_roots")

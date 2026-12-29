"""Tests for release-pause coordination, authentication, and takeover resume (#1707)."""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any

import pytest

from lu_machinery import cto_safe_mode
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.dispatcher import checks as dispatch_checks
from lu_machinery.dispatcher import cli as dispatch_cli
from lu_machinery.dispatcher import git as dispatch_git
from lu_machinery.dispatcher import headroom as dispatch_headroom
from lu_machinery.dispatcher import host_admission as dispatch_host_admission
from lu_machinery.dispatcher import queue
from lu_machinery.dispatcher import store as dispatch_store
from lu_machinery.dispatcher import worker as dispatch_worker
from lu_machinery.dispatcher.types import StartRefusal
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.orchestration import dispatch_admission as adm
from lu_machinery.orchestration import release_pause as rp
from tests.helpers.product_tree import configured_roots as configured_roots

CTO_ENV = {"SESSION_SEAT": "cto"}
WORKER_ENV = {"LEARN_UKRAINIAN_DISPATCH_TASK_ID": "worker-rogue"}
HEAD_A = "a" * 40
HEAD_B = "b" * 40
HEAD_C = "c" * 40


def _write_task_record(tasks_dir: Path, task_id: str, **overrides: Any) -> Path:
    tasks_dir.mkdir(parents=True, exist_ok=True)
    record: dict[str, Any] = {
        "schema_version": 2,
        "task_id": task_id,
        "run_nonce": f"nonce-{task_id}",
        "status": "running",
        "mode": "workspace-write",
        "agent": "claude",
        "model": "claude-opus-5-6",
        "effort": "high",
        "claude_account": "a",
        "repo": "machinery",
        "repository": "agentic-machinery/machinery",
        "worktree_branch": f"claude/{task_id}",
        "owned_paths": [f"docs/{task_id}.md"],
        "prompt_file": str(tasks_dir / f"{task_id}.prompt"),
        "worktree_path": str(tasks_dir / "wt" / task_id),
        "started_at": "2026-11-29T23:00:00+00:00",
        "push_state": "unknown",
        "head_sha": None,
        "remote_head_sha": None,
    }
    record.update(overrides)
    path = tasks_dir / f"{task_id}.json"
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return path


def _setup_plane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    tasks_dir = tmp_path / "batch_state" / "tasks"
    fleet_root = tmp_path / "batch_state" / "fleet-comms"
    tasks_dir.mkdir(parents=True, exist_ok=True)
    fleet_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(dispatch_store, "tasks_dir", lambda: tasks_dir)
    monkeypatch.delenv(rp.ENV_SETTLE_SECONDS, raising=False)
    with AuthorityService(root=fleet_root) as svc:
        svc.create_channel("cto")
    return tasks_dir, fleet_root


def _write_handoff_file(tasks_dir: Path, task_id: str, head_sha: str, pr: int) -> tuple[Path, str]:
    artifacts = tasks_dir / f"{task_id}.artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    path = artifacts / "release-pause-handoff.md"
    content = (
        f"handoff:\n  task_id: {task_id}\n  pr: {pr}\n  head: {head_sha}\n"
        "  status: PAUSED_HANDOFF\n"
    ).encode()
    path.write_bytes(content)
    return path, hashlib.sha256(content).hexdigest()


def test_worker_keeps_writing_after_verified_release_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: a worker keeps writing after a verified RELEASE-PAUSE instead of handing off and settling."""
    tasks_dir, fleet_root = _setup_plane(tmp_path, monkeypatch)
    _write_task_record(tasks_dir, "w-alpha")
    _write_task_record(tasks_dir, "w-readonly", mode="read-only")

    # Off by default: send must refuse without --confirm-owner-go.
    with pytest.raises(rp.ReleasePauseError) as missing_go:
        rp.send_pause(
            confirm_owner_go=None,
            tasks_dir=tasks_dir,
            fleet_root=fleet_root,
            environ=CTO_ENV,
        )
    assert missing_go.value.code == "OWNER_GO_REQUIRED"

    # Authorized CTO send writes the pause record in the task store and notifies only live write tasks.
    sent = rp.send_pause(
        confirm_owner_go="OWNER-GO-1129",
        reason="install 0.1.88",
        pause_id="rp-test-01",
        tasks_dir=tasks_dir,
        fleet_root=fleet_root,
        environ=CTO_ENV,
    )
    assert sent["ok"] is True
    assert sent["targets"] == ["w-alpha"]
    assert sent["sent"] == 1
    assert sent["settle_seconds"] == rp.DEFAULT_SETTLE_SECONDS
    assert isinstance(sent["settle_by"], str)
    assert Path(sent["pause_record"]).is_file()
    pause_record = json.loads(Path(sent["pause_record"]).read_text(encoding="utf-8"))
    assert pause_record["settle_by"] == sent["settle_by"]
    assert pause_record["settle_seconds"] == rp.DEFAULT_SETTLE_SECONDS

    # Worker checks its inbox at the step boundary, verifies against the task store, and halts further writes.
    with AuthorityService(root=fleet_root) as svc:
        lease = svc.claim_next_delivery("w-alpha", "w-alpha", resume_owned=True)
        assert lease is not None
        body = svc.read_delivery_body(lease.delivery.delivery_id, worker_id="w-alpha", fence_token=lease.fence_token)
        msg = svc.get_message(lease.delivery.message_id)
        delivery = {"sender": msg.sender, "body": body}

    assert sent["settle_by"] in body
    verified = rp.verify_pause_delivery(delivery, task_id="w-alpha", tasks_dir=tasks_dir)
    assert verified["verified"] is True
    assert verified["pause_id"] == "rp-test-01"
    assert verified["settle_by"] == sent["settle_by"]

    # Hand-off files outside the task's .artifacts directory are refused (F11).
    parsed = rp.parse_release_pause_message(body)
    outside = tmp_path / "outside.md"
    outside.write_text("escape\n", encoding="utf-8")
    with pytest.raises(rp.ReleasePauseError) as escaped:
        rp.record_handoff(
            pause_id=parsed["pause_id"],
            token=parsed["token"],
            task_id="w-alpha",
            branch="claude/w-alpha",
            head_sha=HEAD_A,
            pr_number=401,
            handoff_path=outside,
            handoff_sha256=hashlib.sha256(outside.read_bytes()).hexdigest(),
            tasks_dir=tasks_dir,
        )
    assert escaped.value.code == "HANDOFF_OUTSIDE_ARTIFACTS"

    # Worker commits, pushes, opens draft PR #401, records hand-off inside .artifacts, and settles cleanly.
    handoff_file, handoff_sha = _write_handoff_file(tasks_dir, "w-alpha", HEAD_A, pr=401)
    receipt = rp.record_handoff(
        pause_id=parsed["pause_id"],
        token=parsed["token"],
        task_id="w-alpha",
        branch="claude/w-alpha",
        head_sha=HEAD_A,
        pr_number=401,
        handoff_path=handoff_file,
        handoff_sha256=handoff_sha,
        tasks_dir=tasks_dir,
    )
    assert receipt["ok"] is True

    # Before the worker settles, status still reports it active and not yet handed off.
    pre_settle = rp.pause_status(pause_id="rp-test-01", tasks_dir=tasks_dir)
    assert pre_settle["all_settled"] is False
    assert pre_settle["settle_by"] == sent["settle_by"]
    assert pre_settle["settle_seconds"] == rp.DEFAULT_SETTLE_SECONDS
    assert pre_settle["tasks"][0]["handed_off"] is False
    assert pre_settle["tasks"][0]["not_handed_off_reason"] == "task_still_running"

    # Missing task record must NEVER report all_settled=True (F4).
    (tasks_dir / "w-alpha.json").unlink()
    missing_status = rp.pause_status(pause_id="rp-test-01", tasks_dir=tasks_dir)
    assert missing_status["all_settled"] is False
    assert missing_status["counts"]["unknown"] == 1
    assert missing_status["tasks"][0]["not_handed_off_reason"] == "task_record_missing"

    # Once settled with matching pushed head and worker head, status reports handed_off and all_settled.
    _write_task_record(
        tasks_dir,
        "w-alpha",
        status="done",
        push_state="pushed",
        head_sha=HEAD_A,
        remote_head_sha=HEAD_A,
    )
    post_settle = rp.pause_status(pause_id="rp-test-01", tasks_dir=tasks_dir)
    assert post_settle["all_settled"] is True
    assert post_settle["counts"]["handed_off"] == 1
    assert post_settle["tasks"][0]["handed_off"] is True
    assert post_settle["tasks"][0]["head_matches_handoff"] is True
    assert post_settle["tasks"][0]["handoff_file_verified"] is True
    assert post_settle["tasks"][0]["pr"] == 401


def test_documented_worker_pause_commands_parse_with_the_real_cli() -> None:
    """Defect class: the skill gives a paused worker a command the CLI refuses, so its hand-off is never recorded."""
    text = machinery_path("agents_extensions/shared/skills/full-send/references/delivery.md").read_text(encoding="utf-8")
    values = {
        "$PAUSE_ID": "rp-test-01", "$PAUSE_TOKEN": "token", "$SENDER": "claude-cto", "$PR": "401",
        "$LEARN_UKRAINIAN_DISPATCH_TASK_ID": "w-alpha", "$BRANCH": "codex/alpha", "$HEAD_SHA": HEAD_A,
        "$TERMINAL": "ready", "$PR_STATE": "ready_held", "$HANDOFF_FILE": "/handoff.md", "$HANDOFF_SHA": "b" * 64,
    }
    parsed = {}
    for block in re.findall(r"```bash\n(.*?)```", text, re.DOTALL):
        if "orchestration.release_pause" not in block:
            continue
        words = [values.get(word, word) for word in shlex.split(block.replace("\\\n", " "))]
        assert words[:3] == ["$PY", "-m", "lu_machinery.orchestration.release_pause"]
        arguments = rp.build_parser().parse_args(words[3:])
        parsed[arguments.command] = arguments
    assert set(parsed) == {"verify", "record-handoff"}
    assert parsed["record-handoff"].pr_state == "ready_held"


def test_pause_from_non_cto_sender_is_obeyed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: a RELEASE-PAUSE from a non-CTO sender or an unverified/spoofed/malformed pause record is obeyed."""
    tasks_dir, fleet_root = _setup_plane(tmp_path, monkeypatch)
    _write_task_record(tasks_dir, "w-target")
    _write_task_record(tasks_dir, "w-other")

    # Missing tasks_dir fails closed on send (F4).
    with pytest.raises(rp.ReleasePauseError) as missing_dir:
        rp.send_pause(
            confirm_owner_go="OWNER-GO-1129",
            tasks_dir=tmp_path / "no-such-dir",
            fleet_root=fleet_root,
            environ=CTO_ENV,
        )
    assert missing_dir.value.code == "TASKS_DIR_MISSING"

    # A dispatched worker cannot invoke send at all.
    with pytest.raises(rp.ReleasePauseError) as worker_send:
        rp.send_pause(
            confirm_owner_go="OWNER-GO-1129",
            tasks_dir=tasks_dir,
            fleet_root=fleet_root,
            environ=WORKER_ENV,
            initiator="claude-cto",
        )
    assert worker_send.value.code == "CTO_CALLER_REQUIRED"

    # A live write task with an empty run_nonce fails closed during discovery (F10).
    _write_task_record(tasks_dir, "w-bad-nonce", run_nonce="")
    with pytest.raises(rp.ReleasePauseError) as bad_task_nonce:
        rp.send_pause(
            confirm_owner_go="OWNER-GO-1129",
            tasks_dir=tasks_dir,
            fleet_root=fleet_root,
            environ=CTO_ENV,
        )
    assert bad_task_nonce.value.code == "TASK_RECORD_INVALID"
    (tasks_dir / "w-bad-nonce.json").unlink()

    # Legitimate pause targets only w-target.
    rp.send_pause(
        confirm_owner_go="OWNER-GO-1129",
        pause_id="rp-auth-01",
        task_ids=["w-target"],
        tasks_dir=tasks_dir,
        fleet_root=fleet_root,
        environ=CTO_ENV,
    )
    pause_path = tasks_dir / "release-pauses" / "rp-auth-01" / "pause.json"
    pause_data = json.loads(pause_path.read_text(encoding="utf-8"))
    real_token = pause_data["token"]

    # 1. Non-CTO sender on Fleet Comms is refused immediately even with valid pause_id/token.
    non_cto_delivery = {
        "sender": "w-rogue",
        "body": f"RELEASE-PAUSE pause_id=rp-auth-01 token={real_token} owner_go=OWNER-GO-1129\n",
    }
    with pytest.raises(rp.ReleasePauseError) as non_cto:
        rp.verify_pause_delivery(non_cto_delivery, task_id="w-target", tasks_dir=tasks_dir)
    assert non_cto.value.code == "NON_CTO_SENDER"

    # 2. Spoofed sender='claude-cto' with a fabricated pause record is refused against the task store.
    spoofed_missing = {
        "sender": "claude-cto",
        "body": f"RELEASE-PAUSE pause_id=rp-fake-99 token={'f' * 32} owner_go=OWNER-GO-1129\n",
    }
    with pytest.raises(rp.ReleasePauseError) as no_record:
        rp.verify_pause_delivery(spoofed_missing, task_id="w-target", tasks_dir=tasks_dir)
    assert no_record.value.code == "PAUSE_RECORD_NOT_FOUND"

    # 3. Spoofed sender='claude-cto' with wrong token against a real active pause is refused.
    spoofed_token = {
        "sender": "claude-cto",
        "body": f"RELEASE-PAUSE pause_id=rp-auth-01 token={'0' * 32} owner_go=OWNER-GO-1129\n",
    }
    with pytest.raises(rp.ReleasePauseError) as bad_token:
        rp.verify_pause_delivery(spoofed_token, task_id="w-target", tasks_dir=tasks_dir)
    assert bad_token.value.code == "PAUSE_TOKEN_MISMATCH"

    # 4. Untargeted task and mismatched run_nonce are both refused.
    valid_delivery = {
        "sender": "claude-cto",
        "body": f"RELEASE-PAUSE pause_id=rp-auth-01 token={real_token} owner_go=OWNER-GO-1129\n",
    }
    with pytest.raises(rp.ReleasePauseError) as untargeted:
        rp.verify_pause_delivery(valid_delivery, task_id="w-other", tasks_dir=tasks_dir)
    assert untargeted.value.code == "TASK_NOT_TARGETED"

    with pytest.raises(rp.ReleasePauseError) as bad_nonce:
        rp.verify_pause_delivery(valid_delivery, task_id="w-target", run_nonce="stale-nonce", tasks_dir=tasks_dir)
    assert bad_nonce.value.code == "RUN_NONCE_MISMATCH"

    # 5. Malformed target type inside pause.json fails closed with typed PAUSE_RECORD_INVALID (F10).
    corrupt = dict(pause_data, targets={"w-target": ["not-a-dict"]})
    pause_path.write_text(json.dumps(corrupt) + "\n", encoding="utf-8")
    with pytest.raises(rp.ReleasePauseError) as bad_target:
        rp.pause_status(pause_id="rp-auth-01", tasks_dir=tasks_dir)
    assert bad_target.value.code == "PAUSE_RECORD_INVALID"
    pause_path.write_text(json.dumps(pause_data) + "\n", encoding="utf-8")

    # 6. Closed pause is refused.
    rp.close_pause(pause_id="rp-auth-01", tasks_dir=tasks_dir, environ=CTO_ENV)
    with pytest.raises(rp.ReleasePauseError) as closed:
        rp.verify_pause_delivery(valid_delivery, task_id="w-target", tasks_dir=tasks_dir)
    assert closed.value.code == "PAUSE_NOT_ACTIVE"


_OLD_TASK_RECORD_BOUND = 2 * 1024 * 1024


def _inventory_receipt(task_id: str, *, entries: int) -> dict[str, Any]:
    """A record-only worktree inventory receipt shaped like the one that tripped #1919."""
    return {
        "schema": "worktree-preserved-artifacts.v1",
        "mode": "record_only",
        "task_id": task_id,
        "count": entries,
        "paths": [
            {"path": f".venv/lib/site-packages/pkg/module_{index:06d}.py", "size": 1, "sha256": "0" * 64, "class": "unknown_baseline"}
            for index in range(entries)
        ],
    }


def test_oversized_terminal_record_does_not_block_send(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: terminal record size blocks the pause (a settled record's inventory receipt aborts send)."""
    tasks_dir, fleet_root = _setup_plane(tmp_path, monkeypatch)
    big = _write_task_record(tasks_dir, "w-settled", status="done", preserved_artifacts=_inventory_receipt("w-settled", entries=14000))
    assert big.stat().st_size > _OLD_TASK_RECORD_BOUND

    sent = rp.send_pause(
        confirm_owner_go="OWNER-GO-1919", pause_id="rp-big-01", tasks_dir=tasks_dir, fleet_root=fleet_root, environ=CTO_ENV
    )
    assert sent["ok"] is True
    assert sent["targets"] == []


def test_record_with_unknown_status_still_fails_send_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: terminal record size blocks the pause, 'fixed' by skipping a record whose status was never read."""
    tasks_dir, fleet_root = _setup_plane(tmp_path, monkeypatch)
    _write_task_record(tasks_dir, "w-live")

    # An oversized record cut short inside its inventory receipt: the status after it is never read.
    cut = _write_task_record(tasks_dir, "w-cut", status="done", preserved_artifacts=_inventory_receipt("w-cut", entries=14000))
    cut.write_bytes(cut.read_bytes()[: _OLD_TASK_RECORD_BOUND + 1])
    with pytest.raises(rp.ReleasePauseError) as refused:
        rp.send_pause(
            confirm_owner_go="OWNER-GO-1919", pause_id="rp-unknown-01", tasks_dir=tasks_dir, fleet_root=fleet_root, environ=CTO_ENV
        )
    assert refused.value.code == "TASK_STORE_UNREADABLE"
    assert not (tasks_dir / rp.PAUSE_DIR_NAME / "rp-unknown-01").exists()


def test_live_writer_beside_oversized_terminal_record_is_targeted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: terminal record size blocks the pause, so a live write worker beside it is never paused."""
    tasks_dir, fleet_root = _setup_plane(tmp_path, monkeypatch)
    _write_task_record(tasks_dir, "w-settled", status="done", preserved_artifacts=_inventory_receipt("w-settled", entries=14000))
    _write_task_record(tasks_dir, "w-live")

    sent = rp.send_pause(
        confirm_owner_go="OWNER-GO-1919", pause_id="rp-big-02", tasks_dir=tasks_dir, fleet_root=fleet_root, environ=CTO_ENV
    )
    assert sent["targets"] == ["w-live"]
    assert sent["sent"] == 1

    # The target settles and its record grows past the old bound: status still reads it.
    settled = _write_task_record(tasks_dir, "w-live", status="done", preserved_artifacts=_inventory_receipt("w-live", entries=14000))
    assert settled.stat().st_size > _OLD_TASK_RECORD_BOUND
    report = rp.pause_status(pause_id="rp-big-02", tasks_dir=tasks_dir)
    assert report["tasks"][0]["task_status"] == "done"


def test_resume_starts_takeover_for_task_that_did_not_hand_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: resume starts a takeover for a task that did not hand off, violates terminal, or double-launches."""
    tasks_dir, fleet_root = _setup_plane(tmp_path, monkeypatch)
    _write_task_record(tasks_dir, "w-good-stop")
    _write_task_record(tasks_dir, "w-still-running")
    _write_task_record(tasks_dir, "w-no-handoff")
    _write_task_record(tasks_dir, "w-head-mismatch")
    _write_task_record(tasks_dir, "w-pr-moved")
    _write_task_record(tasks_dir, "w-file-tampered")

    rp.send_pause(
        confirm_owner_go="OWNER-GO-1129",
        pause_id="rp-resume-01",
        tasks_dir=tasks_dir,
        fleet_root=fleet_root,
        environ=CTO_ENV,
    )
    pause_data = json.loads((tasks_dir / "release-pauses" / "rp-resume-01" / "pause.json").read_text(encoding="utf-8"))
    token = pause_data["token"]

    # w-good-stop: full-stop predecessor (terminal='ready'), valid hand-off + settled + pushed head matches.
    h_good, sha_good = _write_handoff_file(tasks_dir, "w-good-stop", HEAD_A, pr=501)
    rp.record_handoff(
        pause_id="rp-resume-01",
        token=token,
        task_id="w-good-stop",
        branch="claude/w-good-stop",
        head_sha=HEAD_A,
        pr_number=501,
        terminal="ready",
        pr_state="draft",
        handoff_path=h_good,
        handoff_sha256=sha_good,
        tasks_dir=tasks_dir,
    )
    _write_task_record(
        tasks_dir, "w-good-stop", status="done", push_state="pushed", head_sha=HEAD_A, remote_head_sha=HEAD_A
    )

    # w-no-handoff: settled & pushed, but no hand-off receipt.
    _write_task_record(
        tasks_dir, "w-no-handoff", status="done", push_state="pushed", head_sha=HEAD_B, remote_head_sha=HEAD_B
    )

    # w-head-mismatch: hand-off recorded HEAD_C, but remote head is HEAD_B.
    h_mis, sha_mis = _write_handoff_file(tasks_dir, "w-head-mismatch", HEAD_C, pr=504)
    rp.record_handoff(
        pause_id="rp-resume-01",
        token=token,
        task_id="w-head-mismatch",
        branch="claude/w-head-mismatch",
        head_sha=HEAD_C,
        pr_number=504,
        handoff_path=h_mis,
        handoff_sha256=sha_mis,
        tasks_dir=tasks_dir,
    )
    _write_task_record(
        tasks_dir, "w-head-mismatch", status="done", push_state="pushed", head_sha=HEAD_C, remote_head_sha=HEAD_B
    )

    # w-pr-moved: task record matches HEAD_B, but live GitHub PR head advanced to HEAD_C (F8).
    h_moved, sha_moved = _write_handoff_file(tasks_dir, "w-pr-moved", HEAD_B, pr=505)
    rp.record_handoff(
        pause_id="rp-resume-01",
        token=token,
        task_id="w-pr-moved",
        branch="claude/w-pr-moved",
        head_sha=HEAD_B,
        pr_number=505,
        handoff_path=h_moved,
        handoff_sha256=sha_moved,
        tasks_dir=tasks_dir,
    )
    _write_task_record(
        tasks_dir, "w-pr-moved", status="done", push_state="pushed", head_sha=HEAD_B, remote_head_sha=HEAD_B
    )

    # w-file-tampered: hand-off file altered after recording (F8).
    h_tamp, sha_tamp = _write_handoff_file(tasks_dir, "w-file-tampered", HEAD_B, pr=506)
    rp.record_handoff(
        pause_id="rp-resume-01",
        token=token,
        task_id="w-file-tampered",
        branch="claude/w-file-tampered",
        head_sha=HEAD_B,
        pr_number=506,
        handoff_path=h_tamp,
        handoff_sha256=sha_tamp,
        tasks_dir=tasks_dir,
    )
    _write_task_record(
        tasks_dir, "w-file-tampered", status="done", push_state="pushed", head_sha=HEAD_B, remote_head_sha=HEAD_B
    )
    h_tamp.write_text("tampered\n", encoding="utf-8")

    live_prs: dict[int, dict[str, Any]] = {
        501: {
            "state": "open",
            "draft": True,
            "base": {"repo": {"full_name": "agentic-machinery/machinery"}},
            "head": {"ref": "claude/w-good-stop", "sha": HEAD_A},
            "labels": [{"name": "hold"}],
            "auto_merge": None,
        },
        505: {
            "state": "open",
            "draft": True,
            "base": {"repo": {"full_name": "agentic-machinery/machinery"}},
            "head": {"ref": "claude/w-pr-moved", "sha": HEAD_C},
            "labels": [],
            "auto_merge": None,
        },
    }
    calls: list[list[str]] = []

    def fake_pr_inspector(_repo: str, number: int) -> dict[str, Any]:
        return live_prs[number]

    def fake_dispatch(argv: list[str]) -> tuple[int, str, str]:
        calls.append(argv)
        tid = argv[argv.index("--task-id") + 1]
        expected = argv[argv.index("--expected-head") + 1]
        nonce = f"nonce-{tid}"
        _write_task_record(
            tasks_dir,
            tid,
            run_nonce=nonce,
            status="running",
            worktree_start_sha=expected,
            worktree_base_sha=expected,
        )
        return 0, f"{tid}\n{nonce}\n", ""

    # Duplicate --task-id is refused (F9).
    with pytest.raises(rp.ReleasePauseError) as dup:
        rp.resume_pause(
            pause_id="rp-resume-01",
            task_ids=["w-good-stop", "w-good-stop"],
            tasks_dir=tasks_dir,
            python_executable="/fake/python",
            environ=CTO_ENV,
            dispatch_runner=fake_dispatch,
            pr_inspector=fake_pr_inspector,
        )
    assert dup.value.code == "DUPLICATE_TARGET"

    # Explicit resume of a task that did not hand off fails closed and dispatches nothing.
    with pytest.raises(rp.ReleasePauseError) as refused:
        rp.resume_pause(
            pause_id="rp-resume-01",
            task_ids=["w-still-running"],
            tasks_dir=tasks_dir,
            python_executable="/fake/python",
            environ=CTO_ENV,
            dispatch_runner=fake_dispatch,
            pr_inspector=fake_pr_inspector,
        )
    assert refused.value.code == "HANDOFF_INCOMPLETE"
    assert calls == []

    # Resuming dispatches ONLY w-good-stop with --branch only (no --pinned-head, FD-2) and full-stop preservation (F7).
    resumed = rp.resume_pause(
        pause_id="rp-resume-01",
        tasks_dir=tasks_dir,
        python_executable="/fake/python",
        environ=CTO_ENV,
        dispatch_runner=fake_dispatch,
        pr_inspector=fake_pr_inspector,
    )
    assert len(calls) == 1
    assert len(resumed["dispatched"]) == 1
    assert resumed["dispatched"][0]["source_task_id"] == "w-good-stop"
    assert resumed["dispatched"][0]["state"] == "dispatched"
    assert calls[0][calls[0].index("--branch") + 1] == "claude/w-good-stop"
    assert calls[0][calls[0].index("--expected-head") + 1] == HEAD_A
    assert calls[0][calls[0].index("--claude-account") + 1] == "a"
    assert "--codex-account" not in calls[0]
    assert "--pinned-head" not in calls[0]
    prompt_text = Path(resumed["dispatched"][0]["prompt_file"]).read_text(encoding="utf-8")
    assert "takeover #501 then full-stop" in prompt_text
    assert "keep the `hold` label" in prompt_text
    assert HEAD_A in prompt_text

    skipped_by_id = {item["task_id"]: item["reason"] for item in resumed["skipped"]}
    assert skipped_by_id == {
        "w-still-running": "task_still_running",
        "w-no-handoff": "handoff_missing",
        "w-head-mismatch": "head_mismatch",
        "w-pr-moved": "pr_head_mismatch",
        "w-file-tampered": "handoff_file_changed",
    }

    # Simulated crash after pre-launch reservation: running reserved task reconciles instead of double-launching (F9).
    res_file = tasks_dir / "release-pauses" / "rp-resume-01" / "resumes" / "w-good-stop.json"
    saved = json.loads(res_file.read_text(encoding="utf-8"))
    saved["state"] = "reserved"
    res_file.write_text(json.dumps(saved) + "\n", encoding="utf-8")
    _write_task_record(
        tasks_dir,
        saved["takeover_task_id"],
        status="running",
        worktree_start_sha=HEAD_A,
        worktree_base_sha=HEAD_A,
    )
    reconciled = rp.resume_pause(
        pause_id="rp-resume-01",
        tasks_dir=tasks_dir,
        python_executable="/fake/python",
        environ=CTO_ENV,
        dispatch_runner=fake_dispatch,
        pr_inspector=fake_pr_inspector,
    )
    assert len(calls) == 1
    assert reconciled["dispatched"] == []
    assert {item["task_id"]: item["reason"] for item in reconciled["skipped"]}["w-good-stop"] == "already_resumed"
    assert json.loads(res_file.read_text(encoding="utf-8"))["state"] == "dispatched"

    # Ambiguous LaunchRefused (launch_mode='scope', FD-4), any set NEVER_STARTED_LAUNCH_FIELDS value,
    # non-StartRefusal reason, or non-refusal terminal status must NEVER relaunch automatically.
    non_retry_cases: list[tuple[str, dict[str, Any]]] = [
        ("launch_mode_scope", {"status": "failed", "never_started_reason": StartRefusal.PLACEMENT.value, "launch_mode": "scope"}),
        ("pid_set", {"status": "failed", "never_started_reason": StartRefusal.PLACEMENT.value, "pid": 4242}),
        ("process_start_set", {"status": "failed", "never_started_reason": StartRefusal.PLACEMENT.value, "process_start": 1700000000}),
        ("provider_pgid_set", {"status": "failed", "never_started_reason": StartRefusal.PLACEMENT.value, "provider_pgid": 4242}),
        ("launch_unit_set", {"status": "failed", "never_started_reason": StartRefusal.PLACEMENT.value, "launch_unit": "lu-dispatch-x.scope"}),
        ("launch_cgroup_set", {"status": "failed", "never_started_reason": StartRefusal.PLACEMENT.value, "launch_cgroup": "/user.slice/x.scope"}),
        ("unknown_reason", {"status": "failed", "never_started_reason": "unknown_not_start_refusal"}),
        ("non_refusal_status", {"status": "crashed", "never_started_reason": StartRefusal.CAPACITY.value}),
    ]
    saved_ambig = json.loads(res_file.read_text(encoding="utf-8"))
    ambig_takeover_id = saved_ambig["takeover_task_id"]
    for label, overrides in non_retry_cases:
        saved_ambig["state"] = "reserved"
        res_file.write_text(json.dumps(saved_ambig) + "\n", encoding="utf-8")
        _write_task_record(tasks_dir, ambig_takeover_id, **overrides)
        before_calls = len(calls)
        with pytest.raises(rp.ReleasePauseError, match="RESUME_DISPATCH_FAILED") as blocked:
            rp.resume_pause(
                pause_id="rp-resume-01",
                tasks_dir=tasks_dir,
                python_executable="/fake/python",
                environ=CTO_ENV,
                dispatch_runner=fake_dispatch,
                pr_inspector=fake_pr_inspector,
            )
        assert blocked.value.code == "RESUME_DISPATCH_FAILED", label
        assert blocked.value.details["failed"][0]["error"] == "reserved_takeover_failed_needs_reconciliation", label
        assert len(calls) == before_calls, label
        assert json.loads(res_file.read_text(encoding="utf-8"))["state"] == "reserved", label

    # Verified pre-launch refusals (known StartRefusal, failed/rate_limited, all NEVER_STARTED_LAUNCH_FIELDS None)
    # retry cleanly with a fresh takeover_task_id (FD-1 / FD-4).
    for refusal_reason in (StartRefusal.CAPACITY.value, StartRefusal.SETUP.value):
        saved_refused = json.loads(res_file.read_text(encoding="utf-8"))
        old_takeover_id = saved_refused["takeover_task_id"]
        saved_refused["state"] = "reserved"
        res_file.write_text(json.dumps(saved_refused) + "\n", encoding="utf-8")
        _write_task_record(tasks_dir, old_takeover_id, status="failed", never_started_reason=refusal_reason)
        before_calls = len(calls)
        retried = rp.resume_pause(
            pause_id="rp-resume-01",
            tasks_dir=tasks_dir,
            python_executable="/fake/python",
            environ=CTO_ENV,
            dispatch_runner=fake_dispatch,
            pr_inspector=fake_pr_inspector,
        )
        assert len(calls) == before_calls + 1
        assert len(retried["dispatched"]) == 1
        assert retried["dispatched"][0]["takeover_task_id"] != old_takeover_id
        assert json.loads(res_file.read_text(encoding="utf-8"))["state"] == "dispatched"

    # Post-dispatch start SHA drift fails closed and marks receipt start_sha_mismatch (FD-2).
    saved_drift = json.loads(res_file.read_text(encoding="utf-8"))
    saved_drift["state"] = "reserved"
    res_file.write_text(json.dumps(saved_drift) + "\n", encoding="utf-8")
    _write_task_record(
        tasks_dir,
        saved_drift["takeover_task_id"],
        status="failed",
        never_started_reason=StartRefusal.CAPACITY.value,
    )

    drift_cancels: list[list[str]] = []

    def drift_dispatch(argv: list[str]) -> tuple[int, str, str]:
        if "cancel" in argv:
            drift_cancels.append(argv)
            return 0, json.dumps({"status": "cancelled"}), ""
        tid = argv[argv.index("--task-id") + 1]
        nonce = f"nonce-{tid}"
        _write_task_record(tasks_dir, tid, run_nonce=nonce, status="running", worktree_start_sha=HEAD_C)
        return 0, f"{tid}\n{nonce}\n", ""

    with pytest.raises(rp.ReleasePauseError) as drifted:
        rp.resume_pause(
            pause_id="rp-resume-01",
            tasks_dir=tasks_dir,
            python_executable="/fake/python",
            environ=CTO_ENV,
            dispatch_runner=drift_dispatch,
            pr_inspector=fake_pr_inspector,
        )
    assert drifted.value.code == "RESUME_DISPATCH_FAILED"
    assert drifted.value.details["failed"][0]["error"] == "takeover_start_sha_mismatch"
    assert drifted.value.details["failed"][0]["cancel_attempted"] is True
    assert drifted.value.details["failed"][0]["cancel_returncode"] == 0
    assert len(drift_cancels) == 1
    assert drift_cancels[0][drift_cancels[0].index("cancel") + 1] == drifted.value.details["failed"][0]["takeover_task_id"]
    assert json.loads(res_file.read_text(encoding="utf-8"))["state"] == "start_sha_mismatch"


def _run_git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout.strip()


def _setup_hermetic_dispatch_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tasks_dir: Path,
    *,
    branch: str,
) -> tuple[Path, Path, str]:
    """Create a hermetic local git repo + bare remote and configure dispatcher seams under tmp_path."""
    remote = tmp_path / "remote.git"
    repo = tmp_path / "machinery"
    remote.mkdir(parents=True, exist_ok=True)
    repo.mkdir(parents=True, exist_ok=True)
    _run_git(remote, "init", "--bare", "-b", "main")
    _run_git(repo, "init", "-b", "main")
    _run_git(repo, "config", "user.email", "test@example.invalid")
    _run_git(repo, "config", "user.name", "Test User")
    _run_git(repo, "remote", "add", "origin", str(remote))
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    _run_git(repo, "add", "README.md")
    _run_git(repo, "commit", "-m", "initial")
    _run_git(remote, "fetch", str(repo), "main:refs/heads/main")
    _run_git(repo, "fetch", "origin")

    _run_git(repo, "checkout", "-b", branch)
    docs_dir = repo / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    (docs_dir / "target.md").write_text("paused work\n", encoding="utf-8")
    _run_git(repo, "add", "docs/target.md")
    _run_git(repo, "commit", "-m", "paused commit")
    head1 = _run_git(repo, "rev-parse", "HEAD")
    _run_git(remote, "fetch", str(repo), f"{branch}:refs/heads/{branch}")
    _run_git(repo, "fetch", "origin")
    _run_git(repo, "checkout", "main")

    fleet_repos = tmp_path / "fleet_repos.yaml"
    fleet_repos.write_text(
        json.dumps(
            {
                "repos": {
                    "machinery": {
                        "default": True,
                        "local_name": "machinery",
                        "github": str(remote),
                        "transport": "file",
                        "role": "public-monorepo",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks_dir))
    monkeypatch.setenv("LU_REPOS_ROOT", str(tmp_path))
    monkeypatch.setenv("LU_TEST_DISPATCH_HEALTHY_HOST", "1")
    monkeypatch.setenv("LU_CLAUDE_ACCOUNTS_FILE", str(tmp_path / "absent-claude-accounts.json"))
    monkeypatch.setenv("LU_CODEX_ACCOUNTS_FILE", str(tmp_path / "absent-codex-accounts.json"))
    monkeypatch.setenv("LU_MODEL_PAUSE_FILE", str(tmp_path / "absent-model-pause.json"))
    for key in (
        "LEARN_UKRAINIAN_DISPATCH_TASK_ID",
        "LU_WRITE_BOUNDARY_BROKER",
        "SESSION_SEAT",
        "SESSION_EPIC",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "TRACEPARENT",
        "TRACESTATE",
    ):
        monkeypatch.delenv(key, raising=False)

    monkeypatch.setattr(dispatch_git, "_fleet_repos_path", lambda: fleet_repos)
    monkeypatch.setattr(
        dispatch_git,
        "resolve_repo",
        lambda _key=None: (
            repo.resolve(),
            {
                "key": "machinery",
                "default": True,
                "local_name": "machinery",
                "github": str(remote),
                "transport": "file",
                "role": "public-monorepo",
            },
        ),
    )
    monkeypatch.setattr(cto_safe_mode, "read_state", lambda *_a, **_k: None)
    monkeypatch.setattr(dispatch_headroom, "check_plan", lambda *_a, **_k: None)
    monkeypatch.setattr(dispatch_headroom, "check_runtime", lambda *_a, **_k: None)
    monkeypatch.setattr(dispatch_host_admission, "check_credit", lambda *_a, **_k: None)
    monkeypatch.setattr(dispatch_checks, "check_model_admission", lambda *_a, **_k: None)
    monkeypatch.setattr(dispatch_checks, "check_bounded_advisory", lambda *_a, **_k: {})
    monkeypatch.setattr(dispatch_checks, "check_advisory_role", lambda *_a, **_k: {})
    return repo, remote, head1


def test_resume_start_unproven(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: resume records 'dispatched' when the takeover record is unreadable, missing, or lacks a start SHA."""
    tasks_dir, fleet_root = _setup_plane(tmp_path, monkeypatch)
    _write_task_record(tasks_dir, "w-unproven")
    rp.send_pause(
        confirm_owner_go="OWNER-GO-1130",
        pause_id="rp-unproven-01",
        tasks_dir=tasks_dir,
        fleet_root=fleet_root,
        environ=CTO_ENV,
    )
    pause_data = json.loads((tasks_dir / "release-pauses" / "rp-unproven-01" / "pause.json").read_text(encoding="utf-8"))
    token = pause_data["token"]
    h_file, h_sha = _write_handoff_file(tasks_dir, "w-unproven", HEAD_A, pr=601)
    rp.record_handoff(
        pause_id="rp-unproven-01",
        token=token,
        task_id="w-unproven",
        branch="claude/w-unproven",
        head_sha=HEAD_A,
        pr_number=601,
        handoff_path=h_file,
        handoff_sha256=h_sha,
        tasks_dir=tasks_dir,
    )
    _write_task_record(
        tasks_dir, "w-unproven", status="done", push_state="pushed", head_sha=HEAD_A, remote_head_sha=HEAD_A
    )
    live_pr = {
        "state": "open",
        "draft": True,
        "base": {"repo": {"full_name": "agentic-machinery/machinery"}},
        "head": {"ref": "claude/w-unproven", "sha": HEAD_A},
        "labels": [],
        "auto_merge": None,
    }
    res_file = tasks_dir / "release-pauses" / "rp-unproven-01" / "resumes" / "w-unproven.json"

    for case in ("missing_record", "unreadable_record", "missing_start_sha"):
        if res_file.exists():
            res_file.unlink()
        cancel_calls: list[list[str]] = []

        def _runner(argv: list[str], *, _case: str = case, _cancels: list[list[str]] = cancel_calls) -> tuple[int, str, str]:
            if "cancel" in argv:
                _cancels.append(argv)
                return 0, json.dumps({"status": "cancelled"}), ""
            tid = argv[argv.index("--task-id") + 1]
            nonce = f"nonce-{tid}"
            if _case == "unreadable_record":
                (tasks_dir / f"{tid}.json").write_text("{not valid json", encoding="utf-8")
            elif _case == "missing_start_sha":
                _write_task_record(tasks_dir, tid, run_nonce=nonce, status="running")
            return 0, f"{tid}\n{nonce}\n", ""

        with pytest.raises(rp.ReleasePauseError) as err:
            rp.resume_pause(
                pause_id="rp-unproven-01",
                tasks_dir=tasks_dir,
                python_executable="/fake/python",
                environ=CTO_ENV,
                dispatch_runner=_runner,
                pr_inspector=lambda _repo, _pr: live_pr,
            )
        assert err.value.code == "RESUME_DISPATCH_FAILED", case
        assert err.value.details["failed"][0]["error"] == "takeover_start_unproven", case
        receipt = json.loads(res_file.read_text(encoding="utf-8"))
        assert receipt["state"] == "start_unproven", case
        assert receipt["state"] != "dispatched", case
        assert len(cancel_calls) == 1, case
        assert cancel_calls[0][cancel_calls[0].index("cancel") + 1] == receipt["takeover_task_id"], case

    # Sibling: reconciling an interrupted 'reserved' receipt against a running record without start SHA must not promote.
    saved = json.loads(res_file.read_text(encoding="utf-8"))
    saved["state"] = "reserved"
    res_file.write_text(json.dumps(saved) + "\n", encoding="utf-8")
    _write_task_record(tasks_dir, saved["takeover_task_id"], status="running")
    with pytest.raises(rp.ReleasePauseError) as recon_err:
        rp.resume_pause(
            pause_id="rp-unproven-01",
            tasks_dir=tasks_dir,
            python_executable="/fake/python",
            environ=CTO_ENV,
            dispatch_runner=lambda _argv: pytest.fail("must not relaunch reserved record with unproven start SHA"),
            pr_inspector=lambda _repo, _pr: live_pr,
        )
    assert recon_err.value.code == "RESUME_DISPATCH_FAILED"
    assert recon_err.value.details["failed"][0]["error"] == "reserved_takeover_start_unproven_needs_reconciliation"
    assert json.loads(res_file.read_text(encoding="utf-8"))["state"] != "dispatched"


def test_resume_wrong_head_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured_roots: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect class: remote branch moves between PR inspect and dispatch, yet takeover spawns a worker on the wrong head."""
    del configured_roots
    tasks_dir, fleet_root = _setup_plane(tmp_path, monkeypatch)
    branch = "claude/w-moved"
    repo, remote, head1 = _setup_dispatch_env = _setup_hermetic_dispatch_env(
        tmp_path, monkeypatch, tasks_dir, branch=branch
    )
    _write_task_record(
        tasks_dir,
        "w-moved",
        repo="machinery",
        repository=str(remote),
        worktree_branch=branch,
        owned_paths=["docs/target.md"],
    )
    rp.send_pause(
        confirm_owner_go="OWNER-GO-1130",
        pause_id="rp-moved-01",
        tasks_dir=tasks_dir,
        fleet_root=fleet_root,
        environ=CTO_ENV,
    )
    pause_data = json.loads((tasks_dir / "release-pauses" / "rp-moved-01" / "pause.json").read_text(encoding="utf-8"))
    token = pause_data["token"]
    h_file, h_sha = _write_handoff_file(tasks_dir, "w-moved", head1, pr=602)
    rp.record_handoff(
        pause_id="rp-moved-01",
        token=token,
        task_id="w-moved",
        branch=branch,
        head_sha=head1,
        pr_number=602,
        handoff_path=h_file,
        handoff_sha256=h_sha,
        tasks_dir=tasks_dir,
    )
    _write_task_record(
        tasks_dir,
        "w-moved",
        repo="machinery",
        repository=str(remote),
        worktree_branch=branch,
        owned_paths=["docs/target.md"],
        status="done",
        push_state="pushed",
        head_sha=head1,
        remote_head_sha=head1,
    )

    # Advance the remote branch AFTER hand-off / PR inspect (simulating remote drift between inspect and dispatch).
    _run_git(repo, "checkout", branch)
    (repo / "docs" / "target.md").write_text("remote drifted\n", encoding="utf-8")
    _run_git(repo, "add", "docs/target.md")
    _run_git(repo, "commit", "-m", "remote drift")
    head2 = _run_git(repo, "rev-parse", "HEAD")
    assert head2 != head1
    _run_git(remote, "fetch", str(repo), f"{branch}:refs/heads/{branch}")
    _run_git(repo, "checkout", "main")

    spawned: list[str] = []
    worktrees_created: list[str] = []
    monkeypatch.setattr(dispatch_worker, "start", lambda *_a, **_k: spawned.append("started"))
    monkeypatch.setattr(dispatch_git, "create_worktree", lambda *_a, **_k: worktrees_created.append("created"))

    seen_argvs: list[list[str]] = []

    def real_cli_runner(argv: list[str]) -> tuple[int, str, str]:
        seen_argvs.append(argv)
        monkeypatch.setenv("SESSION_SEAT", "cto")
        cli_args = argv[argv.index("lu_machinery.dispatch") + 1 :]
        rc = dispatch_cli.main(cli_args)
        captured = capsys.readouterr()
        return rc, captured.out, captured.err

    live_pr = {
        "state": "open",
        "draft": True,
        "base": {"repo": {"full_name": str(remote)}},
        "head": {"ref": branch, "sha": head1},
        "labels": [],
        "auto_merge": None,
    }

    with pytest.raises(rp.ReleasePauseError) as err:
        rp.resume_pause(
            pause_id="rp-moved-01",
            tasks_dir=tasks_dir,
            python_executable="/fake/python",
            environ=CTO_ENV,
            dispatch_runner=real_cli_runner,
            pr_inspector=lambda _repo, _pr: live_pr,
        )
    assert err.value.code == "RESUME_DISPATCH_FAILED"
    assert len(seen_argvs) == 1
    assert "--expected-head" in seen_argvs[0]
    assert seen_argvs[0][seen_argvs[0].index("--expected-head") + 1] == head1
    assert err.value.details["failed"][0]["returncode"] == 2
    assert "expected_head_mismatch" in err.value.details["failed"][0]["stderr"]
    assert spawned == []
    assert worktrees_created == []
    res_file = tasks_dir / "release-pauses" / "rp-moved-01" / "resumes" / "w-moved.json"
    assert json.loads(res_file.read_text(encoding="utf-8"))["state"] == "reserved"


@pytest.mark.parametrize(
    "start_path",
    ["cli_dispatch", "review_dispatch", "orchestrator_child", "takeover_allowed", "takeover_full"],
)
def test_admission_during_pause(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    configured_roots: Any,
    capsys: pytest.CaptureFixture[str],
    start_path: str,
) -> None:
    """New work starts during a pause, or a reserved takeover waits for an earlier start or a free slot."""
    del configured_roots
    tasks_dir, fleet_root = _setup_plane(tmp_path, monkeypatch)
    branch = "claude/w-paused"
    _repo, remote, head1 = _setup_hermetic_dispatch_env(tmp_path, monkeypatch, tasks_dir, branch=branch)
    _write_task_record(
        tasks_dir,
        "w-paused",
        repo="machinery",
        repository=str(remote),
        worktree_branch=branch,
        owned_paths=["docs/target.md"],
    )
    rp.send_pause(
        confirm_owner_go="OWNER-GO-1130",
        pause_id="rp-admit-01",
        tasks_dir=tasks_dir,
        fleet_root=fleet_root,
        environ=CTO_ENV,
    )
    pause_data = json.loads((tasks_dir / "release-pauses" / "rp-admit-01" / "pause.json").read_text(encoding="utf-8"))
    token = pause_data["token"]
    h_file, h_sha = _write_handoff_file(tasks_dir, "w-paused", head1, pr=603)
    rp.record_handoff(
        pause_id="rp-admit-01",
        token=token,
        task_id="w-paused",
        branch=branch,
        head_sha=head1,
        pr_number=603,
        handoff_path=h_file,
        handoff_sha256=h_sha,
        tasks_dir=tasks_dir,
    )
    _write_task_record(
        tasks_dir,
        "w-paused",
        repo="machinery",
        repository=str(remote),
        worktree_branch=branch,
        owned_paths=["docs/target.md"],
        status="done",
        push_state="pushed",
        head_sha=head1,
        remote_head_sha=head1,
    )

    spawned: list[dict[str, Any]] = []
    monkeypatch.setattr(dispatch_git, "create_worktree", lambda *_a, **_k: None)

    def _fake_worker_start(spec: Any, record: dict[str, Any], *_a: Any, **_k: Any) -> None:
        spawned.append(dict(record))
        saved = {**record, "status": "running", "pid": 999999}
        (tasks_dir / f"{spec.task_id}.json").write_text(json.dumps(saved) + "\n", encoding="utf-8")

    monkeypatch.setattr(dispatch_worker, "start", _fake_worker_start)
    monkeypatch.setattr(dispatch_store, "capture_task_start_remote_refs", lambda _rec: None)

    if start_path == "cli_dispatch":
        monkeypatch.setenv("SESSION_SEAT", "cto")
        rc = dispatch_cli.main(
            [
                "dispatch",
                "--agent",
                "claude",
                "--model",
                "claude-opus-5-6",
                "--mode",
                "workspace-write",
                "--repo",
                "machinery",
                "--prompt",
                "new unrelated feature",
                "--force-admission",
                "attempt override during pause",
            ]
        )
        err = capsys.readouterr().err
        assert rc == 3
        assert "release_pause_active" in err
        assert spawned == []
        eval_decision = adm.evaluate("workspace-write", tasks_dir)
        assert eval_decision.admitted is False
        assert eval_decision.release_pause_refused is True
        assert dispatch_host_admission.allows(eval_decision, "attempt override during pause") is False
        return

    if start_path == "review_dispatch":
        rc = dispatch_cli.main(
            [
                "dispatch",
                "--agent",
                "codex",
                "--model",
                "gpt-6.2-sol",
                "--mode",
                "read-only",
                "--repo",
                "machinery",
                "--pr",
                "603",
                "--branch",
                branch,
                "--review-profile",
                "code",
                "--review-author-model",
                "gemini-4-neon-high",
                "--risk",
                "high",
                "--review-mode",
                "cross_family",
                "--require-review-verdict",
                "--prompt",
                "review change",
            ]
        )
        err = capsys.readouterr().err
        assert rc == 3
        assert "release_pause_active" in err
        assert spawned == []
        eval_decision = adm.evaluate("read-only", tasks_dir)
        assert eval_decision.admitted is False
        assert eval_decision.release_pause_refused is True
        assert dispatch_host_admission.allows(eval_decision, "attempt override during pause") is False
        return

    if start_path == "orchestrator_child":
        _write_task_record(
            tasks_dir,
            "turn-orch-1",
            status="running",
            mode="workspace-write",
            orchestrator={"stream": "epic:1707"},
        )
        monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "turn-orch-1")
        rc = dispatch_cli.main(
            [
                "dispatch",
                "--agent",
                "claude",
                "--model",
                "claude-opus-5-6",
                "--mode",
                "workspace-write",
                "--repo",
                "machinery",
                "--prompt",
                "orchestrator child work",
            ]
        )
        err = capsys.readouterr().err
        assert rc == 3
        assert "release_pause_active" in err
        assert spawned == []
        return

    # A reserved takeover may pass the owner waiting on main, but cannot take a slot that isn't free.
    from tests.dispatcher.test_queued_start import park_owner_on_main

    park_owner_on_main(tasks_dir, monkeypatch)
    live_pr = {
        "state": "open",
        "draft": True,
        "base": {"repo": {"full_name": str(remote)}},
        "head": {"ref": branch, "sha": head1},
        "labels": [],
        "auto_merge": None,
    }

    def real_cli_runner(argv: list[str]) -> tuple[int, str, str]:
        monkeypatch.setenv("SESSION_SEAT", "cto")
        cli_args = argv[argv.index("lu_machinery.dispatch") + 1 :]
        rc = dispatch_cli.main(cli_args, initialize_process=True)
        captured = capsys.readouterr()
        if start_path == "takeover_allowed":
            assert rc == 0, captured.err
        else:
            assert rc == 3 and not captured.out, captured.err
        return rc, captured.out, captured.err

    def resume():
        return rp.resume_pause(
            pause_id="rp-admit-01",
            tasks_dir=tasks_dir,
            python_executable="/fake/python",
            environ=CTO_ENV,
            dispatch_runner=real_cli_runner,
            pr_inspector=lambda _repo, _pr: live_pr,
        )

    if start_path == "takeover_full":
        monkeypatch.setenv("DISPATCH_MAX_LIVE_WRITE_WORKERS", "0")
        with pytest.raises(rp.ReleasePauseError) as refused:
            resume()
        assert refused.value.details["failed"][0]["returncode"] == 3
        assert [ticket["task_id"] for ticket in queue.tickets()] == ["owner"]
        assert spawned == []
        return

    resumed = resume()
    assert resumed["ok"] is True
    assert len(resumed["dispatched"]) == 1
    assert resumed["dispatched"][0]["state"] == "dispatched"
    assert resumed["dispatched"][0]["observed_start_sha"] == head1
    assert len(spawned) == 1
    assert spawned[0]["worktree_start_sha"] == head1

    # Closing the pause restores normal admission.
    rp.close_pause(pause_id="rp-admit-01", tasks_dir=tasks_dir, environ=CTO_ENV)
    after_close = adm.evaluate("workspace-write", tasks_dir)
    assert after_close.release_pause_refused is False
    assert after_close.admitted is True


def test_force_admission_refused_during_release_pause_in_host_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured_roots: Any, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: --force-admission overrides release_pause_refused in host_admission, emitting a warning or hold."""
    del configured_roots
    tasks_dir, fleet_root = _setup_plane(tmp_path, monkeypatch)
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks_dir))
    monkeypatch.setenv("LU_TEST_DISPATCH_HEALTHY_HOST", "1")
    monkeypatch.setattr(dispatch_host_admission, "tasks_dir", lambda: tasks_dir)

    prior = {m: dispatch_host_admission.evaluate(m, sweep=False, disk_guard=False) for m in ("workspace-write", "read-only")}
    rp.send_pause(confirm_owner_go="OWNER-GO-1130", pause_id="rp-force-01", tasks_dir=tasks_dir, fleet_root=fleet_root, environ=CTO_ENV)
    monkeypatch.setattr(dispatch_store, "_write", lambda *_a, **_kw: pytest.fail("must not publish a transient hold"))

    for mode in ("workspace-write", "read-only"):
        decision = dispatch_host_admission.evaluate(mode, sweep=False, disk_guard=False)
        assert decision.admitted is False and decision.release_pause_refused is True
        assert dispatch_host_admission.allows(decision, "attempt override during pause") is False
        with pytest.raises(dispatch_host_admission.Refused) as rep_err:
            dispatch_host_admission.report(decision, force_reason="attempt override during pause")
        assert rep_err.value.code == 3
        assert "release_pause_active" in str(rep_err.value)
        assert "--force-admission cannot override a release pause." in str(rep_err.value)
        assert rep_err.value.admission_record is not None
        assert rep_err.value.admission_record["forced"] is False
        assert rep_err.value.admission_record["release_pause_refused"] is True
        assert capsys.readouterr().err == ""

        with (
            pytest.raises(dispatch_host_admission.Refused) as res_err,
            dispatch_host_admission.reserve(
                f"race-{mode}", mode, prior[mode], agent="claude",
                disk_guard=lambda: False, force_reason="attempt override during pause",
            ),
        ):
            pytest.fail("reserve must refuse when a release pause opens before the lock")
        assert res_err.value.code == 3
        assert "--force-admission cannot override a release pause." in str(res_err.value)
        assert capsys.readouterr().err == ""
        assert not (tasks_dir / f"race-{mode}.json").exists()

    (tasks_dir / "release-pauses" / "rp-force-01" / "pause.json").write_text("{", encoding="utf-8")
    unreadable = dispatch_host_admission.evaluate("workspace-write", sweep=False, disk_guard=False)
    assert unreadable.admitted is False and unreadable.release_pause_refused is True
    assert dispatch_host_admission.allows(unreadable, "attempt override") is False
    with pytest.raises(dispatch_host_admission.Refused, match=r"--force-admission cannot override a release pause\."):
        dispatch_host_admission.report(unreadable, force_reason="attempt override")
    assert capsys.readouterr().err == ""


def test_takeover_account_falls_back_to_the_callers_ambient_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: takeover account falls back to the caller's ambient account."""
    tasks_dir, fleet_root = _setup_plane(tmp_path, monkeypatch)
    caller_claude = tmp_path / "caller-claude"
    caller_codex = tmp_path / "caller-codex"
    caller_claude.mkdir()
    caller_codex.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(caller_claude))
    monkeypatch.setenv("CODEX_HOME", str(caller_codex))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "caller-claude-key")
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "caller-codex-token")

    _write_task_record(
        tasks_dir, "w-claude", claude_account="b", worktree_branch="claude/w-claude", repo="machinery"
    )
    _write_task_record(
        tasks_dir,
        "w-codex",
        agent="codex",
        model="gpt-6.2-sol",
        claude_account=None,
        codex_account="b-sub",
        worktree_branch="codex/w-codex",
        repo="machinery",
    )
    _write_task_record(
        tasks_dir,
        "w-bare",
        claude_account=None,
        worktree_branch="claude/w-bare",
        repo="machinery",
    )
    _write_task_record(
        tasks_dir,
        "w-bad",
        claude_account="not-an-account",
        worktree_branch="claude/w-bad",
        repo="machinery",
    )
    rp.send_pause(
        confirm_owner_go="OWNER-GO-2066",
        pause_id="rp-account-01",
        tasks_dir=tasks_dir,
        fleet_root=fleet_root,
        environ=CTO_ENV,
    )
    pause_path = tasks_dir / "release-pauses" / "rp-account-01" / "pause.json"
    pause_data = json.loads(pause_path.read_text(encoding="utf-8"))
    token = pause_data["token"]
    assert pause_data["targets"]["w-claude"]["claude_account"] == "b"
    assert pause_data["targets"]["w-codex"]["codex_account"] == "b-sub"
    assert pause_data["targets"]["w-bare"]["claude_account"] is None

    live_prs: dict[int, dict[str, Any]] = {}

    def handoff(task_id: str, pr: int, *, account: dict[str, Any]) -> None:
        branch = f"{'codex' if task_id == 'w-codex' else 'claude'}/{task_id}"
        path, digest = _write_handoff_file(tasks_dir, task_id, HEAD_A, pr=pr)
        rp.record_handoff(
            pause_id="rp-account-01",
            token=token,
            task_id=task_id,
            branch=branch,
            head_sha=HEAD_A,
            pr_number=pr,
            handoff_path=path,
            handoff_sha256=digest,
            tasks_dir=tasks_dir,
        )
        _write_task_record(
            tasks_dir,
            task_id,
            status="done",
            push_state="pushed",
            head_sha=HEAD_A,
            remote_head_sha=HEAD_A,
            worktree_branch=branch,
            repo="machinery",
            **account,
        )
        live_prs[pr] = {
            "state": "open",
            "draft": True,
            "base": {"repo": {"full_name": "agentic-machinery/machinery"}},
            "head": {"ref": branch, "sha": HEAD_A},
            "labels": [],
            "auto_merge": None,
        }

    handoff("w-claude", 701, account={"agent": "claude", "claude_account": "b"})
    handoff(
        "w-codex",
        702,
        account={"agent": "codex", "model": "gpt-6.2-sol", "claude_account": None, "codex_account": "b-sub"},
    )
    handoff("w-bare", 703, account={"agent": "claude", "claude_account": None})
    handoff("w-bad", 704, account={"agent": "claude", "claude_account": "not-an-account"})

    def refuse_launch(_argv: list[str]) -> tuple[int, str, str]:
        pytest.fail("dry-run must not launch a dispatcher")

    with pytest.raises(rp.ReleasePauseError) as refused:
        rp.resume_pause(
            pause_id="rp-account-01",
            tasks_dir=tasks_dir,
            python_executable="/fake/python",
            environ=CTO_ENV,
            dry_run=True,
            dispatch_runner=refuse_launch,
            pr_inspector=lambda _repo, number: live_prs[number],
        )
    assert refused.value.code == "RESUME_DISPATCH_FAILED"
    details = refused.value.details
    by_source = {item["source_task_id"]: item["argv"] for item in details["dispatched"]}
    claude_argv = by_source["w-claude"]
    codex_argv = by_source["w-codex"]
    assert claude_argv[claude_argv.index("--claude-account") + 1] == "b"
    assert "--codex-account" not in claude_argv
    assert codex_argv[codex_argv.index("--codex-account") + 1] == "b-sub"
    assert "--claude-account" not in codex_argv
    for argv in (claude_argv, codex_argv):
        assert str(caller_claude) not in argv
        assert str(caller_codex) not in argv
    assert details["failed"] == [
        {"task_id": "w-bad", "error": "predecessor_account_invalid"},
        {"task_id": "w-bare", "error": "missing_predecessor_account"},
    ]

    # The pause snapshot can lose the label; the predecessor's task record still supplies it.
    pause_data = json.loads(pause_path.read_text(encoding="utf-8"))
    pause_data["targets"]["w-claude"]["claude_account"] = None
    pause_path.write_text(json.dumps(pause_data) + "\n", encoding="utf-8")
    from_record = rp.resume_pause(
        pause_id="rp-account-01",
        task_ids=["w-claude"],
        tasks_dir=tasks_dir,
        python_executable="/fake/python",
        environ=CTO_ENV,
        dry_run=True,
        dispatch_runner=refuse_launch,
        pr_inspector=lambda _repo, number: live_prs[number],
    )
    recorded_argv = from_record["dispatched"][0]["argv"]
    assert recorded_argv[recorded_argv.index("--claude-account") + 1] == "b"

    def assert_cross_agent(task_id: str, override: str) -> None:
        crossed = rp.resume_pause(
            pause_id="rp-account-01",
            task_ids=[task_id],
            agent=override,
            tasks_dir=tasks_dir,
            python_executable="/fake/python",
            environ=CTO_ENV,
            dry_run=True,
            dispatch_runner=refuse_launch,
            pr_inspector=lambda _repo, number: live_prs[number],
        )
        argv = crossed["dispatched"][0]["argv"]
        assert argv[argv.index("--agent") + 1] == override
        assert "--claude-account" not in argv
        assert "--codex-account" not in argv
        assert str(caller_claude) not in argv
        assert str(caller_codex) not in argv
        assert crossed["failed"] == []

    assert_cross_agent("w-claude", "codex")
    assert_cross_agent("w-codex", "claude")

    captured: dict[str, Any] = {}

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["argv"] = argv
        captured["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(rp.subprocess, "run", fake_run)
    rc, _out, _err = rp._default_dispatch_runner(list(recorded_argv))
    assert rc == 0
    child_env = captured["env"]
    assert isinstance(child_env, dict)
    for name in (
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "CODEX_ACCESS_TOKEN",
    ):
        assert name not in child_env
    assert child_env.get("PATH")


def test_release_pause_gives_workers_no_handoff_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect class: release pause gives workers no hand-off deadline."""
    tasks_dir, fleet_root = _setup_plane(tmp_path, monkeypatch)
    _write_task_record(tasks_dir, "w-alpha")
    fixed_now = "2026-12-04T06:00:00+00:00"
    monkeypatch.setattr(rp, "_utc_now", lambda: fixed_now)

    assert rp.DEFAULT_SETTLE_SECONDS == 900
    assert rp.ENV_SETTLE_SECONDS == "LU_RELEASE_PAUSE_SETTLE_SECONDS"

    # Dry-run send computes settle_by = send time + default (900 s), shows record and worker message, writes nothing.
    for marker in cto_safe_mode._WORKER_MARKERS:
        monkeypatch.delenv(marker, raising=False)
    monkeypatch.setenv("SESSION_SEAT", "cto")
    rc = rp.main(
        [
            "send",
            "--confirm-owner-go",
            "OWNER-GO-2076",
            "--reason",
            "install 0.1.96",
            "--pause-id",
            "rp-dry-01",
            "--dry-run",
            "--tasks-dir",
            str(tasks_dir),
            "--fleet-root",
            str(fleet_root),
        ]
    )
    assert rc == 0
    dry_out = json.loads(capsys.readouterr().out)
    expected_default = "2026-12-04T06:15:00+00:00"
    assert dry_out["ok"] is True
    assert dry_out["dry_run"] is True
    assert dry_out["sent"] == 0
    assert dry_out["created_at"] == fixed_now
    assert dry_out["settle_seconds"] == 900
    assert dry_out["settle_by"] == expected_default
    assert dry_out["record"]["settle_seconds"] == 900
    assert dry_out["record"]["settle_by"] == expected_default
    dry_msg = dry_out["messages"]["w-alpha"]
    assert f"settle_by={expected_default}" in dry_msg.splitlines()[0]
    assert f"settle_by: {expected_default}" in dry_msg
    assert f"by {expected_default}." in dry_msg
    assert rp.parse_release_pause_message(dry_msg)["settle_by"] == expected_default
    assert not (tasks_dir / rp.PAUSE_DIR_NAME).exists()
    assert not (tasks_dir / ".dispatch-admission.lock").exists()
    with AuthorityService(root=fleet_root) as svc:
        assert svc.claim_next_delivery("w-alpha", "w-alpha", resume_owned=True) is None

    # Dry-run still fails closed on missing owner GO and non-CTO callers.
    with pytest.raises(rp.ReleasePauseError) as missing_go:
        rp.send_pause(confirm_owner_go=None, dry_run=True, tasks_dir=tasks_dir, fleet_root=fleet_root, environ=CTO_ENV)
    assert missing_go.value.code == "OWNER_GO_REQUIRED"
    with pytest.raises(rp.ReleasePauseError) as non_cto:
        rp.send_pause(
            confirm_owner_go="OWNER-GO-2076", dry_run=True, tasks_dir=tasks_dir, fleet_root=fleet_root, environ=WORKER_ENV
        )
    assert non_cto.value.code == "CTO_CALLER_REQUIRED"

    # Real send stamps the same settle_by into pause.json, the delivered Fleet Comms message, verify, and status.
    sent = rp.send_pause(
        confirm_owner_go="OWNER-GO-2076",
        reason="install 0.1.96",
        pause_id="rp-deadline-01",
        tasks_dir=tasks_dir,
        fleet_root=fleet_root,
        environ=CTO_ENV,
    )
    assert sent["dry_run"] is False
    assert sent["settle_seconds"] == 900
    assert sent["settle_by"] == expected_default
    pause_path = tasks_dir / rp.PAUSE_DIR_NAME / "rp-deadline-01" / "pause.json"
    pause_record = json.loads(pause_path.read_text(encoding="utf-8"))
    assert pause_record["created_at"] == fixed_now
    assert pause_record["settle_seconds"] == 900
    assert pause_record["settle_by"] == expected_default

    with AuthorityService(root=fleet_root) as svc:
        lease = svc.claim_next_delivery("w-alpha", "w-alpha", resume_owned=True)
        assert lease is not None
        body = svc.read_delivery_body(lease.delivery.delivery_id, worker_id="w-alpha", fence_token=lease.fence_token)
        msg = svc.get_message(lease.delivery.message_id)
        delivery = {"sender": msg.sender, "body": body}

    assert f"settle_by={expected_default}" in body.splitlines()[0]
    assert f"settle_by: {expected_default}" in body
    assert f"by {expected_default}." in body
    verified = rp.verify_pause_delivery(delivery, task_id="w-alpha", tasks_dir=tasks_dir)
    assert verified["settle_seconds"] == 900
    assert verified["settle_by"] == expected_default

    rc_status = rp.main(["status", "--pause-id", "rp-deadline-01", "--tasks-dir", str(tasks_dir)])
    assert rc_status == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["created_at"] == fixed_now
    assert status_out["settle_seconds"] == 900
    assert status_out["settle_by"] == expected_default

    # Duplicate pause_id is still refused on dry-run once the pause exists.
    with pytest.raises(rp.ReleasePauseError) as dup_dry:
        rp.send_pause(
            confirm_owner_go="OWNER-GO-2076",
            pause_id="rp-deadline-01",
            dry_run=True,
            tasks_dir=tasks_dir,
            fleet_root=fleet_root,
            environ=CTO_ENV,
        )
    assert dup_dry.value.code == "PAUSE_ALREADY_EXISTS"

    # Setting precedence: explicit --settle-seconds > LU_RELEASE_PAUSE_SETTLE_SECONDS env > default 900 s.
    env_override = rp.send_pause(
        confirm_owner_go="OWNER-GO-2076",
        pause_id="rp-deadline-env",
        dry_run=True,
        tasks_dir=tasks_dir,
        fleet_root=fleet_root,
        environ={**CTO_ENV, rp.ENV_SETTLE_SECONDS: "1200"},
    )
    assert env_override["settle_seconds"] == 1200
    assert env_override["settle_by"] == "2026-12-04T06:20:00+00:00"

    explicit_override = rp.send_pause(
        confirm_owner_go="OWNER-GO-2076",
        pause_id="rp-deadline-cli",
        settle_seconds=300,
        dry_run=True,
        tasks_dir=tasks_dir,
        fleet_root=fleet_root,
        environ={**CTO_ENV, rp.ENV_SETTLE_SECONDS: "1200"},
    )
    assert explicit_override["settle_seconds"] == 300
    assert explicit_override["settle_by"] == "2026-12-04T06:05:00+00:00"

    blank_env = rp.send_pause(
        confirm_owner_go="OWNER-GO-2076",
        pause_id="rp-deadline-blank",
        dry_run=True,
        tasks_dir=tasks_dir,
        fleet_root=fleet_root,
        environ={**CTO_ENV, rp.ENV_SETTLE_SECONDS: "   "},
    )
    assert blank_env["settle_seconds"] == 900
    assert blank_env["settle_by"] == expected_default

    # Fail closed on invalid setting values (env or explicit, including overflow).
    for bad_env in ("0", "-10", "abc", "15.5", "9_00", "٩٠٠"):
        with pytest.raises(rp.ReleasePauseError) as bad:
            rp.send_pause(
                confirm_owner_go="OWNER-GO-2076",
                pause_id="rp-bad-env",
                dry_run=True,
                tasks_dir=tasks_dir,
                fleet_root=fleet_root,
                environ={**CTO_ENV, rp.ENV_SETTLE_SECONDS: bad_env},
            )
        assert bad.value.code == "INVALID_SETTLE_SECONDS", bad_env

    for bad_arg in (0, -1, True, 10**20):
        with pytest.raises(rp.ReleasePauseError) as bad:
            rp.send_pause(
                confirm_owner_go="OWNER-GO-2076",
                pause_id="rp-bad-arg",
                settle_seconds=bad_arg,
                dry_run=True,
                tasks_dir=tasks_dir,
                fleet_root=fleet_root,
                environ=CTO_ENV,
            )
        assert bad.value.code == "INVALID_SETTLE_SECONDS", bad_arg

    # Fail closed on tampered or malformed settle_by in message header or pause.json.
    tampered_header = {
        "sender": "claude-cto",
        "body": f"RELEASE-PAUSE pause_id=rp-deadline-01 token={pause_record['token']} owner_go=OWNER-GO-2076 settle_by=2026-12-04T07:00:00+00:00\n",
    }
    with pytest.raises(rp.ReleasePauseError) as mismatch:
        rp.verify_pause_delivery(tampered_header, task_id="w-alpha", tasks_dir=tasks_dir)
    assert mismatch.value.code == "MESSAGE_HEADER_MISMATCH"

    malformed_header = {
        "sender": "claude-cto",
        "body": f"RELEASE-PAUSE pause_id=rp-deadline-01 token={pause_record['token']} owner_go=OWNER-GO-2076 settle_by=not-a-timestamp\n",
    }
    with pytest.raises(rp.ReleasePauseError) as bad_hdr:
        rp.verify_pause_delivery(malformed_header, task_id="w-alpha", tasks_dir=tasks_dir)
    assert bad_hdr.value.code == "SETTLE_BY_INVALID"

    for corrupt_patch in (
        {"settle_by": "not-a-timestamp"},
        {"settle_by": "2026-12-04T06:15:00"},
        {"settle_seconds": 0},
        {"settle_seconds": True},
    ):
        pause_path.write_text(json.dumps({**pause_record, **corrupt_patch}) + "\n", encoding="utf-8")
        with pytest.raises(rp.ReleasePauseError) as bad_rec:
            rp.pause_status(pause_id="rp-deadline-01", tasks_dir=tasks_dir)
        assert bad_rec.value.code == "PAUSE_RECORD_INVALID", corrupt_patch

    # Pre-upgrade legacy pause.json without settle_by/settle_seconds still reads cleanly, but rejects forged header settle_by.
    legacy = {k: v for k, v in pause_record.items() if k not in {"settle_by", "settle_seconds"}}
    pause_path.write_text(json.dumps(legacy) + "\n", encoding="utf-8")
    legacy_status = rp.pause_status(pause_id="rp-deadline-01", tasks_dir=tasks_dir)
    assert legacy_status["settle_by"] is None
    assert legacy_status["settle_seconds"] is None
    with pytest.raises(rp.ReleasePauseError) as forged_legacy:
        rp.verify_pause_delivery(tampered_header, task_id="w-alpha", tasks_dir=tasks_dir)
    assert forged_legacy.value.code == "MESSAGE_HEADER_MISMATCH"

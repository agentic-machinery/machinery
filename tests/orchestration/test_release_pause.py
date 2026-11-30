"""Tests for release-pause coordination, authentication, and takeover resume (#1707)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.common.repo_root import machinery_path
from lu_machinery.dispatcher import store as dispatch_store
from lu_machinery.dispatcher.types import StartRefusal
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.orchestration import release_pause as rp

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
        "model": "claude-haiku-5-5",
        "effort": "high",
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
    assert Path(sent["pause_record"]).is_file()

    # Worker checks its inbox at the step boundary, verifies against the task store, and halts further writes.
    with AuthorityService(root=fleet_root) as svc:
        lease = svc.claim_next_delivery("w-alpha", "w-alpha", resume_owned=True)
        assert lease is not None
        body = svc.read_delivery_body(lease.delivery.delivery_id, worker_id="w-alpha", fence_token=lease.fence_token)
        msg = svc.get_message(lease.delivery.message_id)
        delivery = {"sender": msg.sender, "body": body}

    verified = rp.verify_pause_delivery(delivery, task_id="w-alpha", tasks_dir=tasks_dir)
    assert verified["verified"] is True
    assert verified["pause_id"] == "rp-test-01"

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

    # Skill contracts bind workers in full-send, full-stop, review-loop, and takeover to verify, drain, and halt.
    for rel, required in (
        ("agents_extensions/shared/skills/full-send/SKILL.md", ("RELEASE-PAUSE", "release_pause verify", "PAUSED_HANDOFF")),
        (
            "agents_extensions/shared/skills/full-send/references/delivery.md",
            ("release_pause verify", "pr-create --draft", "record-handoff", "HEAD:refs/heads/$BRANCH", "deliveries ack"),
        ),
        ("agents_extensions/shared/skills/full-stop/SKILL.md", ("RELEASE-PAUSE", "--terminal ready", "PAUSED_HANDOFF")),
        ("agents_extensions/shared/skills/review-loop/SKILL.md", ("RELEASE-PAUSE", "release_pause verify", "--timeout 300")),
        ("agents_extensions/shared/skills/takeover/SKILL.md", ("release-pause", "pr-ready", "added_hold")),
    ):
        text = machinery_path(rel).read_text(encoding="utf-8")
        for needle in required:
            assert needle in text, f"{rel} missing {needle!r}"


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
        return 0, f"{tid}\nnonce-{tid}\n", ""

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
    _write_task_record(tasks_dir, saved["takeover_task_id"], status="running")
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

    def drift_dispatch(argv: list[str]) -> tuple[int, str, str]:
        tid = argv[argv.index("--task-id") + 1]
        _write_task_record(tasks_dir, tid, status="running", worktree_start_sha=HEAD_C)
        return 0, f"{tid}\nnonce-{tid}\n", ""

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
    assert json.loads(res_file.read_text(encoding="utf-8"))["state"] == "start_sha_mismatch"

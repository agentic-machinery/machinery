"""Tests for prepared work stored in ``admission-queue/*.prepared`` (#3584 Part B).

Covers all design-review requirements:
- Single ``0600`` ``<key>.prepared`` file invisible to ``queue.tickets()`` (``*.json``) and older waiters.
- No lost jobs on pre-launch crash/refusal (up to 3 retries with fresh nonce / suffixed ID),
  no restart after cancel, uncertain outcomes held + alerted, plain dispatch blocked on duplicate key.
- Existing ``queue.py`` waiter launches released jobs, sorts prepared tickets last with
  ``holds_back=False``, and rechecks expiring condition + deadline before each try.
- Obeys ``account_watch.enabled`` at hand-in and sweep.
- Releases multiple jobs per pool/sweep without 1-per-pool or 2-per-tick caps while keeping all
  four overshoot/safety limits and subtracting running + just-released burn.
- Rechecks snapshot age before every release and notifies submitter on deadline expiry / retry exhaustion.
"""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from lu_machinery.api import state_router
from lu_machinery.dispatcher import checks, cli, host_admission, placement, prepared_work, queue, store, worker
from lu_machinery.orchestration import dead_worker_state, dispatch_isolation
from tests.dispatcher.conftest import CURRENT_SOL
from tests.helpers.product_tree import configured_roots as configured_roots

pytestmark = pytest.mark.usefixtures("configured_roots")

NOW = datetime(2026, 12, 25, 17, 39, tzinfo=UTC)
DEADLINE = (NOW + timedelta(hours=24)).isoformat().replace("+00:00", "Z")
BRIEF = b"Card: #3584\nDelivery: full-send\n\nPrepare the work.\n"
ENABLED_CFG: dict[str, Any] = {"account_watch": {"enabled": True}, "subscription_pools": {}, "credit_pools": {}}
DISABLED_CFG: dict[str, Any] = {"account_watch": {"enabled": False}, "subscription_pools": {}, "credit_pools": {}}


class _Pipe(io.BytesIO):
    def close(self) -> None:
        self.sent = self.getvalue()
        super().close()


def _pool_row(
    pool_id: str,
    *,
    verdict: str = "too_slow",
    used: float = 40.0,
    reset_hours: float = 20.0,
    projected_expire_pct: float | None = 31.0,
    burn_pct_per_hour: float | None = 0.5,
    full_speed: bool = True,
    reserved_for_reviews: bool = False,
    in_flight: int = 0,
    session_used_pct: float = 10.0,
    status: str = "cool",
    stale: bool = False,
    spend_down: bool = False,
    spend_allowed: bool = True,
    conserve: bool = False,
) -> dict[str, Any]:
    agent, account = {
        "claude:a": ("claude", "a"),
        "claude:b": ("claude", "b"),
        "codex:a": ("codex", "sub"),
        "codex:b": ("codex", "b-sub"),
        "agy:gemini": ("agy", "a"),
        "agy:gemini:b": ("agy", "b"),
    }[pool_id]
    reset_dt = NOW + timedelta(hours=reset_hours)
    reset = reset_dt.isoformat().replace("+00:00", "Z")
    window_start = (reset_dt - timedelta(days=7)).isoformat().replace("+00:00", "Z")
    now_iso = NOW.isoformat().replace("+00:00", "Z")
    room = max(0.0, 100.0 - used)
    if verdict == "unknown":
        computed_burn: float | None = None
    elif verdict == "too_fast":
        computed_burn = (room / max(reset_hours, 0.1)) * 2.0
    elif projected_expire_pct is not None and reset_hours > 0:
        computed_burn = max(0.0, (room - projected_expire_pct) / reset_hours)
    else:
        computed_burn = burn_pct_per_hour
    row: dict[str, Any] = {
        "route": {"agent": agent, "account": account},
        "status": status,
        "stale": stale,
        "conserve": conserve,
        "spend_allowed": spend_allowed,
        "spend_down": spend_down,
        "reserved_for_reviews": reserved_for_reviews,
        "has_fallback": full_speed,
        "window_started_at": window_start,
        "weekly_resets_at": reset,
        "resets_at": reset,
        "meter_read_at": now_iso,
        "used_pct": used,
        "used_pct_exact": used,
        "in_flight": in_flight,
        "session": {"used_pct": session_used_pct},
        "pace_deficit_pct_per_hour": 0.5,
        "account_verdict": {
            "verdict": verdict,
            "verdict_label": verdict.replace("_", " "),
            "reason": "too_slow" if verdict == "too_slow" else verdict,
            "used_pct": used,
            "projected_expire_pct": projected_expire_pct,
            "runs_out_at": None,
            "runs_out_before_reset_s": None,
            "required_burn_pct_per_hour": 1.0,
            "burn_pct_per_hour": computed_burn,
            "held_by_line": False,
            "line_starts_at": None,
            "full_speed": full_speed,
            "has_fallback": full_speed,
            "reserved_for_reviews": reserved_for_reviews,
            "ends_with": "reset",
            "resets_in_s": reset_hours * 3600.0,
        },
    }
    if computed_burn is not None:
        row["unspent_headroom"] = {"status": "ok", "burn_pct_per_hour": computed_burn}
    return row


def _budget(pools: dict[str, dict[str, Any]], *, generated_at: datetime = NOW) -> dict[str, Any]:
    """The budget as Monitor serves it: a field that its projection leaves out is not there for the dispatcher either."""
    return state_router._public_routing_budget(
        {"generated_at": generated_at.isoformat().replace("+00:00", "Z"), "pools": pools})


@pytest.fixture
def prepared_env(tmp_path, monkeypatch):
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.delenv(queue.TICKET_ENV, raising=False)
    monkeypatch.setattr(queue, "enabled", lambda: True)
    monkeypatch.setattr(dead_worker_state, "INITIAL_PID_NAMESPACE", dead_worker_state._pid_namespace())
    spawned: list[SimpleNamespace] = []

    def fake_spawn(cmd, **kwargs):
        proc = SimpleNamespace(pid=os.getpid(), stdin=_Pipe(), cmd=list(cmd), env=dict(kwargs.get("env") or {}))
        spawned.append(proc)
        return proc, None

    monkeypatch.setattr(dispatch_isolation, "spawn_detached_worker", fake_spawn)
    notices: list[tuple[str, str, str]] = []

    def fake_notify(recipient: str, body: str, key: str) -> bool:
        notices.append((recipient, body, key))
        return True

    return SimpleNamespace(tasks=tasks, spawned=spawned, notices=notices, notify=fake_notify)


def _hand_in(
    *,
    task_id: str = "prep-1",
    brief: bytes = BRIEF,
    when: str = "expiring",
    deadline: str = DEADLINE,
    agent: str = "codex",
    model: str = CURRENT_SOL,
    mode: str = "workspace-write",
    repo: str = "machinery",
    job_kind: str = "everyday_code",
    owned_paths: list[str] | None = None,
    task_card: str = "#3584",
    public_card: str | None = "agentic-machinery/machinery#3584",
    submitter: str = "claude-cto",
    max_duration_s: int = 3600,
    key: str | None = None,
    now: datetime = NOW,
    config: dict[str, Any] = ENABLED_CFG,
) -> dict[str, Any]:
    paths = owned_paths if owned_paths is not None else (["lu_machinery/dispatcher/prepared_work.py"] if mode == "workspace-write" else [])
    return prepared_work.enqueue_prepared(
        task_id=task_id,
        argv=["dispatch", "--agent", agent, "--model", model, "--mode", mode, "--repo", repo, "--task-id", task_id, "--prompt", "-"],
        cwd=os.getcwd(),
        brief=brief,
        when=when,
        deadline=deadline,
        agent=agent,
        model=model,
        mode=mode,
        repo=repo,
        job_kind=job_kind,
        owned_paths=paths,
        task_card=task_card,
        public_card=public_card,
        submitter=submitter,
        max_duration_s=max_duration_s,
        key=key,
        now=now,
        config=config,
    )


def test_fresh_status_reads_prepared_job_without_loading_account_selection(tmp_path, monkeypatch):
    """A read-only status lookup must not pay for the account watch and subscription imports."""
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    tasks = state / "batch_state" / "tasks"
    tasks.mkdir(parents=True)
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    item = _hand_in(task_id="prep-status")["ticket"]
    binding = tmp_path / "context.json"
    binding.write_text(json.dumps({"schema": "machinery.sandbox-state.v1", "state_root": str(state)}))
    result = subprocess.run(
        [sys.executable, "-X", "importtime", "-m", "lu_machinery.dispatch", "status", "prep-status", "--run-nonce", item["run_nonce"]],
        env={"LU_HOST_CONTEXT": str(binding), "HOME": str(tmp_path)},
        capture_output=True, text=True, timeout=30, check=True,
    )
    assert json.loads(result.stdout) == prepared_work.view(item)
    assert "lu_machinery.api.subscriptions" not in result.stderr
    assert "lu_machinery.fleet.account_watch" not in result.stderr


def test_prepared_job_uses_one_0600_prepared_file_invisible_to_json_tickets_and_sweep(prepared_env):
    """Defect class (Point 1): prepared tickets stored as *.json are killed by queue._sweep as queue_waiter_lost or leak briefs."""
    result = _hand_in(task_id="prep-single")
    assert result["joined"] is False and result["already_started"] is False
    queue_dir = prepared_env.tasks / queue.DIRECTORY
    prepared_files = list(queue_dir.glob("*.prepared"))
    assert len(prepared_files) == 1
    assert list(queue_dir.glob("*.json")) == []
    assert list(queue_dir.glob("*.brief")) == []
    assert stat.S_IMODE(prepared_files[0].stat().st_mode) == 0o600

    # queue.tickets() and queue._sweep() never see or destroy .prepared files.
    assert queue.tickets() == []
    with queue._locked():
        assert queue._sweep() == []
    assert len(prepared_work.list_prepared()) == 1

    # Public Monitor rows and queue.find() expose safe metadata without brief bytes.
    rows = queue.rows(prepared_env.tasks)
    assert len(rows) == 1 and rows[0]["task_id"] == "prep-single" and rows[0]["prepared"] is True
    assert BRIEF.decode() not in json.dumps(rows)
    found = queue.find("prep-single")
    assert found is not None and found["status"] == "prepared" and BRIEF.decode() not in json.dumps(found)


def test_prepared_dedup_existing_task_id_and_plain_dispatch_conflict(prepared_env):
    """Defect class (Point 2): plain dispatch runs the same brief twice, or duplicate hand-in creates a second job."""
    base_argv = [
        "dispatch", "--agent", "codex", "--model", CURRENT_SOL, "--mode", "workspace-write",
        "--repo", "machinery", "--task-id", "prep-dup", "--prompt", BRIEF.decode(),
        "--task-card", "#3584", "--owned-path", "lu_machinery/dispatcher/prepared_work.py",
        "--hard-timeout", "3600",
    ]
    parsed_prepared = cli.build_parser().parse_args([*base_argv, "--when", "expiring", "--deadline", DEADLINE, "--job-kind", "everyday_code"])
    parsed_plain = cli.build_parser().parse_args(base_argv)
    k_prepared = queue.job_key(parsed_prepared, "codex", "machinery", store.digest(BRIEF))
    k_plain = queue.job_key(parsed_plain, "codex", "machinery", store.digest(BRIEF))
    assert k_prepared == k_plain  # when, deadline, job_kind are in _NOT_THE_JOB

    first = _hand_in(task_id="prep-dup", key=k_prepared)
    second = _hand_in(task_id="prep-dup", key=k_prepared)
    assert second["joined"] is True and second["ticket"]["run_nonce"] == first["ticket"]["run_nonce"]

    # Plain dispatch of the exact same job is refused with Conflict instead of running twice.
    sub = queue.Submission(base_argv)
    with pytest.raises(queue.Conflict, match="start_already_prepared"):
        sub.bind(parsed_plain, "codex", "machinery", "plain-other-id", BRIEF)

    # Different brief reusing the same queued task_id is refused.
    with pytest.raises(queue.Conflict):
        _hand_in(task_id="prep-dup", brief=b"Card: #3584\n\nDifferent brief.")

    # A task record that already exists by name counts as already started.
    store._write(
        store.record_path("already-ran"),
        {"schema_version": 2, "task_id": "already-ran", "run_nonce": "a" * 32, "status": "done",
         "agent": "codex", "model": CURRENT_SOL, "mode": "workspace-write", "pid": None, "started_at": store.now()},
        exclusive=True,
    )
    existing = _hand_in(task_id="already-ran", brief=b"Card: #3584\n\nAlready ran.")
    assert existing["already_started"] is True and queue.find("already-ran") is None


def test_prepared_file_stays_until_provider_started_and_retries_unspawned_crash_up_to_three_times(prepared_env):
    """Defect class (Point 2): pre-launch crash loses a prepared job, or retries forever without notifying."""
    item = _hand_in(task_id="prep-retry", agent="codex", model=CURRENT_SOL)["ticket"]
    snap = _budget({"codex:b": _pool_row("codex:b", used=20.0, reset_hours=20.0, projected_expire_pct=60.0)})

    # Attempt 1 released to waiter.
    r1 = prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
    assert len(r1["released"]) == 1 and len(prepared_env.spawned) == 1
    first_nonce = r1["released"][0]["run_nonce"]
    # Simulate waiter finished and wrote a crashed record with proof nothing spawned (reboot after hold).
    (prepared_env.tasks / queue.DIRECTORY / f"{item['key']}.json").unlink()
    store._write(
        store.record_path("prep-retry"),
        {
            "schema_version": 2, "task_id": "prep-retry", "run_nonce": first_nonce, "status": "crashed",
            "server": "main", "agent": "codex", "model": CURRENT_SOL, "mode": "workspace-write",
            "pid": None, "provider_pgid": None, "provider_started_at": None, "usage": None,
            "returncode_reason": "spawn_process_missing", "started_at": store.now(), "finished_at": store.now(),
        },
        exclusive=True,
    )

    # Attempt 2: reconciles crashed unspawned record, mints fresh nonce, releases again.
    r2 = prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
    assert len(r2["released"]) == 1
    second_nonce = r2["released"][0]["run_nonce"]
    second_id = r2["released"][0]["task_id"]
    assert second_nonce != first_nonce

    # If the old task_id cannot be retired (simulate non-retirable crashed record), retry gets a suffixed ID.
    (prepared_env.tasks / queue.DIRECTORY / f"{item['key']}.json").unlink()
    store._write(
        store.record_path(second_id),
        {
            "schema_version": 2, "task_id": second_id, "run_nonce": second_nonce, "status": "crashed",
            "server": "main", "agent": "codex", "model": CURRENT_SOL, "mode": "workspace-write",
            "pid": 999999, "provider_pgid": None, "provider_started_at": None, "usage": None,
            "started_at": store.now(), "finished_at": store.now(),
        },
        exclusive=True,
    )
    r3 = prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
    assert len(r3["released"]) == 1
    third_id = r3["released"][0]["task_id"]
    third_nonce = r3["released"][0]["run_nonce"]
    assert third_id == "prep-retry-r3"

    # Attempt 3 also crashes unspawned -> MAX_UNSPAWNED_RETRIES (3) reached: stops, notifies, deletes .prepared.
    (prepared_env.tasks / queue.DIRECTORY / f"{item['key']}.json").unlink()
    store._write(
        store.record_path(third_id),
        {
            "schema_version": 2, "task_id": third_id, "run_nonce": third_nonce, "status": "crashed",
            "server": "main", "agent": "codex", "model": CURRENT_SOL, "mode": "workspace-write",
            "pid": 999999, "provider_pgid": None, "provider_started_at": None, "usage": None,
            "started_at": store.now(), "finished_at": store.now(),
        },
        exclusive=True,
    )
    r4 = prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
    assert r4["released"] == []
    assert any(row["outcome"] == "retries_exhausted" for row in r4["reconciled"])
    assert prepared_work.list_prepared() == []
    assert any("prep-retry" in body and "3" in body for _rcpt, body, _k in prepared_env.notices)


def test_cancelled_attempt_never_restarts_and_uncertain_outcome_is_held_and_reported(prepared_env, monkeypatch):
    """Defect class (Point 2): cancelled attempt restarts via refused_before_launch, or uncertain outcome is silently retried."""
    # Case A: cancelled placed run (even when placement.refused_before_launch returns True) must NEVER restart.
    a = _hand_in(task_id="prep-cancel-launch")["ticket"]
    snap = _budget({"codex:b": _pool_row("codex:b", used=20.0, reset_hours=20.0, projected_expire_pct=60.0)})
    rel = prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
    nonce = rel["released"][0]["run_nonce"]
    (prepared_env.tasks / queue.DIRECTORY / f"{a['key']}.json").unlink()
    cancelled_rec = {
        "schema_version": 2, "task_id": "prep-cancel-launch", "run_nonce": nonce, "status": "cancelled",
        "server": "peer1", "agent": "codex", "model": CURRENT_SOL, "mode": "workspace-write",
        "pid": None, "provider_pgid": None, "provider_started_at": None, "usage": None,
        "never_started_reason": "capacity", "started_at": store.now(), "finished_at": store.now(),
    }
    store._write(store.record_path("prep-cancel-launch"), cancelled_rec, exclusive=True)
    with monkeypatch.context() as mp:
        mp.setattr(prepared_work.placement, "refused_before_launch", lambda *_a, **_kw: True)
        assert prepared_work.record_is_unspawned_retryable(cancelled_rec, tasks_root=prepared_env.tasks) is False
        r_after = prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
        assert r_after["released"] == [] and prepared_work.list_prepared() == []

    # Case B: failed record without proof nothing ran -> held + reported once, NOT retried, NOT deleted.
    b = _hand_in(task_id="prep-uncertain", brief=b"Card: #3584\n\nUncertain case.")["ticket"]
    rel_b = prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
    nonce_b = rel_b["released"][0]["run_nonce"]
    (prepared_env.tasks / queue.DIRECTORY / f"{b['key']}.json").unlink()
    store._write(
        store.record_path("prep-uncertain"),
        {
            "schema_version": 2, "task_id": "prep-uncertain", "run_nonce": nonce_b, "status": "failed",
            "server": "peer1", "agent": "codex", "model": CURRENT_SOL, "mode": "workspace-write",
            "pid": 12345, "provider_started_at": None, "usage": {"input_tokens": 10},
            "started_at": store.now(), "finished_at": store.now(),
        },
        exclusive=True,
    )
    r_held = prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
    assert r_held["released"] == []
    assert any(row["outcome"] == "held" for row in r_held["reconciled"])
    remaining = prepared_work.list_prepared()
    assert len(remaining) == 1 and remaining[0]["held_reason"] is not None
    assert len([n for n in prepared_env.notices if "prep-uncertain" in n[1]]) == 1
    # Second sweep keeps it held without repeating the notice.
    prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
    assert len([n for n in prepared_env.notices if "prep-uncertain" in n[1]]) == 1


def test_prepared_file_deleted_only_after_provider_started_at(prepared_env):
    """Defect class (Point 2): prepared job is deleted before provider_started_at is recorded."""
    item = _hand_in(task_id="prep-start-proof")["ticket"]
    snap = _budget({"codex:b": _pool_row("codex:b", used=20.0, reset_hours=20.0, projected_expire_pct=60.0)})
    rel = prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
    nonce = rel["released"][0]["run_nonce"]
    (prepared_env.tasks / queue.DIRECTORY / f"{item['key']}.json").unlink()
    rec = {
        "schema_version": 2, "task_id": "prep-start-proof", "run_nonce": nonce, "status": "running",
        "server": "main", "agent": "codex", "model": CURRENT_SOL, "mode": "workspace-write",
        "pid": os.getpid(), "process_start": worker._identity(os.getpid()),
        "provider_started_at": None, "started_at": store.now(),
    }
    store._write(store.record_path("prep-start-proof"), rec, exclusive=True)
    # Still active without provider_started_at -> .prepared stays.
    prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
    assert len(prepared_work.list_prepared()) == 1

    # Once provider_started_at is recorded -> .prepared is cleanly deleted.
    rec["provider_started_at"] = store.now()
    store.replace(rec)
    r_done = prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
    assert any(row["outcome"] == "started" for row in r_done["reconciled"])
    assert prepared_work.list_prepared() == []


def test_a_sweep_never_asks_another_server_while_it_holds_the_queue(prepared_env, monkeypatch):
    """Defect class (#4015): the sweep recovered a dead placed run under the queue lock, and every start waited until
    the run's server had finished a copy. Once somebody has ended the run, the sweep must decide on its job."""
    item = _hand_in(task_id="prep-placed")["ticket"]
    snap = _budget({"codex:b": _pool_row("codex:b", used=20.0, reset_hours=20.0, projected_expire_pct=60.0)})

    def sweep():
        return prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)

    nonce = sweep()["released"][0]["run_nonce"]
    (prepared_env.tasks / queue.DIRECTORY / f"{item['key']}.json").unlink()
    record = {
        "schema_version": 2, "task_id": "prep-placed", "run_nonce": nonce, "status": "running",
        "agent": "codex", "model": CURRENT_SOL, "mode": "workspace-write", "placement": {"server": "server2"},
        "pid": 999999, "process_start": "gone", "provider_pgid": None, "provider_started_at": None, "usage": None,
        "started_at": store.now(),
    }
    store._write(store.record_path("prep-placed"), record, exclusive=True)
    monkeypatch.setattr(dead_worker_state, "worker_liveness", lambda _record: False)
    asked = []

    def ask(*_args):
        asked.append(nonce)
        raise placement.PlacementError("placement_settings_invalid")  # an observer that cannot ask leaves the record

    monkeypatch.setattr(worker, "_open_placed_run", ask)
    assert [row["outcome"] for row in sweep()["reconciled"]] == ["active"] and not asked
    store.replace({**record, "status": "crashed", "finished_at": store.now()})  # the hourly cleanup
    assert [row["outcome"] for row in sweep()["reconciled"]] == ["held"]  # no proof that nothing ran there


def test_prepared_ticket_sorts_last_never_holds_back_ordinary_starts_and_waiter_rechecks_condition(prepared_env, monkeypatch):
    """Defect class (Point 3): prepared tickets block ordinary work or keep retrying after expiring condition ends."""
    item = _hand_in(task_id="prep-order")["ticket"]
    snap_expiring = _budget({"codex:b": _pool_row("codex:b", used=20.0, reset_hours=20.0, projected_expire_pct=60.0)})
    prepared_work.sweep(budget=snap_expiring, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
    [ticket] = queue.tickets()
    assert ticket["prepared_file"] == item["file"]
    assert ticket["holds_back"] is False and ticket["holds_turn"] is False

    # Ordinary ticket sorts ahead of prepared ticket even with a later queued_at.
    ordinary = {
        "file": "ordinary.json", "review": False, "write": True, "servers": ["main"],
        "queued_at": (NOW + timedelta(hours=1)).isoformat().replace("+00:00", "Z"), "keeps_line": True,
    }
    assert queue._order(ordinary) < queue._order(ticket)
    assert queue._ahead(ordinary, ["main"]) == []

    # After a capacity refusal in Submission.refused(), holds_back stays False for prepared tickets.
    monkeypatch.setenv(queue.TICKET_ENV, f"{ticket['file']}:{ticket['run_nonce']}")
    sub = queue.Submission(["dispatch"])
    sub.request = sub.ticket
    with pytest.raises(queue.Queued):
        sub.refused(
            host_admission.Refused("full", 3, admission_record={"limits_hit": ["load"]},
                                   refusal_reason=store.RefusalReason.HOST_CAPACITY),
            prepared_work.StartRefusal.CAPACITY,
            store.RefusalReason.HOST_CAPACITY,
        )
    refreshed = queue._load(prepared_env.tasks / queue.DIRECTORY / ticket["file"])
    assert refreshed is not None and refreshed["holds_back"] is False and refreshed["holds_turn"] is False

    # Waiter recheck: when pool verdict turns "ok" (not full_speed), waiter exits cleanly and keeps .prepared.
    snap_ok = _budget({"codex:b": _pool_row("codex:b", verdict="ok", full_speed=False, reset_hours=100.0, projected_expire_pct=2.0)})
    assert prepared_work.waiter_should_continue(refreshed, budget=snap_ok, config=ENABLED_CFG, now=NOW) is False
    monkeypatch.setattr(prepared_work, "waiter_should_continue", lambda _t: False)
    monkeypatch.setattr(queue.time, "sleep", lambda _s: None)
    monkeypatch.setattr("sys.stdin", io.StringIO(prepared_env.spawned[0].stdin.sent.decode()))
    assert queue.main([ticket["file"], ticket["run_nonce"]]) == 0
    assert queue.tickets() == []  # .json removed without writing a failure record
    assert store.read("prep-order", missing_ok=True) is None
    [remaining] = prepared_work.list_prepared()  # .prepared stays for future sweep with no retry burned
    assert remaining["active_ticket_file"] is None and remaining["attempts"] == 0


def test_sweep_releases_multiple_jobs_per_pool_and_stops_before_overshoot_with_four_limits(prepared_env):
    """Defect class (Point 7): 1-per-pool / 2-per-tick caps remain, OR unlimited releases overshoot the pool or ignore the 4 limits."""
    # Codex b: 40% used (60% remaining), 20h to reset (full_speed), keep 5% -> 55% spendable.
    # per_worker=2.0 pp/h -> each worker over 20h burns 40%; wait: let's test outside full_speed (60h, too_slow, 30% expiring)
    # with four 1h jobs (2% each = 8% total) -> all 4 release in ONE sweep (no 1-per-pool or 2-per-tick cap!).
    for idx in range(1, 5):
        _hand_in(
            task_id=f"prep-multi-{idx}",
            brief=f"Card: #3584\n\nJob {idx}.\n".encode(),
            owned_paths=[f"lu_machinery/dispatcher/mod_{idx}.py"],
            max_duration_s=3600,
        )
    snap_multi = _budget({
        "codex:b": _pool_row("codex:b", verdict="too_slow", used=30.0, reset_hours=60.0, projected_expire_pct=30.0, full_speed=False),
    })
    rep = prepared_work.sweep(budget=snap_multi, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
    assert len(rep["released"]) == 4

    # Overshoot guard: on a pool with only 5% expiring above keep, a 2h job (4%) releases, then a second 2h job (4%) stops!
    for idx in range(5, 7):
        _hand_in(
            task_id=f"prep-cap-{idx}",
            brief=f"Card: #3584\n\nCap job {idx}.\n".encode(),
            owned_paths=[f"lu_machinery/dispatcher/cap_{idx}.py"],
            max_duration_s=7200,
        )
    snap_tight = _budget({
        "codex:b": _pool_row("codex:b", verdict="too_slow", used=90.0, reset_hours=60.0, projected_expire_pct=9.0, full_speed=False),
    })
    # Clear the 4 already-released jobs so only cap-5 and cap-6 are ready.
    for item in prepared_work.list_prepared():
        if item["task_id"].startswith("prep-multi-"):
            prepared_work.cancel_prepared(item["task_id"])
    rep_tight = prepared_work.sweep(budget=snap_tight, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
    assert [r["task_id"] for r in rep_tight["released"]] == ["prep-cap-5"]

    # Four limits check directly via pool_expiring_budget:
    # 1) 20-min stop window
    row_stop = _pool_row("codex:b", reset_hours=0.25, used=50.0, full_speed=True)
    assert prepared_work.pool_expiring_budget("codex:b", row_stop, row_stop["account_verdict"], now=NOW, config=ENABLED_CFG) is None
    # 2) 5h session >= 85%
    row_sess = _pool_row("codex:b", reset_hours=20.0, used=50.0, session_used_pct=85.0)
    assert prepared_work.pool_expiring_budget("codex:b", row_sess, row_sess["account_verdict"], now=NOW, config=ENABLED_CFG) is None
    # 3) Running in-flight workers already cover spendable balance in full-speed window (1 * 2.0 * 20 = 40 >= 35)
    row_cov = _pool_row("codex:b", reset_hours=20.0, used=60.0, in_flight=1, full_speed=True)
    assert prepared_work.pool_expiring_budget("codex:b", row_cov, row_cov["account_verdict"], now=NOW, config=ENABLED_CFG) is None
    # 4) Last 2h allows only <= 1200s jobs
    row_short = _pool_row("codex:b", reset_hours=1.5, used=80.0, full_speed=True)
    pb_short = prepared_work.pool_expiring_budget("codex:b", row_short, row_short["account_verdict"], now=NOW, config=ENABLED_CFG)
    assert pb_short is not None
    assert prepared_work._job_fits_pool({"max_duration_s": 1800}, pb_short) is None
    assert prepared_work._job_fits_pool({"max_duration_s": 900}, pb_short) is not None
    # Review-reserved pool and unapproved spend-down credit pool are never drained.
    row_rev = _pool_row("agy:gemini:b", used=20.0, reset_hours=20.0, reserved_for_reviews=True)
    assert prepared_work.pool_expiring_budget("agy:gemini:b", row_rev, row_rev["account_verdict"], now=NOW, config=ENABLED_CFG) is None
    row_cred = _pool_row("codex:a", used=20.0, reset_hours=20.0, spend_down=True)
    assert prepared_work.pool_expiring_budget("codex:a", row_cred, row_cred["account_verdict"], now=NOW, config=ENABLED_CFG) is None


def test_prepared_gemini_work_moves_to_the_review_account_once_the_first_is_empty(prepared_env):
    """Defect class (#3584): Gemini b, kept for reviews, takes ordinary work while Gemini a has room, or its expiring
    allowance is lost because prepared work still waits for an empty Gemini a."""
    _hand_in(task_id="neon", agent="agy", model="gemini-4-neon-high", mode="read-only", job_kind="advice")

    def gemini(used_a: float, used_b: float) -> dict[str, Any]:
        return _budget({
            "agy:gemini": _pool_row("agy:gemini", used=used_a, status="near_cap" if used_a >= 99.0 else "cool",
                                    projected_expire_pct=0.0, reset_hours=60.0),
            "agy:gemini:b": _pool_row("agy:gemini:b", used=used_b, status="near_cap" if used_b >= 99.0 else "cool",
                                      reserved_for_reviews=True),
        })

    def released(used_a: float, used_b: float, *, dry_run: bool = True) -> list[str]:
        report = prepared_work.sweep(budget=gemini(used_a, used_b), config=ENABLED_CFG, now_fn=lambda: NOW,
                                     notify_fn=prepared_env.notify, dry_run=dry_run)
        return [row["pool"] for row in report["released"]]

    assert released(40.0, 20.0) == []  # a has room and nothing of it expires: b stays for reviews
    assert released(100.0, 20.0) == ["agy:gemini:b"]
    assert released(100.0, 100.0) == []  # never on an API key: only a review resolver offers that credit

    # A released start that still waits checks again: it gives b back when a can take the work after all.
    assert released(100.0, 20.0, dry_run=False) == ["agy:gemini:b"]
    ticket = queue.tickets(prepared_env.tasks)[0]
    assert prepared_work.waiter_should_continue(ticket, budget=gemini(100.0, 20.0), config=ENABLED_CFG, now=NOW) is True
    assert prepared_work.waiter_should_continue(ticket, budget=gemini(40.0, 20.0), config=ENABLED_CFG, now=NOW) is False


def test_sweep_rechecks_snapshot_age_before_each_release_and_obeys_account_watch_enabled(prepared_env):
    """Defect class (Points 4 & 8): stale snapshot mid-sweep still launches work, or account_watch.enabled=false is ignored."""
    with pytest.raises(ValueError, match="prepared_work_disabled"):
        _hand_in(task_id="prep-disabled", config=DISABLED_CFG)

    _hand_in(task_id="prep-fresh-1", brief=b"Card: #3584\n\nFresh 1.", owned_paths=["lu_machinery/dispatcher/f1.py"])
    _hand_in(task_id="prep-fresh-2", brief=b"Card: #3584\n\nFresh 2.", owned_paths=["lu_machinery/dispatcher/f2.py"])

    # Disabled config releases nothing in sweep.
    rep_off = prepared_work.sweep(
        budget=_budget({"codex:b": _pool_row("codex:b", used=20.0, reset_hours=60.0, full_speed=False)}),
        config=DISABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify,
    )
    assert rep_off["enabled"] is False and rep_off["released"] == []

    # Clock advances past 900s after the first release -> second job is skipped as stale!
    # sweep() calls clock() once for evaluated_at, once for reconcile, then once before each release.
    times = iter([NOW, NOW, NOW, NOW + timedelta(seconds=950)])
    snap = _budget({"codex:b": _pool_row("codex:b", used=20.0, reset_hours=60.0, projected_expire_pct=50.0, full_speed=False)}, generated_at=NOW)
    rep = prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: next(times, NOW + timedelta(seconds=950)), notify_fn=prepared_env.notify)
    assert [r["task_id"] for r in rep["released"]] == ["prep-fresh-1"]
    assert any(s["reason"] == "budget_unavailable_or_stale" for s in rep["skipped"])


def test_deadline_expiry_cancels_and_notifies_submitter_and_cancel_cleans_up(prepared_env):
    """Defect class (Points 2 & 8): expired prepared job stays silent or leaves .prepared on disk."""
    _hand_in(task_id="prep-exp", submitter="claude-cto", deadline=DEADLINE)
    expired = prepared_work.expire_due(now=NOW + timedelta(hours=25), notify_fn=prepared_env.notify)
    assert expired == ["prep-exp"]
    assert prepared_work.list_prepared() == []
    rec = store.read("prep-exp")
    assert rec["status"] == "cancelled" and "prepared_deadline_expired" in rec["error"]
    assert any(rcpt == "claude-cto" and "prep-exp" in body for rcpt, body, _k in prepared_env.notices)

    # Cancel cleans up both .prepared and an active .json waiter.
    _hand_in(task_id="prep-can", brief=b"Card: #3584\n\nCancel me.")
    snap = _budget({"codex:b": _pool_row("codex:b", used=20.0, reset_hours=20.0, projected_expire_pct=60.0)})
    prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
    assert len(queue.tickets()) == 1
    cancelled = queue.cancel("prep-can")
    assert cancelled is not None and cancelled["status"] == "cancelled"
    assert queue.tickets() == [] and prepared_work.list_prepared() == []


def test_cli_prepared_flags_keep_advisory_binding_unchanged_and_refuse_disallowed_options(prepared_env, monkeypatch):
    """Defect class (Point 3 & advisory binding): new CLI flags alter existing advisory digests or admit --input-from-task."""
    base = ["dispatch", "--agent", "sol", "--model", CURRENT_SOL, "--task-id", "bind-1", "--prompt", "Inspect."]
    parsed = cli.build_parser().parse_args(base)
    assert not hasattr(parsed, "when") and not hasattr(parsed, "deadline")
    _, _, digest_a = checks.advisory_binding(parsed, b"Inspect.")
    _, _, digest_b = checks.advisory_binding(cli.build_parser().parse_args(base), b"Inspect.")
    assert digest_a == digest_b

    # Refuses --input-from-task on prepared hand-in.
    bad_args = cli.build_parser().parse_args([
        "dispatch", "--agent", "codex", "--model", CURRENT_SOL, "--mode", "read-only",
        "--job-kind", "fact_gathering", "--task-card", "#3584",
        "--when", "expiring", "--deadline", DEADLINE, "--input-from-task", "src:" + "a" * 32,
        "--prompt", "Read it.",
    ])
    with pytest.raises(ValueError, match="prepared_work_refused"):
        prepared_work.handle_cli_hand_in(
            bad_args,
            agent="codex",
            repo_info={"key": "machinery", "github": "agentic-machinery/machinery"},
            task_id="prep-bad-input",
            brief_bytes=b"Read it.",
            raw_argv=[],
            public_card="agentic-machinery/machinery#3584",
            job_kind="fact_gathering",
        )


def test_status_wait_and_rows_follow_launched_prepared_job_through_running_to_done_without_another_sweep(prepared_env):
    """Defect class (F1): stale .prepared shadows answered task record so status stays prepared and wait never finishes."""
    item = _hand_in(task_id="prep-follow", brief=b"Card: #3584\n\nFollow lifecycle.")["ticket"]
    snap = _budget({"codex:b": _pool_row("codex:b", used=20.0, reset_hours=20.0, projected_expire_pct=60.0)})
    rel = prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
    nonce = rel["released"][0]["run_nonce"]
    [ticket] = queue.tickets()

    # Supervisor launches with a live PID (no provider_started_at yet) and waiter exits.
    rec = {
        "schema_version": 2, "task_id": "prep-follow", "run_nonce": nonce, "status": "running",
        "server": "main", "agent": "codex", "model": CURRENT_SOL, "mode": "workspace-write",
        "pid": os.getpid(), "provider_pgid": None, "provider_started_at": None, "usage": None,
        "started_at": store.now(),
    }
    store._write(store.record_path("prep-follow"), rec, exclusive=True)
    (prepared_env.tasks / queue.DIRECTORY / f"{item['key']}.json").unlink()
    assert prepared_work.after_waiter_exit(ticket, now=NOW, notify_fn=prepared_env.notify) == "active"
    assert len(prepared_work.list_prepared()) == 1  # .prepared stays until provider_started_at

    # Even with .prepared still on disk, find(), rows() and taken() defer to the answered record.
    assert queue.find("prep-follow", nonce) is None
    assert queue.taken("prep-follow") is False
    assert all(row["task_id"] != "prep-follow" for row in queue.rows(prepared_env.tasks))

    # Advance to provider_started_at and done WITHOUT another sweep -> worker.wait sees done immediately.
    rec.update(provider_started_at=store.now(), status="done", finished_at=store.now(), duration_s=12)
    store.replace(rec)
    waited_rec, rc = worker.wait("prep-follow", nonce=nonce, timeout=1.0, poll_interval=0.05)
    assert rc == 0 and waited_rec["status"] == "done"


def test_consecutive_sweeps_subtract_prior_unobserved_releases_and_claimed_scopes(prepared_env):
    """Defect class (F2): separate sweeps forget earlier releases, overshooting pool budget and overlapping owned paths."""
    snap = _budget({
        "codex:b": _pool_row("codex:b", verdict="too_slow", used=90.0, reset_hours=60.0, projected_expire_pct=9.0, full_speed=False),
    }, generated_at=NOW)

    # Hand in and sweep five 2-hour jobs (4% each) one at a time -> only 1 releases against the 5% budget.
    released_total: list[str] = []
    for idx in range(5):
        _hand_in(
            task_id=f"prep-seq-{idx}",
            brief=f"Card: #3584\n\nSeq job {idx}.\n".encode(),
            owned_paths=[f"lu_machinery/dispatcher/seq_{idx}.py"],
            max_duration_s=7200,
        )
        rep = prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
        released_total.extend(r["task_id"] for r in rep["released"])
    assert released_total == ["prep-seq-0"]

    # Even after job 0 starts (deleting its .prepared) before snapshot refreshes, a subsequent sweep still counts it.
    first_nonce = prepared_work.find_prepared("prep-seq-0")["run_nonce"]
    store._write(
        store.record_path("prep-seq-0"),
        {
            "schema_version": 2, "task_id": "prep-seq-0", "run_nonce": first_nonce, "status": "running",
            "server": "main", "agent": "codex", "model": CURRENT_SOL, "mode": "workspace-write",
            "pid": os.getpid(), "provider_started_at": _utc_str(NOW + timedelta(seconds=10)),
            "started_at": _utc_str(NOW + timedelta(seconds=5)), "hard_timeout": 7200,
            "account_choice": {"chosen": "b-sub", "source": "explicit", "reason": "prepared expiring codex:b"},
        },
        exclusive=True,
    )
    rep_after_start = prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW + timedelta(seconds=20), notify_fn=prepared_env.notify)
    assert rep_after_start["released"] == []

    # Separate sweeps also respect claimed owned paths of still-active waiters.
    snap_plenty = _budget({"codex:b": _pool_row("codex:b", verdict="too_slow", used=20.0, reset_hours=60.0, projected_expire_pct=60.0, full_speed=False)})
    _hand_in(task_id="prep-ov-1", brief=b"Card: #3584\n\nOverlap 1.", owned_paths=["lu_machinery/dispatcher/shared.py"])
    rep_ov1 = prepared_work.sweep(budget=snap_plenty, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
    assert "prep-ov-1" in [r["task_id"] for r in rep_ov1["released"]]
    _hand_in(task_id="prep-ov-2", brief=b"Card: #3584\n\nOverlap 2.", owned_paths=["lu_machinery/dispatcher/shared.py"])
    rep_ov2 = prepared_work.sweep(budget=snap_plenty, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
    assert rep_ov2["released"] == []
    assert any(s["task_id"] == "prep-ov-2" and s["reason"] == "owned_path_overlap" for s in rep_ov2["skipped"])


def _utc_str(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def test_prepared_waiter_strips_sweeper_run_identity_so_parent_linkage_is_clean(prepared_env, monkeypatch):
    """Defect class (F3): waiter inherits sweeper's task id/trace/turn env and attaches job to an unrelated parent."""
    _hand_in(task_id="prep-env-clean", submitter="seat-B")
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "worker-of-seat-A")
    monkeypatch.setenv("TRACEPARENT", "00-" + "a" * 32 + "-" + "b" * 16 + "-01")
    monkeypatch.setenv("LU_TURN_NONCE", "c" * 32)
    monkeypatch.setenv("LU_RUN_ID", "run-123")
    monkeypatch.setenv("CLAUDE_SESSION_ID", "sess-123")

    snap = _budget({"codex:b": _pool_row("codex:b", used=20.0, reset_hours=20.0, projected_expire_pct=60.0)})
    rep = prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
    assert len(rep["released"]) == 1
    spawned_env = prepared_env.spawned[0].env
    assert spawned_env and "PATH" in spawned_env
    for forbidden in ("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "TRACEPARENT", "LU_TURN_NONCE", "LU_RUN_ID", "CLAUDE_SESSION_ID"):
        assert forbidden not in spawned_env
    # Under the cleaned waiter environment, cli._parent_linkage produces no foreign parent.
    with monkeypatch.context() as mp:
        for key in list(os.environ):
            if key not in spawned_env:
                mp.delenv(key, raising=False)
        assert cli._parent_linkage("prep-env-clean") == {}


def test_live_owned_path_overlap_defers_release_and_raced_overlap_refusal_never_burns_retries(prepared_env):
    """Defect class (F4): ordinary owned-path contention burns crash retries and deletes prepared work before deadline."""
    # 1) Live active writer on the same path causes sweep() to skip release without spawning.
    store._write(
        store.record_path("live-writer"),
        {
            "schema_version": 2, "task_id": "live-writer", "run_nonce": "a" * 32, "status": "running",
            "server": "main", "agent": "codex", "model": CURRENT_SOL, "mode": "workspace-write",
            "repo": "machinery", "owned_paths": ["lu_machinery/dispatcher/prepared_work.py"],
            "pid": os.getpid(), "started_at": store.now(),
        },
        exclusive=True,
    )
    item = _hand_in(task_id="prep-contend", owned_paths=["lu_machinery/dispatcher/prepared_work.py"])["ticket"]
    snap = _budget({"codex:b": _pool_row("codex:b", used=20.0, reset_hours=20.0, projected_expire_pct=60.0)})
    rep = prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
    assert rep["released"] == [] and prepared_env.spawned == []
    assert any(s["task_id"] == "prep-contend" and s["reason"] == "owned_path_overlap" for s in rep["skipped"])

    # Remove the live writer so a raced owned_path_overlap_refused can be simulated across 4 rounds.
    store.record_path("live-writer").unlink()
    for _ in range(4):
        rel = prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
        assert len(rel["released"]) == 1
        tid, nonce = rel["released"][0]["task_id"], rel["released"][0]["run_nonce"]
        (prepared_env.tasks / queue.DIRECTORY / f"{item['key']}.json").unlink()
        store._write(
            store.record_path(tid),
            {
                "schema_version": 2, "task_id": tid, "run_nonce": nonce, "status": "failed",
                "server": "main", "agent": "codex", "model": CURRENT_SOL, "mode": "workspace-write",
                "pid": None, "provider_pgid": None, "provider_started_at": None, "usage": None,
                "never_started_reason": "setup", "error": "owned_path_overlap_refused: live-writer holds path",
                "started_at": store.now(), "finished_at": store.now(),
            },
            exclusive=True,
        )
    # After 4 overlap races, attempts is still 0 and the prepared job is NOT deleted.
    prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
    [still_there] = prepared_work.list_prepared()
    assert still_there["attempts"] == 0 and still_there["task_id"] == "prep-contend"


@pytest.mark.parametrize(
    "extra_flag",
    [
        ["--pinned-head", "a" * 40],
        ["--base", "origin/release"],
        ["--verify-command", "pytest -q"],
        ["--output-schema", "code-review-findings.v1"],
        ["--silence-timeout", "120"],
        ["--full-checkout"],
        ["--sparse-include", "lu_machinery/"],
        ["--input-from-task", "src:" + "a" * 32],
        ["--claude-account", "a"],
        ["--pr", "3599"],
        ["--branch", "agy/feature"],
        ["--server", "peer1"],
        ["--worktree", "/tmp/custom-tree"],
    ],
)
def test_hand_in_allowlist_refuses_unsupported_cli_options(prepared_env, extra_flag):
    """Defect class (F5): hand-in silently accepts options that _launch_argv() drops at launch."""
    parsed = cli.build_parser().parse_args([
        "dispatch", "--agent", "codex", "--model", CURRENT_SOL, "--mode", "read-only",
        "--job-kind", "fact_gathering", "--task-card", "#3584",
        "--when", "expiring", "--deadline", DEADLINE, "--prompt", "Read it.",
        *extra_flag,
    ])
    with pytest.raises(ValueError, match="prepared_work_refused"):
        prepared_work.handle_cli_hand_in(
            parsed,
            agent="codex",
            repo_info={"key": "machinery", "github": "agentic-machinery/machinery"},
            task_id="prep-bad-opt",
            brief_bytes=b"Read it.",
            raw_argv=[],
            public_card="agentic-machinery/machinery#3584",
            job_kind="fact_gathering",
        )


def test_held_prepared_job_expires_past_deadline_without_overwriting_uncertain_record(prepared_env):
    """Defect class (F6): a held prepared job ignores its deadline and stays on disk forever."""
    item = _hand_in(task_id="prep-held-exp", submitter="claude-cto", deadline=DEADLINE)["ticket"]
    snap = _budget({"codex:b": _pool_row("codex:b", used=20.0, reset_hours=20.0, projected_expire_pct=60.0)})
    rel = prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
    nonce = rel["released"][0]["run_nonce"]
    (prepared_env.tasks / queue.DIRECTORY / f"{item['key']}.json").unlink()
    store._write(
        store.record_path("prep-held-exp"),
        {
            "schema_version": 2, "task_id": "prep-held-exp", "run_nonce": nonce, "status": "failed",
            "server": "peer1", "agent": "codex", "model": CURRENT_SOL, "mode": "workspace-write",
            "pid": 12345, "provider_started_at": None, "usage": {"input_tokens": 10},
            "started_at": store.now(), "finished_at": store.now(),
        },
        exclusive=True,
    )
    rep_held = prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
    assert any(r["outcome"] == "held" for r in rep_held["reconciled"])
    assert len(prepared_work.list_prepared()) == 1

    # Past deadline -> .prepared is removed, submitter is notified, and the uncertain record stays intact.
    expired = prepared_work.expire_due(now=NOW + timedelta(hours=25), notify_fn=prepared_env.notify)
    assert expired == ["prep-held-exp"]
    assert prepared_work.list_prepared() == []
    rec = store.read("prep-held-exp")
    assert rec["status"] == "failed" and rec["usage"] == {"input_tokens": 10}
    assert any("deadline" in body and "prep-held-exp" in body for _rcpt, body, _k in prepared_env.notices)


def test_refreshed_too_slow_snapshot_and_hard_timeout_field_keep_charging_running_prepared_work(prepared_env):
    """Defect class (F2 & F8): refreshed too_slow snapshot forgets running prepared burn, or hard_timeout fallback overcharges."""
    running: list[dict[str, Any]] = []
    released_total: list[str] = []
    for idx in range(5):
        t = NOW + timedelta(seconds=60 * idx)
        _hand_in(
            task_id=f"prep-ref-{idx}",
            brief=f"Card: #3584\n\nRefreshed snap job {idx}.\n".encode(),
            owned_paths=[f"lu_machinery/dispatcher/ref_{idx}.py"],
            max_duration_s=7200,
            now=t,
        )
        # Fresh snapshot generated AFTER earlier jobs started, with positive burn and accurate in_flight.
        row = _pool_row(
            "codex:b", verdict="too_slow", used=90.0, reset_hours=60.0,
            projected_expire_pct=9.0, full_speed=False, in_flight=len(running),
        )
        assert row["unspent_headroom"]["burn_pct_per_hour"] > 0.0
        snap = _budget({"codex:b": row}, generated_at=t)
        rep = prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda t=t: t, notify_fn=prepared_env.notify)
        for rel in rep["released"]:
            released_total.append(rel["task_id"])
            rec = {
                "schema_version": 2, "task_id": rel["task_id"], "run_nonce": rel["run_nonce"], "status": "running",
                "server": "main", "agent": "codex", "model": CURRENT_SOL, "mode": "workspace-write",
                "pid": os.getpid(), "provider_started_at": _utc_str(t + timedelta(seconds=5)),
                "started_at": _utc_str(t + timedelta(seconds=5)), "hard_timeout": 7200,
                "account_choice": {"chosen": "b-sub", "source": "explicit", "reason": "prepared expiring codex:b"},
            }
            store._write(store.record_path(rel["task_id"]), rec, exclusive=True)
            running.append(rec)
    assert released_total == ["prep-ref-0"]

    # F8: a 1-hour running prepared job (hard_timeout=3600 -> 2%, NOT 4h fallback 8%) leaves 3% of the 5% cap,
    # allowing one more 1-hour (2%) job to release on a refreshed snapshot.
    running[0]["hard_timeout"] = 3600
    store.replace(running[0])
    # Cancel the 2h leftovers so only our 1h job is ready.
    for item in prepared_work.list_prepared():
        prepared_work.cancel_prepared(item["task_id"])
    t_next = NOW + timedelta(minutes=6)
    _hand_in(
        task_id="prep-1h-second",
        brief=b"Card: #3584\n\nSecond 1h job.\n",
        owned_paths=["lu_machinery/dispatcher/second_1h.py"],
        max_duration_s=3600,
        now=t_next,
    )
    snap_1h = _budget({
        "codex:b": _pool_row(
            "codex:b", verdict="too_slow", used=90.0, reset_hours=60.0,
            projected_expire_pct=9.0, full_speed=False, in_flight=1,
        ),
    }, generated_at=t_next)
    rep_1h = prepared_work.sweep(budget=snap_1h, config=ENABLED_CFG, now_fn=lambda: t_next, notify_fn=prepared_env.notify)
    assert [r["task_id"] for r in rep_1h["released"]] == ["prep-1h-second"]


def test_concurrent_interleaved_sweeps_never_double_release_budget_or_overlapping_paths(prepared_env):
    """Defect class (F2 concurrent): a second sweep running during budget_fn causes both sweeps to release conflicting work."""
    _hand_in(
        task_id="prep-conc-0",
        brief=b"Card: #3584\n\nConcurrent 0.\n",
        owned_paths=["lu_machinery/dispatcher/conc.py"],
        max_duration_s=7200,
    )
    _hand_in(
        task_id="prep-conc-1",
        brief=b"Card: #3584\n\nConcurrent 1.\n",
        owned_paths=["lu_machinery/dispatcher/conc.py"],
        max_duration_s=7200,
    )
    snap = _budget({
        "codex:b": _pool_row("codex:b", verdict="too_slow", used=90.0, reset_hours=60.0, projected_expire_pct=9.0, full_speed=False),
    }, generated_at=NOW)
    inner_reports: list[dict[str, Any]] = []

    def interleaved_budget() -> dict[str, Any]:
        if not inner_reports:
            # Simulate sweep A completing while sweep B is reading the budget outside queue._locked().
            inner_reports.append(
                prepared_work.sweep(budget=snap, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify)
            )
        return snap

    outer_report = prepared_work.sweep(
        budget_fn=interleaved_budget, config=ENABLED_CFG, now_fn=lambda: NOW, notify_fn=prepared_env.notify,
    )
    assert len(inner_reports) == 1
    assert [r["task_id"] for r in inner_reports[0]["released"]] == ["prep-conc-0"]
    assert outer_report["released"] == []
    assert len(queue.tickets()) == 1

"""Host admission for local dispatches (#8645, #2771).

Every record lives under tmp_path; memory and load come from a monkeypatched
probe, never from allocating memory or generating load.
"""

from __future__ import annotations

import fcntl
import io
import json
import math
import os
import re
import threading
import time
import urllib.error
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery import config_layer
from lu_machinery.common import json_depth
from lu_machinery.dispatcher import admission as dispatcher_admission
from lu_machinery.dispatcher import host_admission, pool_pace, pool_selector, queue
from lu_machinery.orchestration import dispatch_admission as adm
from lu_machinery.orchestration import worktree_prep
from tests.helpers.product_tree import configured_roots as configured_roots

_GIB = 1024**3
_LIMITS = adm.Thresholds(max_live_write_workers=2, min_mem_available_gib=3.5, max_load_per_cpu=1.5)


pytestmark = pytest.mark.usefixtures("configured_roots")


def _healthy_probe() -> adm.HostProbe:
    return adm.HostProbe(mem_available_bytes=12 * _GIB, load1=2.0, cpu_count=8, proc_available=True)


def _record(tasks_dir: Path, task_id: str, *, status: str = "running", mode: str = "workspace-write", **fields) -> Path:
    tasks_dir.mkdir(parents=True, exist_ok=True)
    state = {
        "task_id": task_id,
        "status": status,
        "mode": mode,
        "pid": fields.pop("pid", 1000 + len(list(tasks_dir.glob("*.json")))),
        "run_nonce": f"nonce-{task_id}",
        "started_at": fields.pop("started_at", datetime.now(UTC).isoformat()),
        **fields,
    }
    path = tasks_dir / f"{task_id}.json"
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    return path


@pytest.fixture
def probe(monkeypatch):
    current = {"probe": _healthy_probe()}
    monkeypatch.setattr(adm, "probe_host", lambda *_a, **_k: current["probe"])
    return current


def test_cap_reached_is_refused(tmp_path, probe):
    tasks = tmp_path / "tasks"
    _record(tasks, "a", pid=11)
    _record(tasks, "b", pid=12, mode="danger")

    decision = adm.evaluate("workspace-write", tasks, pid_alive=lambda _pid: True, thresholds=_LIMITS)

    assert not decision.admitted
    assert decision.live_task_ids == ("a", "b")
    [failure] = decision.failures
    assert "live write workers 2/2 reached the cap (DISPATCH_MAX_LIVE_WRITE_WORKERS=2)" in failure
    assert "--force-admission" in decision.refusal_line()


@pytest.mark.parametrize("local_count", [3, 6])
def test_placed_writers_use_their_meter_but_not_local_write_slots(tmp_path, probe, local_count):
    tasks = tmp_path / "tasks"
    local_ids = tuple(f"local-{i}" for i in range(local_count))
    for task_id in local_ids:
        _record(tasks, task_id, placement={"server": "main"})
    peer = dict(placement={"server": "peer"}, agent="codex", codex_account="b-sub")
    for i in range(3):
        _record(tasks, f"running-{i}", **peer)
    _record(tasks, "starting", status="spawning", **peer)
    _record(tasks, "reserved", status="spawning", pid=None, **peer)
    _record(tasks, "finished", status="done", **peer)
    _record(tasks, "missing-pid", status="running", pid=None, **peer)
    limits = replace(_LIMITS, max_live_write_workers=6, min_meter_launch_interval_s=0,
                     max_live_write_workers_per_meter=5, max_live_write_workers_per_meter_unknown=5)

    # Use a non-spend_down meter (claude:a): codex:a is spend_down: true in pool_pace.yaml and fails closed on budget=None.
    decision = adm.evaluate("workspace-write", tasks, thresholds=limits, pid_alive=lambda _: True, meter="claude:a")
    assert decision.admitted is (local_count < 6)
    assert decision.live_task_ids == decision.live_worker_ids == local_ids
    record = decision.to_record()
    assert (record["live_write_workers"], record["placed_write_workers"]) == (local_count, 5)
    if not decision.admitted:
        assert "live write workers 6/6 reached the cap" in decision.refusal_line()
        assert "6 writers here, 5 placed elsewhere" in decision.refusal_line()

    blocked = adm.evaluate("workspace-write", tasks, thresholds=limits, pid_alive=lambda _: True, meter="codex:b",
                           placed=True)
    assert blocked.meter_refused and blocked.to_record()["meter_live_write_workers"] == 5


def test_placed_writer_cannot_trigger_a_local_scaler_increase(tmp_path, probe, monkeypatch):
    tasks = tmp_path / "tasks"
    _record(tasks, "reader", mode="read-only", placement={"server": "peer"})
    _record(tasks, "writer", mode="danger", placement={"server": "peer"})
    limits = replace(_LIMITS, write_scaler=adm.WriteScalerConfig(1, 2, 30))
    monkeypatch.setattr(adm, "_write_scaler_signals", lambda *_: ({}, "headroom"))
    decision = adm.evaluate("workspace-write", tasks, thresholds=limits, pid_alive=lambda _: True,
                            update_write_limit=True)
    assert decision.write_scaler["reason"] == "capacity_available"
    assert decision.write_scaler["inputs"]["live_write_workers"] == 0
    assert decision.to_record()["placed_write_workers"] == 1


def test_fixed_meter_ceiling_defers_only_the_meter_at_its_limit(tmp_path, probe):
    """Defect class: a full meter admits another write or blocks a different account."""
    tasks = tmp_path / "tasks"
    now = datetime.now(UTC)
    _record(tasks, "codex-b", agent="codex", codex_account="b-sub")
    limits = adm.load_thresholds({
        "DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER": "1",
        "DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER_UNKNOWN": "5",
        "DISPATCH_MIN_METER_LAUNCH_INTERVAL_S": "0",
    })
    blocked = adm.evaluate("workspace-write", tasks, thresholds=limits,
                           pid_alive=lambda _pid: True, meter="codex:b", now=now)
    # Use a non-spend_down meter (claude:a) to exercise the unknown-budget fixed cap alongside codex:b.
    admitted = adm.evaluate("workspace-write", tasks, thresholds=limits,
                            pid_alive=lambda _pid: True, meter="claude:a", now=now)

    assert not blocked.admitted
    assert blocked.meter is not None and blocked.meter.defer == adm.MeterDefer.CAP
    assert blocked.meter.cap == 1
    assert blocked.meter.telemetry == "unavailable:no_budget"
    assert "meter codex:b: live write workers 1/1 (effective cap 1, telemetry=unavailable:no_budget)" in blocked.refusal_line()
    assert "subscription_meter_defer=cap" in blocked.refusal_line()
    assert admitted.admitted
    assert "meter claude:a: live write workers 0/1 (effective cap 1, telemetry=unavailable:no_budget)" in admitted.summary()


def test_meter_cadence_measures_from_the_last_launch_even_if_it_finished(tmp_path, probe):
    """Defect class: a meter relaunches inside its minimum interval."""
    tasks = tmp_path / "tasks"
    now = datetime.now(UTC)
    _record(tasks, "finished", status="done", agent="claude", started_at=now.isoformat())
    # A refusal does not extend the interval.
    _record(tasks, "refused", status="failed", agent="claude", never_started_reason="admission_capacity",
            started_at=(now + timedelta(seconds=4)).isoformat())
    limits = replace(_LIMITS, min_meter_launch_interval_s=5)
    blocked = adm.evaluate("workspace-write", tasks, thresholds=limits, meter="claude:a",
                           now=now + timedelta(seconds=4))
    admitted = adm.evaluate("workspace-write", tasks, thresholds=limits, meter="claude:a",
                            now=now + timedelta(seconds=5))

    assert not blocked.admitted
    assert blocked.meter is not None and blocked.meter.defer == adm.MeterDefer.CADENCE
    assert "launch interval 5s, subscription_meter_defer=cadence (retry in 1.00s)" in blocked.refusal_line()
    assert admitted.admitted


def test_meter_exhaustion_defers_and_unknown_usage_keeps_fixed_cap(tmp_path, probe, monkeypatch):
    """Defect class: throttled or depleted meters admit writes, stale readings trigger quota denials, or unknown usage gets full cap."""
    tasks = tmp_path / "tasks"
    now = datetime.now(UTC)
    limits = replace(adm.load_thresholds({}), max_live_write_workers=10, min_meter_launch_interval_s=0)
    assert limits.max_live_write_workers_per_meter == 8
    assert limits.max_live_write_workers_per_meter_unknown == 2
    for index in range(8):
        _record(tasks, f"worker-{index}", agent="codex", codex_account="b-sub")

    def decide(row, *, stale=False, generated_at=None, meter="codex:b", extra=None):
        budget = {
            "diagnostics": {"stale": stale, "data_age_s": 1200 if stale else 0},
            "generated_at": now.isoformat() if generated_at is None else generated_at,
            "codex_accounts": {"codex:b": row},
            **(extra or {}),
        }
        return adm.evaluate("workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
                            meter=meter, meter_budget=budget, now=now)

    recent_rl = (now - timedelta(seconds=60)).isoformat()
    expired_rl = (now - timedelta(seconds=899)).isoformat()
    boundary_rl = (now - timedelta(seconds=300)).isoformat()
    for row, reason in (
        ({"status": "rate_limited", "runtime": {"last_rate_limited_at": recent_rl}}, "rate_limited"),
        ({"status": "cool", "runtime": {"rate_limited": 1, "last_rate_limited_at": recent_rl}}, "rate_limited"),
        ({"status": "cool", "freshness": "fresh", "age_s": 0, "remaining_pct": 0.99}, "near_cap"),
        ({"status": "cool", "freshness": "fresh", "age_s": 0, "remaining_pct": 0}, "exhausted"),
    ):
        decision = decide(row)
        assert not decision.admitted
        assert f"subscription_meter_defer={reason}" in decision.refusal_line()

    # Expired or unattributed Monitor runtime vetoes do not trigger rate_limited deferral.
    empty_tasks = tmp_path / "empty-tasks"
    for rt_row in (
        {"status": "cool", "freshness": "fresh", "age_s": 0, "remaining_pct": 50,
         "runtime": {"rate_limited": 1, "headroom_blocked": True, "last_rate_limited_at": expired_rl}},
        {"status": "cool", "freshness": "fresh", "age_s": 0, "remaining_pct": 50,
         "runtime": {"rate_limited": 1, "last_rate_limited_at": boundary_rl}},
        {"status": "cool", "freshness": "fresh", "age_s": 0, "remaining_pct": 50,
         "runtime": {"rate_limited": 1}},
    ):
        result = adm.evaluate(
            "workspace-write", empty_tasks, thresholds=limits, pid_alive=lambda _pid: True,
            meter="codex:b",
            meter_budget={"generated_at": now.isoformat(), "codex_accounts": {"codex:b": rt_row}},
            now=now,
        )
        assert result.admitted
        assert result.meter is not None and result.meter.telemetry == "fresh" and result.meter.cap == 8

    # Quota denials apply only to verified fresh readings; stale/unverified rows use the reduced cap.
    for unverified in (
        {"status": "near_cap", "remaining_pct": 0},
        {"status": "exhausted", "freshness": "fresh", "age_s": 0, "stale": True, "remaining_pct": 0},
        {"status": "exhausted", "freshness": "fresh", "age_s": 900, "remaining_pct": 0},
    ):
        result = adm.evaluate(
            "workspace-write", empty_tasks, thresholds=limits, pid_alive=lambda _pid: True,
            meter="codex:b",
            meter_budget={"generated_at": now.isoformat(), "codex_accounts": {"codex:b": unverified}},
            now=now,
        )
        assert result.admitted
        assert result.meter is not None and result.meter.cap == 2 and result.meter.telemetry != "fresh"

    # Cached row age includes elapsed snapshot time; invalid/expired snapshot timestamps degrade to unknown cap.
    aged_ok = adm.evaluate(
        "workspace-write", empty_tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="codex:b",
        meter_budget={
            "generated_at": (now - timedelta(seconds=500)).isoformat(),
            "codex_accounts": {"codex:b": {"status": "cool", "freshness": "fresh", "age_s": 399, "remaining_pct": 50}},
        },
        now=now,
    )
    assert aged_ok.admitted and aged_ok.meter is not None and aged_ok.meter.telemetry == "fresh" and aged_ok.meter.cap == 8
    aged_stale = adm.evaluate(
        "workspace-write", empty_tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="codex:b",
        meter_budget={
            "generated_at": (now - timedelta(seconds=500)).isoformat(),
            "codex_accounts": {"codex:b": {"status": "cool", "freshness": "fresh", "age_s": 400, "remaining_pct": 0}},
        },
        now=now,
    )
    assert aged_stale.admitted and aged_stale.meter is not None
    assert aged_stale.meter.telemetry == "stale:probe_age_exceeded" and aged_stale.meter.cap == 2
    for bad_ts, expected_tel in (
        ("", "unavailable:snapshot_timestamp_missing"),
        ("not-a-timestamp", "unavailable:snapshot_timestamp_invalid"),
        ((now + timedelta(seconds=5)).isoformat(), "unavailable:snapshot_timestamp_invalid"),
        ((now - timedelta(seconds=900)).isoformat(), "stale:snapshot_expired"),
    ):
        bad_result = adm.evaluate(
            "workspace-write", empty_tasks, thresholds=limits, pid_alive=lambda _pid: True,
            meter="codex:b",
            meter_budget={
                "generated_at": bad_ts,
                "codex_accounts": {"codex:b": {"status": "cool", "freshness": "fresh", "age_s": 0, "remaining_pct": 50}},
            },
            now=now,
        )
        assert bad_result.admitted and bad_result.meter is not None
        assert bad_result.meter.telemetry == expected_tel and bad_result.meter.cap == 2

    # AGY Claude/GPT does not inherit Gemini's fresh label when its own window is absent.
    gemini_without_cg = {
        "generated_at": now.isoformat(),
        "agents": {"gemini": {"status": "cool", "freshness": "fresh", "age_s": 10, "remaining_pct": 70}},
    }
    agy_missing_cg = adm.evaluate(
        "workspace-write", empty_tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="agy:claude_gpt", meter_budget=gemini_without_cg, now=now,
    )
    assert agy_missing_cg.admitted and agy_missing_cg.meter is not None
    assert agy_missing_cg.meter.telemetry == "unavailable:allowance_missing" and agy_missing_cg.meter.cap == 2
    gemini_with_cg = {
        "generated_at": now.isoformat(),
        "agents": {
            "gemini": {
                "status": "cool", "freshness": "fresh", "age_s": 10, "remaining_pct": 70,
                "claude_gpt_windows": {"five_hour": {"remaining_pct": 100}, "weekly": {"remaining_pct": 0}},
            },
        },
    }
    agy_exhausted_cg = adm.evaluate(
        "workspace-write", empty_tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="agy:claude_gpt", meter_budget=gemini_with_cg, now=now,
    )
    assert not agy_exhausted_cg.admitted and agy_exhausted_cg.meter is not None
    assert agy_exhausted_cg.meter.telemetry == "fresh" and agy_exhausted_cg.meter.defer == adm.MeterDefer.EXHAUSTED

    # AGY Monitor runtime vetoes require attributable single-group model membership within 300s (F5).
    for agy_models, expected_cg, expected_gem in (
        (["claude-opus-5-6"], adm.MeterDefer.RATE_LIMITED, None),
        (["gemini-4-neon-high"], None, adm.MeterDefer.RATE_LIMITED),
        (["claude-opus-5-6", "gemini-4-neon-high"], None, None),
        ([], None, None),
        ([None], None, None),
    ):
        agy_rl_budget = {
            "generated_at": now.isoformat(),
            "agents": {
                "gemini": {
                    "status": "cool", "freshness": "fresh", "age_s": 10, "remaining_pct": 70,
                    "claude_gpt_windows": {"five_hour": {"remaining_pct": 80}, "weekly": {"remaining_pct": 80}},
                    "runtime": {
                        "rate_limited": 1, "headroom_blocked": True,
                        "last_rate_limited_at": recent_rl, "models_rate_limited": agy_models,
                    },
                },
            },
        }
        cg_res = adm.evaluate("workspace-write", empty_tasks, thresholds=limits, pid_alive=lambda _pid: True,
                              meter="agy:claude_gpt", meter_budget=agy_rl_budget, now=now)
        gem_res = adm.evaluate("workspace-write", empty_tasks, thresholds=limits, pid_alive=lambda _pid: True,
                               meter="agy:gemini", meter_budget=agy_rl_budget, now=now)
        assert cg_res.meter is not None and cg_res.meter.defer == expected_cg
        assert gem_res.meter is not None and gem_res.meter.defer == expected_gem

    # Grok+Cursor requires verified bindings and BOTH components fresh with usable allowance (F3/F4).
    verified_gc = {
        "generated_at": now.isoformat(),
        "agents": {
            "grok": {"status": "cool", "freshness": "fresh", "age_s": 10, "remaining_pct": 50},
            "cursor": {"status": "cool", "freshness": "fresh", "age_s": 15, "remaining_pct": 60},
        },
    }
    gc_fresh = adm.evaluate(
        "workspace-write", empty_tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="grok+cursor", meter_budget=verified_gc, now=now,
    )
    assert gc_fresh.admitted and gc_fresh.meter is not None and gc_fresh.meter.telemetry == "fresh" and gc_fresh.meter.cap == 8
    unverified_gc = {
        "generated_at": now.isoformat(),
        "agents": {
            "grok": {"status": "cool", "freshness": "fresh", "age_s": 10, "remaining_pct": 50},
            "cursor": {"status": "need_login"},
        },
    }
    gc_unverified = adm.evaluate(
        "workspace-write", empty_tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="grok+cursor", meter_budget=unverified_gc, now=now,
    )
    assert gc_unverified.admitted and gc_unverified.meter is not None
    assert gc_unverified.meter.telemetry == "unavailable:binding_unverified" and gc_unverified.meter.cap == 2

    # F3: fresh Grok + unavailable Cursor (even with status=near_cap) must not report fresh or trigger quota refusal.
    gc_mixed_unavail = {
        "generated_at": now.isoformat(),
        "agents": {
            "grok": {"status": "cool", "freshness": "fresh", "age_s": 10, "remaining_pct": 60},
            "cursor": {"status": "near_cap", "freshness": "unavailable"},
        },
    }
    gc_f3 = adm.evaluate(
        "workspace-write", empty_tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="grok+cursor", meter_budget=gc_mixed_unavail, now=now,
    )
    assert gc_f3.admitted and gc_f3.meter is not None
    assert gc_f3.meter.telemetry == "unavailable:probe_unavailable" and gc_f3.meter.cap == 2

    # F4: malformed non-scalar login_state or deeply nested metadata degrades safely without raising,
    # and preserves independent local rate-limit vetoes.
    nested: dict[str, object] = {}
    cursor_node = nested
    for _ in range(400):
        nxt: dict[str, object] = {}
        cursor_node["deep"] = nxt
        cursor_node = nxt
    gc_deep = {
        "generated_at": now.isoformat(),
        "agents": {
            "grok": {"status": "cool", "freshness": "fresh", "age_s": 10, "remaining_pct": 50,
                     "codexbar": {"freshness": "fresh", "age_s": 10, "extra": nested}},
            "cursor": {"status": "cool", "freshness": "fresh", "age_s": 15, "remaining_pct": 60},
        },
    }
    gc_deep_res = adm.evaluate(
        "workspace-write", empty_tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="grok+cursor", meter_budget=gc_deep, now=now,
    )
    assert gc_deep_res.admitted and gc_deep_res.meter is not None and gc_deep_res.meter.telemetry == "fresh"
    gc_malformed = {
        "generated_at": now.isoformat(),
        "agents": {
            "grok": {"status": "cool", "login_state": ["NEED_LOGIN"], "freshness": "fresh", "age_s": 10, "remaining_pct": 50},
            "cursor": {"status": "cool", "freshness": "fresh", "age_s": 15, "remaining_pct": 60},
        },
    }
    gc_bad_res = adm.evaluate(
        "workspace-write", empty_tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="grok+cursor", meter_budget=gc_malformed, now=now,
    )
    assert gc_bad_res.admitted and gc_bad_res.meter is not None
    assert gc_bad_res.meter.telemetry == "unavailable:invalid_budget" and gc_bad_res.meter.cap == 2
    rl_tasks = tmp_path / "gc-rl-tasks"
    _record(rl_tasks, "grok-rl", status="rate_limited", agent="grok", finished_at=now.isoformat())
    gc_bad_rl = adm.evaluate(
        "workspace-write", rl_tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="grok+cursor", meter_budget=gc_malformed, now=now,
    )
    assert not gc_bad_rl.admitted and gc_bad_rl.meter is not None
    assert gc_bad_rl.meter.telemetry == "unavailable:invalid_budget" and gc_bad_rl.meter.defer == adm.MeterDefer.RATE_LIMITED

    # Fresh reading with 8 live hits cap 8; aggregate stale flag does not lower a fresh meter's cap;
    # missing row drops to unknown cap 2.
    fresh = {"status": "cool", "freshness": "fresh", "age_s": 0, "remaining_pct": 20}
    for result, expected_cap in ((decide({}), 2), (decide(fresh, stale=True), 8), (decide(fresh), 8)):
        assert not result.admitted
        assert result.meter is not None and result.meter.cap == expected_cap
        assert result.meter.defer == adm.MeterDefer.CAP

    _record(tasks, "claude-b-limited", status="rate_limited", agent="claude", claude_account="b",
            finished_at=now.isoformat())
    for account, expected in (("b", adm.MeterDefer.RATE_LIMITED), ("a", None)):
        result = adm.evaluate("workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
                              meter=f"claude:{account}", now=now)
        assert result.meter is not None and result.meter.defer == expected
        assert result.admitted == (expected is None)

    def overdeep_budget():
        return json_depth.loads("[" * 600 + "]" * 600, max_depth=512)

    monkeypatch.setattr(pool_selector, "read_budget", overdeep_budget)
    monkeypatch.setattr(host_admission, "tasks_dir", lambda: tmp_path / "overdeep-tasks")
    monkeypatch.setattr(adm, "load_thresholds", lambda: limits)
    spec = SimpleNamespace(mode="workspace-write", agent="codex", model="gpt-6.2-sol",
                           claude_account=None, codex_account="b-sub")
    result = host_admission.check(spec.mode, dry_run=True, disk_guard=False, spec=spec)
    assert result.admitted
    assert "meter codex:b: live write workers 0/2 (effective cap 2, telemetry=unavailable:invalid_budget)" in result.summary()

    # Monitor HTTP errors and timeouts map to typed unavailable reasons.
    def _raise(exc):
        def _fn():
            raise exc
        return _fn

    assert host_admission._monitor_json(_raise(urllib.error.HTTPError("http://x", 403, "Forbidden", {}, io.BytesIO()))) == (None, "http_403")
    assert host_admission._monitor_json(_raise(urllib.error.HTTPError("http://x", 503, "Warming", {}, io.BytesIO()))) == (None, "http_503")
    assert host_admission._monitor_json(_raise(urllib.error.URLError(TimeoutError("timed out")))) == (None, "timeout")
    assert host_admission._monitor_json(_raise(ConnectionRefusedError("refused"))) == (None, "unreachable")


@pytest.mark.parametrize(
    ("pace_reason", "weekly", "session", "expected"),
    [
        ("cto_reserve", 40.0, 10.0, None),
        (None, 14.0, 90.0, adm.MeterDefer.CTO_RESERVE),
    ],
    ids=["refilled-weekly-low-session", "weekly-at-reserve-high-session"],
)
def test_admission_judges_cto_reserve_on_the_weekly_reading(pace_reason, weekly, session, expected):
    """Defect class: admission judges the CTO reserve from a non-weekly reading.

    The account's own weekly ``left_pct`` decides over Monitor's pool verdict; the five-hour
    window is neither the reserve floor nor a reason to fall back to that verdict.
    """
    now = datetime(2026, 12, 2, 13, 34, tzinfo=UTC)
    pool = {"pool": "claude:a", "cto_reserve_pct": 15.0, "pace_reason": pace_reason}
    budget = {
        "generated_at": now.isoformat(),
        "pools": {"claude:a": pool},
        "claude_accounts": {"claude:a": {
            "status": "ok", "stale": False, "age_s": 30.0, "updated": (now - timedelta(seconds=30)).isoformat(),
            "weekly": {"left_pct": weekly}, "session5h": {"left_pct": session},
        }},
    }
    assert adm._meter_defer("claude:a", budget, now) == ("fresh", expected)


@pytest.mark.parametrize("mode", ["workspace-write", "read-only"])
def test_conserve_plan_holds_every_grok_and_cursor_dispatch(tmp_path, probe, monkeypatch, mode):
    """Defect classes: a drain-plan closure looked up under the meter name instead of its pool id
    (meter ``grok+cursor``, pool ``grok``) never holds that meter; a Grok/Cursor read-only dispatch
    never reads the budget or skips the closure; a recent rate limit replaces the conserve reason; the
    read-only hold reaches another conserved pool, whose read-only work stays open.
    """
    now = datetime.now(UTC)
    tasks = tmp_path / "tasks"
    _record(tasks, "grok-limited", status="rate_limited", agent="grok", pid=None,
            finished_at=(now - timedelta(seconds=60)).isoformat())
    budget = {"generated_at": now.isoformat(), "pools": {
        "grok": {"pool": "grok", "conserve": True, "status": "near_cap", "target_reason": "plan"},
        "codex:a": {"pool": "codex:a", "conserve": True, "status": "near_cap", "target_reason": "plan"},
    }}
    monkeypatch.setattr(pool_selector, "read_budget", lambda: budget)
    limits = replace(_LIMITS, min_meter_launch_interval_s=0)

    def decide(agent):
        spec = SimpleNamespace(agent=agent, model=None, mode=mode, claude_account=None, codex_account=None)
        meter, served, error = host_admission._meter_budget(spec)
        return served, adm.evaluate(
            mode, tasks, pid_alive=lambda _pid: True, thresholds=limits,
            meter=meter, meter_budget=served, meter_budget_error=error, now=now,
        )

    for agent in ("grok", "cursor"):
        served, held = decide(agent)
        assert served is budget, agent
        assert not held.admitted and held.meter_refused, agent
        assert held.meter is not None and held.meter.defer == adm.MeterDefer.CONSERVE
        assert "subscription_meter_defer=conserve (pool grok is closed by its bound drain plan" in held.refusal_line()
    served, codex = decide("codex")
    if mode == "read-only":
        assert served is None and codex.meter is None and not any("conserve" in f for f in codex.failures)
    else:
        assert codex.meter is not None and codex.meter.defer == adm.MeterDefer.CONSERVE


def _line_budget(now, *, meter="codex:b", used=40.0, elapsed_h=42.0, generated=None, **row):
    """Monitor's row of a week that began ``elapsed_h`` hours ago; 42 hours in, its even line is at 25%."""
    start = now - timedelta(hours=elapsed_h)
    return {"generated_at": (generated or now).isoformat(), "pools": {meter: {
        "status": "cool", "used_pct": used, "window_started_at": start.isoformat(),
        "weekly_resets_at": (start + timedelta(hours=168)).isoformat(), "target_reason": "reset", **row}}}


@pytest.mark.parametrize(("mode", "placed"), [("workspace-write", False), ("read-only", False), ("workspace-write", True),
                                               ("read-only", True)])
def test_ordinary_work_waits_until_the_even_line_of_its_account_catches_up(tmp_path, probe, mode, placed):
    """Defect class: new writing or reading work keeps starting on an account that is already ahead of its even line."""
    now = datetime.now(UTC).replace(microsecond=0)

    def decide(used, *, at=now, keeps_line=True):
        return adm.evaluate(mode, tmp_path / "tasks", thresholds=_LIMITS, now=at, meter="codex:b", placed=placed,
                            meter_budget={**_line_budget(now, used=used), "generated_at": at.isoformat()},
                            keeps_line=keeps_line)

    held = decide(40.0)
    opens = now + timedelta(hours=(40 - 1 - 25) * 1.68)  # one point of the week is 1.68 hours
    assert not held.admitted and held.limits_hit == ("subscription",)
    record = held.to_record()
    assert (record["meter_defer"], record["meter_line"]["used_pct"], record["meter_line"]["line_pct"]) == ("ahead_of_line", 40.0, 25.0)
    assert datetime.fromisoformat(record["meter_line"]["starts_at"]) == opens.replace(microsecond=0)
    assert "even line at 25%" in held.refusal_line() and "--pace-override" in held.refusal_line()
    # It opens by itself at that moment, one point of slack is no wait, and other work is not held.
    assert decide(40.0, at=opens + timedelta(seconds=1)).admitted
    assert decide(26.0).admitted and not decide(26.5).admitted
    assert decide(40.0, keeps_line=False).admitted


@pytest.mark.parametrize(("row", "expected"), [
    ({"used": 40.0, "elapsed_h": 145.0}, None),  # behind its line
    ({"used": 94.0, "elapsed_h": 145.0}, None),  # its last day: what is left is lost at the reset
    ({"used": 96.0, "elapsed_h": 145.0}, 95 * 1.68),  # the last day, but nothing is left to spend down
    ({"used": 93.0, "elapsed_h": 140.0}, 144.0),  # the last day begins before the line catches up
    ({"used": 30.0, "elapsed_h": 42.0, "spend_down": True}, None),  # spends bought credits
    # An operator's plan to finish by a deadline: 42 of 84 hours are over, so 40% is behind it.
    ({"used": 40.0, "elapsed_h": 42.0, "deadline_h": 84.0}, None),
    ({"used": 60.0, "elapsed_h": 42.0, "deadline_h": 84.0}, 59 * 0.84),
], ids=["behind", "last day", "last day, used up", "last day comes first", "credits", "behind its plan", "ahead of its plan"])
def test_the_even_line_keeps_the_standing_orders(row, expected):
    """Defect class: the wait lasts into the last day, holds a pool that spends credits, or defeats a drain plan's deadline.

    ``expected``: the hour of the window in which ordinary work starts again; None when it may start now.
    """
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    start = now - timedelta(hours=row["elapsed_h"])
    fields = dict(row)
    if (deadline_h := fields.pop("deadline_h", None)) is not None:
        fields["drain_deadline_at"] = (start + timedelta(hours=deadline_h)).isoformat()
    starts_at = pool_pace.line(_line_budget(now, **fields)["pools"]["codex:b"], now)["starts_at"]
    assert (None if starts_at is None else (datetime.fromisoformat(starts_at) - start).total_seconds() / 3600) == (
        None if expected is None else pytest.approx(expected, abs=0.001))


def test_a_missing_or_old_reading_holds_nobody_and_names_its_reason(tmp_path, probe):
    """Defect class: a Monitor or meter outage stops all work, or starts it without a word why the line was not kept."""
    now = datetime.now(UTC)
    stale = {"status": "unknown", "pace_reason": "stale_reading", "used": None}
    for budget, reason in (
        (None, "budget_unreadable"), (_line_budget(now, generated=now - timedelta(hours=1)), "budget_stale"),
        (_line_budget(now, **stale), "stale_reading"), (_line_budget(now, window_started_at=None), "no_window"),
        ({"generated_at": now.isoformat(), "pools": {}}, "no_reading"),
    ):
        for mode in ("workspace-write", "read-only"):
            decision = adm.evaluate(mode, tmp_path / "tasks", thresholds=_LIMITS, now=now, meter="codex:b",
                                    meter_budget=budget, keeps_line=True)
            assert decision.admitted, (reason, mode)
            assert decision.to_record()["meter_line"] == {"unknown": reason, "starts_at": None}


def test_a_reader_reads_its_account_only_as_ordinary_work(monkeypatch, tmp_path, probe):
    """Defect class: the full check of a reading task never reads the budget, so the line cannot hold it."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setattr(adm, "load_thresholds", lambda *_a, **_k: _LIMITS)
    monkeypatch.setattr(pool_selector, "read_budget", lambda: _line_budget(datetime.now(UTC)))
    spec = SimpleNamespace(mode="read-only", agent="codex", model="gpt-6.2-sol", claude_account=None, codex_account="b-sub")
    assert host_admission.check(spec.mode, dry_run=True, disk_guard=False, spec=spec).admitted
    with pytest.raises(host_admission.Refused) as held:
        host_admission.check(spec.mode, dry_run=True, disk_guard=False, spec=spec, keeps_line=True)
    assert held.value.admission_record["meter_defer"] == "ahead_of_line"
    # The reservation decides again on its own reading: the account may have run ahead since the first check.
    decision = adm.evaluate("read-only", tmp_path / "tasks", thresholds=_LIMITS)
    with pytest.raises(host_admission.Refused) as late, host_admission.reserve(
            "late", "read-only", decision, agent="codex", disk_guard=lambda: False, spec=spec, keeps_line=True):
        pytest.fail("a start ahead of the line got its slot")
    assert late.value.admission_record["meter_defer"] == "ahead_of_line"


def test_stale_lane_does_not_disable_another_meters_quota_deferral(tmp_path, probe):
    """Defect class: one lane's stale row or global diagnostics.stale disables another meter's quota deferral."""
    tasks = tmp_path / "tasks"
    now = datetime.now(UTC)
    limits = replace(adm.load_thresholds({}), max_live_write_workers=10, min_meter_launch_interval_s=0)
    budget = {
        "diagnostics": {"stale": True, "data_age_s": 1400},
        "generated_at": (now - timedelta(seconds=1200)).isoformat(),
        "claude_accounts": {
            "claude:a": {
                "status": "ok", "stale": False, "age_s": 45.0,
                "updated": (now - timedelta(seconds=45)).isoformat(),
                "weekly": {"left_pct": 0.0}, "session5h": {"left_pct": 50.0},
            },
        },
        "agents": {
            "grok": {"status": "exhausted", "freshness": "stale_last_good", "stale": True, "age_s": 1400, "remaining_pct": 0.0},
            "cursor": {"status": "cool", "freshness": "fresh", "age_s": 20, "remaining_pct": 50.0},
        },
    }
    # Claude account rows are refreshed on serve and defer even when cached snapshot and another lane are stale.
    claude_a = adm.evaluate(
        "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="claude:a", meter_budget=budget, now=now,
    )
    assert not claude_a.admitted
    assert claude_a.meter is not None
    assert claude_a.meter.telemetry == "fresh"
    assert claude_a.meter.cap == 8
    assert claude_a.meter.defer == adm.MeterDefer.EXHAUSTED

    # With a fresh snapshot timestamp, fresh non-spend_down codex:b still defers despite grok being stale and diagnostics.stale=True.
    budget_fresh_snap = {
        **budget,
        "generated_at": (now - timedelta(seconds=30)).isoformat(),
        "codex_accounts": {
            "codex:b": {"status": "near_cap", "freshness": "fresh", "stale": False, "age_s": 30, "remaining_pct": 0.99},
        },
    }
    codex_b = adm.evaluate(
        "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="codex:b", meter_budget=budget_fresh_snap, now=now,
    )
    assert not codex_b.admitted
    assert codex_b.meter is not None
    assert codex_b.meter.telemetry == "fresh"
    assert codex_b.meter.defer == adm.MeterDefer.NEAR_CAP

    # Exactly 1% remains eligible even when the producer labels it near_cap.
    budget_fresh_snap["codex_accounts"]["codex:b"]["remaining_pct"] = 1.0
    codex_b = adm.evaluate(
        "workspace-write", tasks, thresholds=limits, meter="codex:b", meter_budget=budget_fresh_snap, now=now,
    )
    assert codex_b.admitted and codex_b.meter is not None
    assert codex_b.meter.telemetry == "fresh" and codex_b.meter.defer is None

    # The stale grok+cursor meter itself does not apply quota denials and falls back to the unknown cap.
    gc = adm.evaluate(
        "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="grok+cursor", meter_budget=budget_fresh_snap, now=now,
    )
    assert gc.admitted
    assert gc.meter is not None
    assert gc.meter.telemetry == "stale:probe_stale"
    assert gc.meter.cap == 2

    # F2: Monitor's serve-time aggregate staleness withdrawal (_aged_routing_budget + _public_routing_budget)
    # must not turn two fresh, healthy Grok/Cursor rows into binding_unverified, while genuinely unhealthy
    # or non-withdrawn ineligible rows stay unverified.
    from lu_machinery.api import state_router

    raw_withdrawn = {
        "generated_at": (now - timedelta(seconds=10)).isoformat(),
        "diagnostics": {"stale": True, "data_age_s": 1200.0, "stale_threshold_s": 900},
        "recommendation": {"primary_agent_for_code": "codex", "warnings": []},
        "ranked_by_headroom": [{"lane": "cursor", "status": "cool"}],
        "agents": {
            "grok": {"status": "cool", "eligible": True, "freshness": "fresh", "age_s": 10.0, "remaining_pct": 0.0,
                     "health": {"healthy": True, "eligible": True}},
            "cursor": {"status": "cool", "eligible": True, "freshness": "fresh", "age_s": 10.0, "remaining_pct": 0.0,
                       "health": {"healthy": True, "eligible": True}},
        },
    }
    projected = state_router._public_routing_budget(
        state_router._aged_routing_budget(raw_withdrawn, 5.0, claude_fields={})
    )
    gc_withdrawn = adm.evaluate(
        "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="grok+cursor", meter_budget=projected, now=now,
    )
    assert not gc_withdrawn.admitted and gc_withdrawn.meter is not None
    assert gc_withdrawn.meter.telemetry == "fresh" and gc_withdrawn.meter.defer == adm.MeterDefer.EXHAUSTED

    # A fresh Cursor Auto label cannot veto the shared meter's numeric allowance.
    raw_withdrawn["agents"]["grok"]["remaining_pct"] = 6.0
    raw_withdrawn["agents"]["cursor"].update(status="near_cap", status_source="cursor_auto", remaining_pct=5.9)
    projected = state_router._public_routing_budget(
        state_router._aged_routing_budget(raw_withdrawn, 5.0, claude_fields={})
    )
    gc_with_allowance = adm.evaluate(
        "workspace-write", tasks, thresholds=limits, meter="grok+cursor", meter_budget=projected, now=now,
    )
    assert gc_with_allowance.admitted and gc_with_allowance.meter is not None
    assert gc_with_allowance.meter.telemetry == "fresh" and gc_with_allowance.meter.defer is None

    # Genuine ineligibility (unhealthy under withdrawal, or explicit eligible=False without withdrawal) stays unverified.
    unhealthy_withdrawn = json.loads(json.dumps(raw_withdrawn))
    unhealthy_withdrawn["agents"]["cursor"]["health"] = {"healthy": False, "eligible": False}
    projected_unhealthy = state_router._public_routing_budget(
        state_router._aged_routing_budget(unhealthy_withdrawn, 5.0, claude_fields={})
    )
    gc_unhealthy = adm.evaluate(
        "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="grok+cursor", meter_budget=projected_unhealthy, now=now,
    )
    assert gc_unhealthy.admitted and gc_unhealthy.meter is not None
    assert gc_unhealthy.meter.telemetry == "unavailable:binding_unverified" and gc_unhealthy.meter.cap == 2

    non_withdrawn_inelig = {
        "generated_at": now.isoformat(),
        "diagnostics": {"stale": False, "data_age_s": 10.0, "stale_threshold_s": 900},
        "agents": {
            "grok": {"status": "cool", "eligible": True, "freshness": "fresh", "age_s": 10.0, "remaining_pct": 50.0,
                     "health": {"healthy": True}},
            "cursor": {"status": "cool", "eligible": False, "freshness": "fresh", "age_s": 10.0, "remaining_pct": 50.0,
                       "health": {"healthy": True}},
        },
    }
    gc_inelig = adm.evaluate(
        "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="grok+cursor", meter_budget=non_withdrawn_inelig, now=now,
    )
    assert gc_inelig.admitted and gc_inelig.meter is not None
    assert gc_inelig.meter.telemetry == "unavailable:binding_unverified" and gc_inelig.meter.cap == 2


@pytest.mark.parametrize(
    ("cursor", "cursor_telemetry"),
    [
        ({"status": "hot", "status_source": "cursor_auto", "freshness": "fresh", "age_s": 5,
          "remaining_pct": 10, "health": {"healthy": True}}, "unavailable:binding_unverified"),
        ({"status": "need_login"}, "unavailable:binding_unverified"),
        ({"status": "cool", "freshness": "stale_last_good", "age_s": 5, "remaining_pct": 60}, "stale:probe_stale"),
        ({"status": "cool", "freshness": "fresh", "age_s": 5}, "unavailable:allowance_missing"),
        ({"status": ["cool"]}, "unavailable:invalid_budget"),
    ],
    ids=["auto-hot", "need-login", "stale", "missing-allowance", "malformed"],
)
def test_dry_run_uses_verified_grok_reading_when_cursor_is_unverified(
    tmp_path, probe, monkeypatch, capsys, cursor, cursor_telemetry,
):
    """Defect class: Cursor-only telemetry failure suppresses a healthy Grok reading or lifts Cursor's cap."""
    tasks = tmp_path / "tasks"
    now = datetime.now(UTC)
    _record(tasks, "grok-worker", agent="grok", pid=os.getpid())
    _record(tasks, "cursor-worker", agent="cursor", pid=os.getpid())
    limits = replace(adm.load_thresholds({}), max_live_write_workers=10, min_meter_launch_interval_s=0)
    budget = {
        "generated_at": now.isoformat(),
        "agents": {
            "grok": {"status": "cool", "freshness": "fresh", "age_s": 5, "remaining_pct": 60,
                     "health": {"healthy": True}},
            "cursor": cursor,
        },
    }
    monkeypatch.setattr(pool_selector, "read_budget", lambda: budget)
    monkeypatch.setattr(host_admission, "tasks_dir", lambda: tasks)
    monkeypatch.setattr(host_admission, "worker_liveness", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(adm, "load_thresholds", lambda: limits)
    spec = SimpleNamespace(mode="workspace-write", agent="grok", model="grok-4.7",
                           claude_account=None, codex_account=None)

    grok = host_admission.check(spec.mode, dry_run=True, disk_guard=False, spec=spec)
    assert grok.admitted
    assert "meter grok+cursor: live write workers 2/8 (effective cap 8, telemetry=fresh)" in capsys.readouterr().err

    spec.agent, spec.model = "cursor", "auto"
    with pytest.raises(host_admission.Refused) as refused:
        host_admission.check(spec.mode, dry_run=True, disk_guard=False, spec=spec)
    assert "subscription_meter_defer=cap" in str(refused.value)
    assert (
        f"meter grok+cursor: live write workers 2/2 (effective cap 2, telemetry={cursor_telemetry})"
        in str(refused.value)
    )


@pytest.mark.parametrize(
    ("grok_overrides", "cursor_overrides", "expected_cap", "expected_defer"),
    [
        ({"health": {}}, {}, 2, None),
        ({"health": {"healthy": False}}, {}, 2, None),
        ({"eligible": False}, {}, 2, None),
        ({"freshness": "stale_last_good"}, {}, 2, None),
        ({"remaining_pct": 0}, {}, 8, adm.MeterDefer.EXHAUSTED),
        ({}, {"status": "cool"}, 8, adm.MeterDefer.NEAR_CAP),
        ({}, {"runtime": {"rate_limited": 1, "last_rate_limited_at": "2026-01-01T00:00:00Z"}},
         8, adm.MeterDefer.RATE_LIMITED),
    ],
    ids=[
        "unknown-health", "unhealthy", "ineligible", "stale", "grok-exhausted", "verified-shared-allowance",
        "recent-shared-rate-limit",
    ],
)
def test_grok_meter_fallback_keeps_binding_and_quota_checks(
    tmp_path, probe, grok_overrides, cursor_overrides, expected_cap, expected_defer,
):
    """Defect class: fallback trusts unverified Grok data or discards shared quota and rate-limit checks."""
    now = datetime(2026, 1, 1, 0, 0, 5, tzinfo=UTC)
    budget = {
        "generated_at": now.isoformat(),
        "agents": {
            "grok": {"status": "cool", "freshness": "fresh", "age_s": 5, "remaining_pct": 60,
                     "health": {"healthy": True}, **grok_overrides},
            "cursor": {"status": "hot", "status_source": "cursor_auto", "freshness": "fresh", "age_s": 5,
                       "remaining_pct": 0.5, **cursor_overrides},
        },
    }
    decision = adm.evaluate(
        "workspace-write", tmp_path, agent="grok", meter="grok+cursor", meter_budget=budget, now=now,
        thresholds=adm.load_thresholds({}),
    )

    assert decision.admitted == (expected_defer is None)
    assert decision.meter is not None
    assert decision.meter.cap == expected_cap
    assert decision.meter.defer == expected_defer


def test_unknown_meter_admits_at_most_the_unknown_cap(tmp_path, probe):
    """Defect class: an unknown or stale meter admits up to the full 8-worker ceiling instead of the reduced unknown cap."""
    tasks = tmp_path / "tasks"
    now = datetime.now(UTC)
    limits = replace(adm.load_thresholds({}), max_live_write_workers=10, min_meter_launch_interval_s=0)

    first = adm.evaluate("workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
                         meter="codex:b", meter_budget=None, meter_budget_error="http_503", now=now)
    assert first.admitted and first.meter is not None and first.meter.cap == 2
    assert first.meter.telemetry == "unavailable:http_503"

    _record(tasks, "codex-b-1", agent="codex", codex_account="b-sub", started_at=now.isoformat())
    second = adm.evaluate("workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
                          meter="codex:b", meter_budget=None, meter_budget_error="http_503", now=now)
    assert second.admitted and second.meter is not None and second.meter.live == 1 and second.meter.cap == 2

    _record(tasks, "codex-b-2", agent="codex", codex_account="b-sub", started_at=now.isoformat())
    third = adm.evaluate("workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
                         meter="codex:b", meter_budget=None, meter_budget_error="http_503", now=now)
    assert not third.admitted and third.meter is not None
    assert third.meter.live == 2 and third.meter.cap == 2 and third.meter.defer == adm.MeterDefer.CAP

    # A verified fresh reading on the same meter restores the full cap of 8.
    fresh_budget = {
        "generated_at": now.isoformat(),
        "codex_accounts": {"codex:b": {"status": "cool", "freshness": "fresh", "stale": False, "age_s": 5, "remaining_pct": 60}},
    }
    fresh_third = adm.evaluate("workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
                               meter="codex:b", meter_budget=fresh_budget, now=now)
    assert fresh_third.admitted and fresh_third.meter is not None
    assert fresh_third.meter.telemetry == "fresh" and fresh_third.meter.cap == 8

    # Configurable unknown cap is honored and clamped to the normal cap.
    raised = replace(
        adm.load_thresholds({"DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER_UNKNOWN": "3"}),
        max_live_write_workers=10, min_meter_launch_interval_s=0,
    )
    admitted_at_3 = adm.evaluate("workspace-write", tasks, thresholds=raised, pid_alive=lambda _pid: True,
                                 meter="codex:b", meter_budget=None, now=now)
    assert admitted_at_3.admitted and admitted_at_3.meter is not None and admitted_at_3.meter.cap == 3

    clamped = replace(
        adm.load_thresholds({
            "DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER": "2",
            "DISPATCH_MAX_LIVE_WRITE_WORKERS_PER_METER_UNKNOWN": "5",
        }),
        max_live_write_workers=10, min_meter_launch_interval_s=0,
    )
    refused_clamped = adm.evaluate("workspace-write", tasks, thresholds=clamped, pid_alive=lambda _pid: True,
                                   meter="codex:b", meter_budget=None, now=now)
    assert not refused_clamped.admitted and refused_clamped.meter is not None and refused_clamped.meter.cap == 2


def test_admit_line_names_the_telemetry_state(tmp_path, probe, capsys):
    """Defect class: admission output or task record omits telemetry state or effective cap."""
    tasks = tmp_path / "tasks"
    now = datetime.now(UTC)
    limits = replace(adm.load_thresholds({}), max_live_write_workers=10, min_meter_launch_interval_s=0)

    # Fresh (use non-spend_down codex:b to exercise standard telemetry/cap reporting)
    fresh = adm.evaluate(
        "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True, meter="codex:b",
        meter_budget={"generated_at": now.isoformat(),
                      "codex_accounts": {"codex:b": {"status": "cool", "freshness": "fresh", "age_s": 5, "remaining_pct": 80}}},
        now=now,
    )
    assert "effective cap 8, telemetry=fresh" in fresh.summary()
    rec = fresh.to_record()
    assert rec["meter_telemetry"] == "fresh" and rec["meter_effective_cap"] == 8 and rec["meter"] == "codex:b"

    # Stale
    stale = adm.evaluate(
        "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True, meter="codex:b",
        meter_budget={"generated_at": (now - timedelta(seconds=950)).isoformat(),
                      "codex_accounts": {"codex:b": {"status": "cool", "freshness": "fresh", "age_s": 5, "remaining_pct": 80}}},
        now=now,
    )
    assert "effective cap 2, telemetry=stale:snapshot_expired" in stale.summary()
    assert stale.to_record()["meter_telemetry"] == "stale:snapshot_expired"
    assert stale.to_record()["meter_effective_cap"] == 2

    # Unavailable
    unavailable = adm.evaluate(
        "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True, meter="codex:b",
        meter_budget=None, meter_budget_error="http_403", now=now,
    )
    assert "effective cap 2, telemetry=unavailable:http_403" in unavailable.summary()
    assert unavailable.to_record()["meter_telemetry"] == "unavailable:http_403"

    # Not checked (unmetered write keeps host-only summary for capacity_pick while dispatch report names it)
    unmetered = adm.evaluate("workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True, now=now)
    assert "meter telemetry=not checked" not in unmetered.summary()
    host_admission.report(unmetered)
    assert "meter telemetry=not checked, effective cap=none" in capsys.readouterr().err
    assert unmetered.to_record()["meter_telemetry"] == "not checked"
    assert unmetered.to_record()["meter_effective_cap"] is None

    probe["probe"] = adm.HostProbe(mem_available_bytes=1 * _GIB, load1=40.0, cpu_count=8, proc_available=True)
    early = adm.precheck("workspace-write", thresholds=limits)
    assert early is not None
    assert "meter telemetry=not checked, effective cap=none" in early.refusal_line()
    assert early.to_record()["meter_telemetry"] == "not checked"
    assert early.to_record()["meter_effective_cap"] is None

    # A meter refusal with --force-admission is not marked forced in the task record.
    exhausted = adm.evaluate(
        "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True, meter="codex:b",
        meter_budget={"generated_at": now.isoformat(),
                      "codex_accounts": {"codex:b": {"status": "cool", "freshness": "fresh", "age_s": 5, "remaining_pct": 0}}},
        now=now,
    )
    assert not exhausted.admitted and exhausted.meter_refused
    forced_meter_rec = exhausted.to_record(force_reason="attempted override")
    assert forced_meter_rec["forced"] is False
    assert forced_meter_rec["meter_telemetry"] == "fresh"
    assert forced_meter_rec["meter_defer"] == "exhausted"


def _codex_credit_budget(
    now: datetime,
    *,
    meter: str = "codex:a",
    remaining_pct: float = 0.0,
    status: str = "near_cap",
    credit_state: str = "credit_balance_present",
    allowlist_applies: bool = True,
    credit_balance: float | None = 100.0,
    fetched_at: str | None = None,
    stale: bool = False,
    pools: dict[str, object] | None = None,
) -> dict[str, object]:
    stamp = now.isoformat().replace("+00:00", "Z") if fetched_at is None else fetched_at
    row = {
        "codex_account": "b-sub" if meter == "codex:b" else "sub",
        "status": status,
        "status_source": "weekly_pace",
        "freshness": "fresh",
        "stale": False,
        "age_s": 10.0,
        "remaining_pct": remaining_pct,
        "credit_balance": credit_balance,
        "codexbar": {
            "fetched_at": stamp,
            "freshness": "fresh",
            "stale": False,
            "age_s": 10.0,
            "weekly_remaining_pct": remaining_pct,
            "credit_balance": credit_balance,
        },
        "credit": {
            "state": credit_state,
            "allowlist_applies": allowlist_applies,
            "allowed_models": ["gpt-6.2-sol", "gpt-6-luna", "gpt-6.3-astra"],
            "credit_balance": credit_balance,
            "plan_remaining_pct": remaining_pct,
            "evidence": {"credit_fetched_at": stamp, "rate_limited_count": 0},
        },
    }
    # Default to an explicit non-spend_down pool row so these tests exercise the weekly-plan
    # credit_lane.codex_credit_relief path rather than the spend_down: true admission gate (#3009).
    resolved_pools = {meter: {"pool": meter, "spend_down": False}} if pools is None else pools
    return {
        "generated_at": now.isoformat(),
        "diagnostics": {"stale": stale, "data_age_s": 10.0, "stale_threshold_s": 900},
        "agents": {"codex": row} if meter == "codex:a" else {},
        "codex_accounts": {meter: row},
        "pools": resolved_pools,
    }


@pytest.mark.parametrize(
    ("credit_case", "eligible"),
    [
        ("verified", True),
        ("scheduler_exhausted", True),
        ("verified_second_account", True),
        ("other_accounts_credit", False),
        ("stale_fetch", False),
        ("stale_raw_fetch", False),
        ("missing_publication", False),
        ("missing_balance", False),
        ("unverified", False),
        ("zero_balance", False),
        ("negative_balance", False),
        ("inactive_allowlist", False),
        ("recent_rate_limit", False),
    ],
)
def test_exhausted_codex_review_and_dispatch_agree_on_credit_evidence(
    credit_case, eligible, tmp_path, probe, monkeypatch,
):
    """Rejecting verified credits, trusting unusable credits, or bypassing a reserved review bucket."""
    from lu_machinery.fleet import credit_lane
    from lu_machinery.review.capacity import review_capacity_action
    from lu_machinery.review.reviewer_resolver import REVIEW_CANDIDATES, ResolverInputs, resolve_reviewer
    from tests.claude_route_accounts import HOST_ACCOUNT

    now = datetime.now(UTC)
    second_account = credit_case in {"verified_second_account", "other_accounts_credit"}
    meter = "codex:b" if second_account else "codex:a"
    candidate = REVIEW_CANDIDATES["openai_frontier_b" if second_account else "openai_frontier"]
    model = candidate.concrete_model
    budget = _codex_credit_budget(now, meter=meter)
    row = budget["codex_accounts"][meter]
    match credit_case:
        case "scheduler_exhausted":
            row["scheduler"] = {"quota_remaining_pct": 0.0, "quota_stale": False}
            budget["review_capacity_exclusions"] = {
                candidate.name: "Codex subscription allowance exhausted (0% scheduler quota remaining)",
            }
        case "other_accounts_credit":
            del row["credit"]
            budget["agents"] = _codex_credit_budget(now)["agents"]
        case "stale_fetch":
            row["credit"]["evidence"]["credit_fetched_at"] = (now - timedelta(hours=1)).isoformat()
        case "stale_raw_fetch":
            row["codexbar"]["fetched_at"] = (now - timedelta(hours=1)).isoformat()
        case "missing_publication":
            del row["credit"]
        case "missing_balance" | "zero_balance" | "negative_balance":
            balance = {"missing_balance": None, "zero_balance": 0.0, "negative_balance": -1.0}[credit_case]
            row["credit_balance"] = row["codexbar"]["credit_balance"] = balance
        case "unverified":
            row["credit"]["state"] = "credits_unverified"
        case "inactive_allowlist":
            row["credit"]["allowlist_applies"] = False

    rate_limited = credit_case == "recent_rate_limit"
    monkeypatch.setattr(credit_lane, "read_recent_rate_limits", lambda *_a, **_k: {
        "count": int(rate_limited),
        "last_rate_limited_at": now.isoformat() if rate_limited else None,
        "unreadable": {"total": 0},
    })
    decision = adm.evaluate(
        "workspace-write", tmp_path / "tasks", thresholds=_LIMITS, pid_alive=lambda _pid: True,
        meter=meter, meter_budget=budget, agent="codex", model=model, now=now,
    )
    inputs = ResolverInputs(
        author_model="claude-opus-5-6", risk="medium", review_profile="code",
        routing_snapshot=budget, claude_account=HOST_ACCOUNT,
    )
    ladder = ((candidate,),)
    result = resolve_reviewer(inputs, ladder=ladder)
    blocked, _ = review_capacity_action("codex", row, budget["diagnostics"], model, codex_meter=meter)
    assert decision.admitted is eligible
    assert blocked is not eligible
    assert (result.selected is not None) is eligible
    if eligible:
        assert result.selected.name == candidate.name
        assert result.selected.quota_bucket == meter
        assert result.selected.credit["state"] == "credit_balance_present"
        assert result.selected.credit["model_allowed"] is True
        assert result.selected.credit["draw"] == credit_lane.DRAW_NOT_VERIFIED
    else:
        assert decision.meter.defer == adm.MeterDefer.EXHAUSTED
        assert "allowance exhausted" in result.trace[0].reason
        assert result.trace[0].credit is None
    if credit_case == "scheduler_exhausted":
        reserved = resolve_reviewer(inputs, ladder=ladder, excluded_quota_buckets=frozenset({meter}))
        assert reserved.selected is None
        assert reserved.fail_closed_reason is None
        assert "already reserved by an active formal review" in reserved.trace[0].reason


def test_codex_credit_balance_admits_exhausted_and_near_cap_and_defers_other_credit_states(
    tmp_path, probe, monkeypatch,
):
    """Defect class: a Codex subscription meter at 0% or <1% plan remaining defers exhausted/near_cap
    despite verified credit_balance_present, or admits when credit state is non-present, stale,
    rate-limited, contradicted by raw balance/fetch time, conserved, or on a non-Codex meter.
    """
    from lu_machinery.fleet import credit_lane

    tasks = tmp_path / "tasks"
    now = datetime(2026, 12, 10, 20, 49, 0, tzinfo=UTC)
    limits = replace(adm.load_thresholds({}), max_live_write_workers=10, min_meter_launch_interval_s=0)
    rate_limits = {"count": 0, "last_rate_limited_at": None, "unreadable": {"total": 0}}
    monkeypatch.setattr(credit_lane, "read_recent_rate_limits", lambda *_a, **_k: dict(rate_limits))

    # AC-01: exhausted (0%) and near-cap (0.5%) Codex meters admit Sol and Luna when credit_balance_present.
    for meter, remaining_pct, status, model, mode in (
        ("codex:a", 0.0, "near_cap", "gpt-6.2-sol", "workspace-write"),
        ("codex:a", 0.0, "exhausted", "gpt-6-luna", "workspace-write"),
        ("codex:a", 0.0, "near_cap", "gpt-6.2-sol", "read-only"),
        ("codex:a", 0.5, "near_cap", "gpt-6.2-sol", "workspace-write"),
        ("codex:b", 0.0, "near_cap", "gpt-6.2-sol", "workspace-write"),
    ):
        budget = _codex_credit_budget(now, meter=meter, remaining_pct=remaining_pct, status=status)
        decision = adm.evaluate(
            mode, tasks, thresholds=limits, pid_alive=lambda _pid: True,
            meter=meter, meter_budget=budget, agent="codex", model=model, now=now,
        )
        assert decision.admitted, (meter, remaining_pct, status, model, mode, decision.failures)
        if mode == "workspace-write":
            assert decision.meter is not None and decision.meter.telemetry == "fresh" and decision.meter.defer is None

    # Any non-present credit state or allowlist_applies=False still defers exhausted / near_cap.
    for kwargs, expected_defer in (
        ({"credit_state": "credits_exhausted", "allowlist_applies": False}, adm.MeterDefer.EXHAUSTED),
        ({"credit_state": "credit_use_unconfirmed"}, adm.MeterDefer.EXHAUSTED),
        ({"credit_state": "credits_unverified"}, adm.MeterDefer.EXHAUSTED),
        ({"credit_state": "policy_error"}, adm.MeterDefer.EXHAUSTED),
        ({"allowlist_applies": False}, adm.MeterDefer.EXHAUSTED),
        ({"remaining_pct": 0.5, "credit_state": "credits_exhausted", "allowlist_applies": False}, adm.MeterDefer.NEAR_CAP),
        # Contradictory raw inputs fail closed even when published credit says credit_balance_present.
        ({"credit_balance": 0.0}, adm.MeterDefer.EXHAUSTED),
        ({"fetched_at": (now - timedelta(seconds=901)).isoformat().replace("+00:00", "Z")}, adm.MeterDefer.EXHAUSTED),
        ({"stale": True}, adm.MeterDefer.EXHAUSTED),
        ({"pools": {"codex:a": {"conserve": True}}}, adm.MeterDefer.CONSERVE),
    ):
        budget = _codex_credit_budget(now, **kwargs)
        decision = adm.evaluate(
            "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
            meter="codex:a", meter_budget=budget, agent="codex", model="gpt-6.2-sol", now=now,
        )
        assert not decision.admitted, kwargs
        assert decision.meter is not None and decision.meter.defer == expected_defer, kwargs

    # Live runtime rate-limit evidence invalidates credit relief and restores exhausted deferral.
    rate_limits["count"] = 1
    rate_limits["last_rate_limited_at"] = (now - timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
    rl_decision = adm.evaluate(
        "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="codex:a", meter_budget=_codex_credit_budget(now), agent="codex", model="gpt-6.2-sol", now=now,
    )
    assert not rl_decision.admitted and rl_decision.meter is not None
    assert rl_decision.meter.defer == adm.MeterDefer.EXHAUSTED

    # A non-Codex meter cannot use credit relief even with a forged credit block.
    rate_limits["count"] = 0
    claude_budget = {
        "generated_at": now.isoformat(),
        "claude_accounts": {
            "claude:a": {
                "status": "ok", "stale": False, "age_s": 10.0,
                "updated": (now - timedelta(seconds=10)).isoformat(),
                "weekly": {"left_pct": 0.0}, "session5h": {"left_pct": 50.0},
                "credit": {"state": "credit_balance_present", "allowlist_applies": True},
            },
        },
    }
    claude_res = adm.evaluate(
        "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="claude:a", meter_budget=claude_budget, agent="claude", model="gpt-6.2-sol", now=now,
    )
    assert not claude_res.admitted and claude_res.meter is not None
    assert claude_res.meter.defer == adm.MeterDefer.EXHAUSTED


def test_codex_credit_allowlist_refuses_off_allowlist_model_with_typed_reason(
    tmp_path, probe, monkeypatch,
):
    """Defect class: a model outside the Codex credit-period allowlist bypasses CREDIT_PERIOD_MODEL_REFUSED
    or obtains credit relief from dispatch admission when plan allowance is exhausted or near cap.
    """
    from lu_machinery.fleet import credit_lane

    tasks = tmp_path / "tasks"
    now = datetime.now(UTC)
    limits = replace(adm.load_thresholds({}), max_live_write_workers=10, min_meter_launch_interval_s=0)
    budget = _codex_credit_budget(now, meter="codex:a", remaining_pct=0.0)
    monkeypatch.setattr(
        credit_lane,
        "read_recent_rate_limits",
        lambda *_a, **_k: {"count": 0, "last_rate_limited_at": None, "unreadable": {"total": 0}},
    )
    monkeypatch.setattr(credit_lane, "read_routing_budget", lambda **_k: budget)
    monkeypatch.setattr(pool_selector, "read_budget", lambda: budget)
    monkeypatch.setattr(host_admission, "tasks_dir", lambda: tasks)
    monkeypatch.setattr(adm, "load_thresholds", lambda: limits)

    # AC-02: credit_lane / host_admission.check_credit refuses off-allowlist models with CREDIT_PERIOD_MODEL_REFUSED.
    host_admission.check_credit("codex", "gpt-6.3-astra", "sub")
    with pytest.raises(host_admission.Refused) as credit_refused:
        host_admission.check_credit("codex", "gpt-6.2-astra", "sub")
    assert credit_refused.value.code == 2
    assert credit_lane.REFUSAL_CODE in str(credit_refused.value)

    # Defense in depth: host_admission.check forwards the resolved model into dispatch_admission.evaluate,
    # admitting allowlisted (and defaulted Sol) models while refusing off-allowlist and unspecified-model direct calls.
    for model in ("gpt-6.3-astra", None):
        spec = SimpleNamespace(
            mode="workspace-write", agent="codex", model=model, claude_account=None, codex_account="sub",
        )
        admitted = host_admission.check(spec.mode, dry_run=True, disk_guard=False, spec=spec)
        assert admitted.admitted and admitted.meter is not None and admitted.meter.defer is None

    off_spec = SimpleNamespace(
        mode="workspace-write", agent="codex", model="gpt-6.2-astra", claude_account=None, codex_account="sub",
    )
    with pytest.raises(host_admission.Refused) as meter_refused:
        host_admission.check(off_spec.mode, dry_run=True, disk_guard=False, spec=off_spec)
    assert "subscription_meter_defer=exhausted" in str(meter_refused.value)

    # Locked reserve() enforces the same resolved-model check on its re-read of the budget.
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    sol_spec = SimpleNamespace(
        mode="workspace-write", agent="codex", model="gpt-6.2-sol", claude_account=None, codex_account="sub",
    )
    initial = host_admission.check(sol_spec.mode, dry_run=True, disk_guard=False, spec=sol_spec)
    with host_admission.reserve(
        "credit-reserve-sol", sol_spec.mode, initial, agent="codex", disk_guard=lambda: False, spec=sol_spec,
    ) as hold:
        assert hold["admission"]["admitted"] is True
        assert hold["admission"]["meter_defer"] is None
    with (
        pytest.raises(host_admission.Refused) as reserve_refused,
        host_admission.reserve(
            "credit-reserve-astra", off_spec.mode, initial, agent="codex", disk_guard=lambda: False, spec=off_spec,
        ),
    ):
        pass
    assert "subscription_meter_defer=exhausted" in str(reserve_refused.value)

    # Direct evaluate without a model fails closed on an exhausted credit-backed Codex meter.
    omitted_model = adm.evaluate(
        "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="codex:a", meter_budget=budget, agent="codex", now=now,
    )
    assert not omitted_model.admitted and omitted_model.meter is not None
    assert omitted_model.meter.defer == adm.MeterDefer.EXHAUSTED


def test_a_shared_budget_answer_never_reserves_a_slot_while_monitor_is_unreadable(tmp_path, probe, monkeypatch):
    """Defect class (#3334): a start launches on the shared answer after Monitor failed, past the spend-down gate."""
    from lu_machinery.fleet import credit_lane

    tasks = tmp_path / "tasks"
    limits = replace(adm.load_thresholds({}), max_live_write_workers=10, min_meter_launch_interval_s=0)
    shared = _codex_credit_budget(datetime.now(UTC), meter="codex:a", remaining_pct=0.0)

    def warming():
        raise urllib.error.HTTPError("http://x", 503, "Warming", {}, io.BytesIO())

    monkeypatch.setattr(credit_lane, "read_recent_rate_limits",
                        lambda *_a, **_k: {"count": 0, "last_rate_limited_at": None, "unreadable": {"total": 0}})
    monkeypatch.setattr(pool_selector, "shared_budget", lambda: shared)
    monkeypatch.setattr(pool_selector, "read_budget", warming)
    monkeypatch.setattr(host_admission, "tasks_dir", lambda: tasks)
    monkeypatch.setattr(adm, "load_thresholds", lambda: limits)
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    spec = SimpleNamespace(
        mode="workspace-write", agent="codex", model="gpt-6.2-sol", claude_account=None, codex_account="sub",
    )
    first = host_admission.check(spec.mode, dry_run=False, disk_guard=False, spec=spec)
    assert first.admitted
    with (
        pytest.raises(host_admission.Refused, match="credits_unreadable"),
        host_admission.reserve("shared-answer", spec.mode, first, agent="codex", disk_guard=lambda: False, spec=spec),
    ):
        pass


@pytest.mark.parametrize("now_closed", [False, True])
def test_the_first_check_refuses_or_previews_only_on_monitors_current_answer(tmp_path, probe, monkeypatch, now_closed):
    """Defect class (#3334): a start is refused on a shared closure that Monitor has lifted, or a dry run reports a
    verdict of the shared answer. Nothing checks either again."""
    tasks = tmp_path / "tasks"
    stamp = datetime.now(UTC).isoformat()

    def answer(closed):
        return {"generated_at": stamp, "pools": {"grok": {"pool": "grok", "conserve": closed, "target_reason": "plan"}}}

    monkeypatch.setattr(pool_selector, "read_budget", lambda: answer(now_closed))
    monkeypatch.setattr(host_admission, "tasks_dir", lambda: tasks)
    monkeypatch.setattr(adm, "load_thresholds", lambda: _LIMITS)
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    spec = SimpleNamespace(mode="read-only", agent="cursor", model=None, claude_account=None, codex_account=None)
    # A start: the shared answer is a closure. A dry run: it is the opposite of Monitor's.
    for dry_run, shared_closed in ((False, True), (True, not now_closed)):
        monkeypatch.setattr(pool_selector, "shared_budget", lambda closed=shared_closed: answer(closed))
        if now_closed:
            with pytest.raises(host_admission.Refused, match="subscription_meter_defer=conserve"):
                host_admission.check(spec.mode, dry_run=dry_run, disk_guard=False, spec=spec)
        else:
            assert host_admission.check(spec.mode, dry_run=dry_run, disk_guard=False, spec=spec).admitted


def test_spend_down_admission_admits_fresh_positive_credits_and_fails_closed_on_exhausted_unreadable_or_rate_limited(
    tmp_path, probe, monkeypatch,
):
    """Defect class (#3009): admission admits a spend_down pool when credits are exhausted, unreadable/stale,
    or rate-limited, or refuses a spend_down pool due to conserve or weekly exhaustion when fresh credits exist.
    """
    from lu_machinery.fleet import credit_lane

    tasks = tmp_path / "tasks"
    now = datetime(2026, 12, 19, 7, 20, 0, tzinfo=UTC)
    limits = replace(_LIMITS, max_live_write_workers=10, min_meter_launch_interval_s=0)
    rate_limits = {"count": 0, "last_rate_limited_at": None, "unreadable": {"total": 0}}
    monkeypatch.setattr(credit_lane, "read_recent_rate_limits", lambda *_a, **_k: dict(rate_limits))

    def _sd_budget(
        *,
        remaining_pct: float = 30.0,
        credit_balance: object = 1200.0,
        include_record_balance: bool = True,
        fetched_at: str | None = None,
        stale: bool = False,
        age_s: float = 30.0,
        diag_stale: bool = False,
        generated_age_s: float = 0.0,
        pool_conserve: bool = False,
        pool_credit_balance: object = 1200.0,
        runtime: dict[str, object] | None = None,
        spend_down: bool = True,
        meter: str = "codex:a",
    ) -> dict[str, object]:
        ts = fetched_at if fetched_at is not None else (now - timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
        row: dict[str, object] = {
            "status": "near_cap" if remaining_pct <= 1.0 else "cool",
            "freshness": "stale" if stale else "fresh",
            "stale": stale,
            "age_s": age_s,
            "remaining_pct": remaining_pct,
            "fetched_at": ts,
            "codexbar": {"weekly_remaining_pct": remaining_pct, "freshness": "stale" if stale else "fresh", "age_s": age_s},
        }
        if include_record_balance:
            row["credit_balance"] = credit_balance
        if runtime is not None:
            row["runtime"] = runtime
        return {
            "generated_at": (now - timedelta(seconds=generated_age_s)).isoformat().replace("+00:00", "Z"),
            "diagnostics": {"stale": diag_stale},
            "codex_accounts": {meter: row},
            "pools": {
                meter: {
                    "pool": meter,
                    "spend_down": spend_down,
                    "conserve": pool_conserve,
                    "credit_balance": pool_credit_balance,
                    "stale": stale,
                    "status": "cool" if not stale else "unknown",
                },
            },
        }

    # 1. Fresh positive credits admit on healthy weekly, exhausted weekly (allowlisted model), AND conserve=True.
    for kwargs, model in (
        ({"remaining_pct": 30.0}, "gpt-6.2-sol"),
        ({"remaining_pct": 0.0}, "gpt-6.2-sol"),
        ({"remaining_pct": 30.0, "pool_conserve": True}, "gpt-6.2-sol"),
    ):
        decision = adm.evaluate(
            "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
            meter="codex:a", meter_budget=_sd_budget(**kwargs), agent="codex", model=model, now=now,
        )
        assert decision.admitted, (kwargs, decision.failures)
        assert decision.meter is not None and decision.meter.defer is None

    # 2. Fail-closed on exhausted credits (<= 0), even when weekly remaining is 30%.
    for exhausted_kw in (
        {"credit_balance": 0.0, "pool_credit_balance": 0.0},
        {"remaining_pct": 0.0, "credit_balance": 0.0, "pool_credit_balance": 0.0},
    ):
        decision = adm.evaluate(
            "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
            meter="codex:a", meter_budget=_sd_budget(**exhausted_kw), agent="codex", model="gpt-6.2-sol", now=now,
        )
        assert not decision.admitted and decision.meter is not None
        assert decision.meter.defer == adm.MeterDefer.EXHAUSTED

    # 3. Fail-closed on unreadable, missing, negative, or stale credit telemetry.
    for bad_kw in (
        {"credit_balance": None, "pool_credit_balance": 1200.0},
        {"include_record_balance": False, "pool_credit_balance": None},
        {"credit_balance": -5.0, "pool_credit_balance": -5.0},
        {"credit_balance": "unknown", "pool_credit_balance": None},
        {"fetched_at": (now - timedelta(seconds=901)).isoformat().replace("+00:00", "Z")},
        {"fetched_at": ""},
        {"stale": True},
        {"age_s": 901.0},
        {"diag_stale": True},
        {"generated_age_s": 901.0},
    ):
        decision = adm.evaluate(
            "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
            meter="codex:a", meter_budget=_sd_budget(**bad_kw), agent="codex", model="gpt-6.2-sol", now=now,
        )
        assert not decision.admitted and decision.meter is not None, bad_kw
        assert decision.meter.defer == adm.MeterDefer.CREDITS_UNREADABLE, (bad_kw, decision.meter.defer)

    # 4. Fail-closed on recent rate limit (snapshot runtime OR live runtime usage records).
    snap_rl = adm.evaluate(
        "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="codex:a",
        meter_budget=_sd_budget(runtime={
            "rate_limited": 1, "window_s": 300,
            "last_rate_limited_at": (now - timedelta(seconds=60)).isoformat().replace("+00:00", "Z"),
        }),
        agent="codex", model="gpt-6.2-sol", now=now,
    )
    assert not snap_rl.admitted and snap_rl.meter is not None
    assert snap_rl.meter.defer == adm.MeterDefer.RATE_LIMITED

    rate_limits["count"] = 1
    rate_limits["last_rate_limited_at"] = (now - timedelta(seconds=60)).isoformat().replace("+00:00", "Z")
    live_rl = adm.evaluate(
        "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="codex:a", meter_budget=_sd_budget(), agent="codex", model="gpt-6.2-sol", now=now,
    )
    assert not live_rl.admitted and live_rl.meter is not None
    assert live_rl.meter.defer == adm.MeterDefer.RATE_LIMITED

    # Unreadable runtime usage records fail closed.
    rate_limits["count"] = 0
    rate_limits["unreadable"] = {"total": 1, "corrupt": 1}
    unreadable_rl = adm.evaluate(
        "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="codex:a", meter_budget=_sd_budget(), agent="codex", model="gpt-6.2-sol", now=now,
    )
    assert not unreadable_rl.admitted and unreadable_rl.meter is not None
    assert unreadable_rl.meter.defer == adm.MeterDefer.CREDITS_UNREADABLE

    # 5. Off-allowlist model when weekly plan is exhausted still refuses; non-spend_down pool still enforces conserve.
    rate_limits["unreadable"] = {"total": 0}
    off_model = adm.evaluate(
        "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="codex:a", meter_budget=_sd_budget(remaining_pct=0.0), agent="codex", model="gpt-6.2-astra", now=now,
    )
    assert not off_model.admitted and off_model.meter is not None
    assert off_model.meter.defer == adm.MeterDefer.EXHAUSTED

    conserved_b = adm.evaluate(
        "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="codex:b",
        meter_budget=_sd_budget(meter="codex:b", spend_down=False, pool_conserve=True),
        agent="codex", model="gpt-6.2-sol", now=now,
    )
    assert not conserved_b.admitted and conserved_b.meter is not None
    assert conserved_b.meter.defer == adm.MeterDefer.CONSERVE


def test_spend_down_pool_fails_closed_when_budget_is_none_malformed_or_missing_pool_row(
    tmp_path, probe, monkeypatch,
):
    """Defect class (#3009): a spend_down pool falls back to the unknown-meter cap or admits without a
    credit check when meter_budget is None, non-mapping, missing the pool row, or when a runtime
    pace-config override cannot be read.
    """
    from lu_machinery.api import subscriptions
    from lu_machinery.fleet import credit_lane

    tasks = tmp_path / "tasks"
    now = datetime(2026, 12, 19, 8, 15, 0, tzinfo=UTC)
    limits = replace(_LIMITS, max_live_write_workers=10, min_meter_launch_interval_s=0)
    monkeypatch.setattr(
        credit_lane,
        "read_recent_rate_limits",
        lambda *_a, **_k: {"count": 0, "last_rate_limited_at": None, "unreadable": {"total": 0}},
    )

    # 1. meter_budget=None (Monitor 503 warming, timeout, unreachable, or no_budget): codex:a fails closed,
    #    while non-spend_down codex:b keeps the unknown-meter cap of 2.
    for error, expected_tel in (
        ("http_503", "unavailable:http_503"),
        ("timeout", "unavailable:timeout"),
        ("unreachable", "unavailable:unreachable"),
        (None, "unavailable:no_budget"),
    ):
        refused_a = adm.evaluate(
            "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
            meter="codex:a", meter_budget=None, meter_budget_error=error,
            agent="codex", model="gpt-6.2-sol", now=now,
        )
        assert not refused_a.admitted and refused_a.meter is not None, error
        assert refused_a.meter.telemetry == expected_tel
        assert refused_a.meter.defer == adm.MeterDefer.CREDITS_UNREADABLE

        admitted_b = adm.evaluate(
            "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
            meter="codex:b", meter_budget=None, meter_budget_error=error,
            agent="codex", model="gpt-6.2-sol", now=now,
        )
        assert admitted_b.admitted and admitted_b.meter is not None, error
        assert admitted_b.meter.telemetry == expected_tel
        assert admitted_b.meter.cap == 2 and admitted_b.meter.defer is None

    # 2. Non-mapping meter_budget (invalid JSON body): codex:a fails closed, codex:b keeps unknown cap.
    for bad_budget in ("not-a-mapping", ["unexpected"], 42):
        refused_a = adm.evaluate(
            "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
            meter="codex:a", meter_budget=bad_budget, agent="codex", model="gpt-6.2-sol", now=now,  # type: ignore[arg-type]
        )
        assert not refused_a.admitted and refused_a.meter is not None, bad_budget
        assert refused_a.meter.telemetry == "unavailable:invalid_budget"
        assert refused_a.meter.defer == adm.MeterDefer.CREDITS_UNREADABLE

        admitted_b = adm.evaluate(
            "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
            meter="codex:b", meter_budget=bad_budget, agent="codex", model="gpt-6.2-sol", now=now,  # type: ignore[arg-type]
        )
        assert admitted_b.admitted and admitted_b.meter is not None, bad_budget
        assert admitted_b.meter.telemetry == "unavailable:invalid_budget"
        assert admitted_b.meter.cap == 2 and admitted_b.meter.defer is None

    # 3. Readable meter_budget missing the codex:a pool row (omitted pools, empty pools, or malformed pool row)
    #    refuses codex:a fail-closed even with fresh credit_balance=0 or positive credits, while codex:b keeps
    #    standard non-spend_down handling.
    ts = (now - timedelta(seconds=15)).isoformat().replace("+00:00", "Z")
    fresh_row_zero = {
        "status": "cool", "freshness": "fresh", "stale": False, "age_s": 15.0,
        "remaining_pct": 50.0, "credit_balance": 0.0, "fetched_at": ts,
        "codexbar": {"weekly_remaining_pct": 50.0, "freshness": "fresh", "age_s": 15.0},
    }
    fresh_row_positive = {**fresh_row_zero, "credit_balance": 1200.0}
    for partial_budget in (
        {"generated_at": now.isoformat(), "codex_accounts": {"codex:a": fresh_row_zero}},
        {"generated_at": now.isoformat(), "codex_accounts": {"codex:a": fresh_row_positive}, "pools": {}},
        {"generated_at": now.isoformat(), "codex_accounts": {}, "pools": {}},
        {"generated_at": now.isoformat(), "codex_accounts": {"codex:a": fresh_row_positive}, "pools": {"codex:a": "bad"}},
    ):
        refused_a = adm.evaluate(
            "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
            meter="codex:a", meter_budget=partial_budget, agent="codex", model="gpt-6.2-sol", now=now,
        )
        assert not refused_a.admitted and refused_a.meter is not None, partial_budget
        assert refused_a.meter.defer == adm.MeterDefer.CREDITS_UNREADABLE, partial_budget

    admitted_b_missing_pool = adm.evaluate(
        "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="codex:b", meter_budget={"generated_at": now.isoformat(), "codex_accounts": {}, "pools": {}},
        agent="codex", model="gpt-6.2-sol", now=now,
    )
    assert admitted_b_missing_pool.admitted and admitted_b_missing_pool.meter is not None
    assert admitted_b_missing_pool.meter.cap == 2 and admitted_b_missing_pool.meter.defer is None

    # 4. Unreadable/invalid runtime pace-config override still fails closed for packaged spend_down codex:a
    #    without breaking non-spend_down codex:b.
    monkeypatch.setattr(
        subscriptions,
        "read_pace_config",
        lambda *_a, **_k: (_ for _ in ()).throw(subscriptions.PaceConfigError("pace_config_unreadable")),
    )
    refused_a_bad_override = adm.evaluate(
        "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="codex:a", meter_budget=None, meter_budget_error="http_503",
        agent="codex", model="gpt-6.2-sol", now=now,
    )
    assert not refused_a_bad_override.admitted and refused_a_bad_override.meter is not None
    assert refused_a_bad_override.meter.defer == adm.MeterDefer.CREDITS_UNREADABLE

    admitted_b_bad_override = adm.evaluate(
        "workspace-write", tasks, thresholds=limits, pid_alive=lambda _pid: True,
        meter="codex:b", meter_budget=None, meter_budget_error="http_503",
        agent="codex", model="gpt-6.2-sol", now=now,
    )
    assert admitted_b_bad_override.admitted and admitted_b_bad_override.meter is not None
    assert admitted_b_bad_override.meter.cap == 2 and admitted_b_bad_override.meter.defer is None


def test_grok_and_cursor_share_one_meter(tmp_path, probe):
    """Defect class: Grok and Cursor each spend a slot on a different meter."""
    tasks = tmp_path / "tasks"
    _record(tasks, "grok", agent="grok")
    _record(tasks, "cursor", agent="cursor")
    limits = replace(_LIMITS, max_live_write_workers=5, max_live_write_workers_per_meter=2)

    for agent in ("cursor", "grok"):
        decision = adm.evaluate("workspace-write", tasks, thresholds=limits,
                                pid_alive=lambda _pid: True, meter=adm.subscription_meter(agent))
        assert not decision.admitted
        assert "meter grok+cursor: live write workers 2/2" in decision.refusal_line()
        assert "subscription_meter_defer=cap" in decision.refusal_line()


def test_read_only_and_terminal_records_do_not_hold_write_slots(tmp_path, probe):
    tasks = tmp_path / "tasks"
    _record(tasks, "reader", pid=11, mode="read-only")
    _record(tasks, "finished", pid=12, status="done")
    _record(tasks, "writer", pid=13)

    decision = adm.evaluate("danger", tasks, pid_alive=lambda _pid: True, thresholds=_LIMITS)

    assert decision.admitted
    assert decision.live_task_ids == ("writer",)


def test_dead_pid_does_not_count_and_is_handed_to_the_sweeper(tmp_path, probe):
    tasks = tmp_path / "tasks"
    _record(tasks, "alive", pid=11)
    _record(tasks, "dead-writer", pid=12)
    _record(tasks, "dead-reader", pid=13, mode="read-only", status="spawning")
    swept: list[str] = []

    decision = adm.evaluate(
        "workspace-write",
        tasks,
        pid_alive=lambda pid: pid == 11,
        on_dead=lambda _path, state: swept.append(state["task_id"]) or True,  # True: the sweeper wrote it
        thresholds=_LIMITS,
    )

    assert decision.admitted
    assert decision.live_task_ids == ("alive",)
    assert sorted(swept) == ["dead-reader", "dead-writer"]
    assert sorted(decision.swept_task_ids) == ["dead-reader", "dead-writer"]
    assert "2 record(s) marked crashed" in decision.summary()


def test_report_only_evaluation_names_dead_records_without_sweeping(tmp_path, probe):
    tasks = tmp_path / "tasks"
    _record(tasks, "dead", pid=12)

    decision = adm.evaluate("workspace-write", tasks, pid_alive=lambda _pid: False, thresholds=_LIMITS)

    assert decision.swept_task_ids == ()
    assert decision.dead_task_ids == ("dead",)
    assert "1 record(s) dead pid, not counted: dead" in decision.summary()


def test_pidless_spawning_record_holds_a_slot_only_during_the_grace_window(tmp_path, probe):
    tasks = tmp_path / "tasks"
    stale = (datetime.now(UTC) - timedelta(seconds=adm.PIDLESS_SPAWNING_GRACE_S + 60)).isoformat()
    _record(tasks, "publishing", status="spawning", pid=None)
    _record(tasks, "orphaned", status="spawning", pid=None, started_at=stale)

    decision = adm.evaluate("workspace-write", tasks, pid_alive=lambda _pid: False, thresholds=_LIMITS)

    assert decision.live_task_ids == ("publishing",)
    assert decision.dead_task_ids == ()


def test_pidless_spawning_record_from_the_future_does_not_hold_a_slot(tmp_path, probe, caplog):
    tasks = tmp_path / "tasks"
    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    skewed = (datetime.now(UTC) + timedelta(seconds=adm.PIDLESS_CLOCK_SKEW_S / 2)).isoformat()
    _record(tasks, "future", status="spawning", pid=None, started_at=future)
    _record(tasks, "skewed", status="spawning", pid=None, started_at=skewed)

    with caplog.at_level("WARNING", logger=adm.__name__):
        decision = adm.evaluate("workspace-write", tasks, pid_alive=lambda _pid: False, thresholds=_LIMITS)

    assert decision.live_task_ids == ("skewed",)
    assert "pidless spawning record future has started_at" in caplog.text
    assert "skewed" not in caplog.text


def test_low_mem_available_is_refused(tmp_path, probe):
    probe["probe"] = adm.HostProbe(mem_available_bytes=int(2.5 * _GIB), load1=1.0, cpu_count=8, proc_available=True)

    decision = adm.evaluate("workspace-write", tmp_path / "tasks", thresholds=_LIMITS)

    assert not decision.admitted
    [failure] = decision.failures
    assert failure == ("MemAvailable 2.5 GiB is below the floor of 3.5 GiB (DISPATCH_MIN_MEM_AVAILABLE_GIB=3.5)")
    assert decision.to_record()["min_mem_available_gib"] == _LIMITS.min_mem_available_gib


def test_high_load_per_cpu_is_refused(tmp_path, probe):
    probe["probe"] = adm.HostProbe(mem_available_bytes=12 * _GIB, load1=14.0, cpu_count=8, proc_available=True)

    decision = adm.evaluate("workspace-write", tmp_path / "tasks", thresholds=_LIMITS)

    assert not decision.admitted
    [failure] = decision.failures
    assert failure.startswith("load 1.75 per CPU (1-minute load 14.00 on 8 CPUs) is above the limit of 1.50")
    assert "DISPATCH_MAX_LOAD_PER_CPU=1.5" in failure


def test_single_cpu_load_failure_uses_singular(tmp_path, probe):
    probe["probe"] = adm.HostProbe(mem_available_bytes=12 * _GIB, load1=3.0, cpu_count=1, proc_available=True)

    decision = adm.evaluate("workspace-write", tmp_path / "tasks", thresholds=_LIMITS)

    [failure] = decision.failures
    assert "(1-minute load 3.00 on 1 CPU) is above" in failure


def test_every_failed_check_is_named_in_one_refusal_line(tmp_path, probe):
    tasks = tmp_path / "tasks"
    _record(tasks, "a", pid=11)
    _record(tasks, "b", pid=12)
    probe["probe"] = adm.HostProbe(mem_available_bytes=1 * _GIB, load1=40.0, cpu_count=8, proc_available=True)

    decision = adm.evaluate("workspace-write", tasks, pid_alive=lambda _pid: True, thresholds=_LIMITS)

    line = decision.refusal_line()
    assert "\n" not in line
    assert len(decision.failures) == 3
    for name in (adm.ENV_MAX_LIVE_WRITE_WORKERS, adm.ENV_MIN_MEM_AVAILABLE_GIB, adm.ENV_MAX_LOAD_PER_CPU):
        assert name in line


def finish_settings_alerts() -> None:
    for thread in threading.enumerate():
        if thread.name == "settings-alert":
            thread.join(10)


@pytest.mark.parametrize("broken", ["{", '{"admission": {"max_load_per_cpu": "high"}}', '{"admission": {"max_lod": 1}}'])
def test_malformed_limits_keep_the_last_good_ones_and_alert_once(tmp_path, monkeypatch, broken):
    """Defect class: a typo in the limits file stops every dispatch, or quietly restores the packaged limits."""
    alerts: list[str] = []
    monkeypatch.setattr(adm, "post_disk_alert", lambda body, _key: alerts.append(body))

    def override(name: str, text: str) -> tuple[Path, dict[str, str]]:
        folder = tmp_path / name
        folder.mkdir(mode=0o755)
        path = folder / "admission_limits.json"
        path.write_text(text, encoding="utf-8")
        path.chmod(0o644)
        return path, {"LU_CONFIG_DIR": str(folder), "LU_STATE_ROOT": os.environ["LU_STATE_ROOT"]}

    def in_force() -> tuple[float, bool, float]:  # every reader of the file in one dispatch
        caps = dispatcher_admission.load_worker_memory_caps_gib(env)
        return adm.config_defaults(env).max_load_per_cpu, queue.enabled(), caps["read-only"]

    path, env = override(
        "settings", '{"admission": {"max_load_per_cpu": 0.5, "queue_starts": true, "worker_mem_cap_gib": {"read-only": 3}}}')
    monkeypatch.setenv("LU_CONFIG_DIR", env["LU_CONFIG_DIR"])
    assert in_force() == (0.5, True, 3.0)

    path.write_text(broken, encoding="utf-8")
    config_layer.loader.clear_runtime_cache("admission_limits.json")  # the next decision is another process
    for _ in range(2):
        assert in_force() == (0.5, True, 3.0)
        finish_settings_alerts()
    assert len(alerts) == 1 and str(tmp_path) not in alerts[0]

    path.write_text('{"admission": {"max_load_per_cpu": 0.75}}', encoding="utf-8")
    assert adm.config_defaults(env).max_load_per_cpu == 0.75  # a repaired file wins over the kept limits

    _other, other_env = override("other", broken)  # these last good limits belong to another settings directory
    with pytest.raises(ValueError, match=r"admission_limits\.json"):
        adm.config_defaults(other_env)


def test_limits_need_no_state_directory(tmp_path):
    """Defect class: a caller without a usable state root loses valid limits with the place to keep them."""
    for environ in ({}, {"LU_STATE_ROOT": str(tmp_path / "missing")}):
        assert adm.config_defaults(environ).max_load_per_cpu == 1.0
    adm.keep_last_good(tmp_path / "batch_state" / "x.last-good.json", b"{}", lambda: True)
    assert not (tmp_path / "batch_state").exists()  # nor does keeping them create one


def test_a_rejected_settings_alert_survives_a_kill_a_failure_and_a_race(tmp_path, monkeypatch):
    """Defect class: an interrupted post silences the alert for good, or a failing one delays every admission."""
    marker, posts, errors = tmp_path / "limits.rejected", [], [KeyboardInterrupt(), RuntimeError("down")]

    def post(_body: str, key: str) -> None:
        posts.append(key)
        if errors:
            raise errors.pop(0)

    monkeypatch.setattr(adm, "post_disk_alert", post)
    with pytest.raises(KeyboardInterrupt):
        adm.alert_rejected_settings(marker, b"bad", "one")
    with marker.open("rb") as other:  # another admission is alerting
        fcntl.flock(other, fcntl.LOCK_EX)
        adm.alert_rejected_settings(marker, b"bad", "one")
    assert len(posts) == 1
    for _ in range(2):
        adm.alert_rejected_settings(marker, b"bad", "one")  # fails once, then waits for the retry time
    assert len(posts) == 2
    monkeypatch.setattr(adm, "DISK_ALERT_RETRY_S", 0.0)
    for _ in range(2):
        adm.alert_rejected_settings(marker, b"bad", "one")
    assert len(posts) == 3 and len(set(posts)) == 1  # Fleet Comms drops a repeat of a post that did arrive
    adm.alert_rejected_settings(marker, b"worse", "two")  # another rejected version
    assert len(set(posts)) == 2


def test_a_settings_alert_never_delays_the_decision(tmp_path, monkeypatch):
    """Defect class: admission waits for a slow Fleet Comms before it uses the last good settings."""
    release, done = threading.Event(), threading.Event()
    monkeypatch.setattr(adm, "post_disk_alert", lambda _body, _key: (release.wait(10), done.set()))
    adm.report_rejected_settings(tmp_path / "x.last-good.json", b"bad", "one")
    assert not done.is_set()  # the caller went on while the post was still running
    release.set()
    assert done.wait(10)


def test_a_slow_reader_does_not_restore_older_limits(tmp_path, monkeypatch):
    """Defect class: a dispatch that read the limits before an edit stores them over the newer ones."""
    path = tmp_path / "admission_limits.json"
    env = {"LU_CONFIG_DIR": str(tmp_path), "LU_STATE_ROOT": os.environ["LU_STATE_ROOT"]}
    tmp_path.chmod(0o755)

    def write(text: str) -> None:
        path.write_text(text, encoding="utf-8")
        path.chmod(0o644)
        config_layer.loader.clear_runtime_cache("admission_limits.json")

    keep = adm.keep_last_good

    def edited_meanwhile(*args) -> None:
        monkeypatch.setattr(adm, "keep_last_good", keep)
        write('{"admission": {"max_load_per_cpu": 0.25}}')
        assert adm.config_defaults(env).max_load_per_cpu == 0.25
        keep(*args)

    monkeypatch.setattr(adm, "keep_last_good", edited_meanwhile)
    write('{"admission": {"max_load_per_cpu": 0.75}}')
    assert adm.config_defaults(env).max_load_per_cpu == 0.75
    write("{")
    assert adm.config_defaults(env).max_load_per_cpu == 0.25


@pytest.mark.parametrize("mode", ["read-only", "research"])
def test_read_only_admission_ignores_load(tmp_path, probe, mode):
    """Every local non-write mode must defer above the configured limit, even with pool headroom."""
    tasks = tmp_path / "tasks"
    limits = replace(_LIMITS, max_live_write_workers=0)
    probe["probe"] = adm.HostProbe(mem_available_bytes=64 * _GIB, load1=14.0, cpu_count=8, proc_available=True)
    busy = adm.evaluate(mode, tasks, thresholds=limits)
    assert not busy.admitted
    assert busy.to_record()["load_defer"] == "above_limit"
    # Monitor compares the two memory fields to attribute a refusal, even for an override.
    assert busy.to_record()["min_mem_available_gib"] == limits.min_mem_available_gib
    assert busy.to_record(force_reason="override")["min_mem_available_gib"] == limits.min_mem_available_gib
    assert "load 1.75 per CPU" in busy.refusal_line()
    assert "Retry" in busy.refusal_line() and "1.5" in busy.refusal_line()
    assert "MemAvailable" not in busy.refusal_line()
    refusal, _ = adm.read_only_routes_admission(tasks, ["codex", "claude"], thresholds=limits)
    assert refusal and "load 1.75 per CPU" in refusal

    # The write cap does not hold a reader when load recovers and MemAvailable is above the floor.
    for load1 in (12.0, 10.0):
        probe["probe"] = replace(probe["probe"], load1=load1)
        allowed = adm.evaluate(mode, tasks, thresholds=limits)
        assert allowed.admitted and allowed.to_record()["load_defer"] is None
        assert allowed.to_record()["min_mem_available_gib"] == limits.min_mem_available_gib
        assert allowed.to_record()["load_per_cpu"] == load1 / 8
        assert "live write workers" not in allowed.summary()
        assert f"MemAvailable 64.0 GiB (floor {limits.min_mem_available_gib:g} GiB)" in allowed.summary()


@pytest.mark.parametrize("mode", ["read-only", "research"])
def test_read_only_admission_refuses_below_mem_available_floor(tmp_path, probe, mode):
    """Defect class: read-only starts on main bypass the fixed MemAvailable floor and exhaust host headroom once warm/idle burst reserves are charged at measured use (#2960 F3)."""
    tasks = tmp_path / "tasks"
    defaults = adm.load_thresholds({})
    assert defaults.min_mem_available_gib == 4.0

    probe["probe"] = adm.HostProbe(mem_available_bytes=int(3.9 * _GIB), load1=0.0, cpu_count=8, proc_available=True)
    refused = adm.evaluate(mode, tasks, thresholds=defaults)
    assert not refused.admitted
    assert any("MemAvailable 3.9 GiB is below the floor of 4 GiB" in f for f in refused.failures)
    assert refused.to_record()["min_mem_available_gib"] == 4.0
    assert refused.to_record()["load_defer"] is None

    probe["probe"] = adm.HostProbe(mem_available_bytes=int(4.0 * _GIB), load1=0.0, cpu_count=8, proc_available=True)
    admitted = adm.evaluate(mode, tasks, thresholds=defaults)
    assert admitted.admitted, admitted.failures
    assert "MemAvailable 4.0 GiB (floor 4 GiB)" in admitted.summary()


@pytest.mark.parametrize(("load1", "cpus"), [(None, 8), (1.0, None), (1.0, 0), (math.nan, 8), (math.inf, 8), (-1.0, 8)])
def test_read_only_admission_fails_closed_on_unavailable_load(tmp_path, probe, load1, cpus):
    """An unreadable sample or missing denominator must not admit readers or break the refusal record."""
    probe["probe"] = replace(_healthy_probe(), load1=load1, cpu_count=cpus)
    decision = adm.evaluate("read-only", tmp_path, thresholds=_LIMITS)
    assert not decision.admitted
    assert "load per CPU unavailable" in decision.refusal_line()
    assert "Retry" in decision.refusal_line()
    record = decision.to_record()
    assert record["load_defer"] == "unavailable" and record["load_per_cpu"] is None
    json.dumps(record, allow_nan=False)


@pytest.mark.parametrize("mode", ["workspace-write", "read-only"])
@pytest.mark.parametrize(("load1", "shown"), [
    (8.0, "host CPU load was within the limit"),
    (12.0, "host CPU load was within the limit"),
    (12.003, "host CPU load is above the limit"),  # 1.500375 per CPU: the record rounds it to the limit, 1.5
    (None, "host CPU load could not be read"),
])
def test_monitor_shows_admissions_own_load_verdict(tmp_path, probe, mode, load1, shown):
    """Defect class: the Monitor judges the rounded load again and contradicts the decision it reports."""
    from lu_machinery.api import runtime_router

    probe["probe"] = replace(_healthy_probe(), load1=load1, cpu_count=8)
    decision = adm.evaluate(mode, tmp_path / "tasks", thresholds=replace(_LIMITS, max_load_per_cpu=1.5))
    record = {"admission": json.loads(json.dumps(decision.to_record()))}

    row = runtime_router._routing_admission(
        record, write=mode == "workspace-write", refusal=None if decision.admitted else "admission_capacity",
    )

    assert row["state"] == ("admitted" if decision.admitted else "deferred")
    assert shown in row["reason"]
    if mode == "read-only" and not decision.admitted:  # a record from before limits_hit still names its load verdict
        del record["admission"]["limits_hit"]
        assert shown in runtime_router._routing_admission(record, write=False, refusal="admission_capacity")["reason"]


@pytest.mark.parametrize(("load1", "shown"), [(8.0, "was within the limit"), (None, "could not be read")])
def test_monitor_keeps_the_load_verdict_when_another_limit_defers(tmp_path, probe, load1, shown):
    """Defect class: a start another limit refused no longer says what admission made of the host load."""
    from lu_machinery.api import runtime_router

    probe["probe"] = replace(_healthy_probe(), load1=load1, cpu_count=8)
    decision = adm.evaluate("workspace-write", tmp_path / "tasks", thresholds=replace(_LIMITS, max_live_write_workers=0))

    reason = runtime_router._routing_admission(
        {"admission": decision.to_record()}, write=True, refusal="admission_capacity")["reason"]

    assert "write-worker cap was reached" in reason and f"host CPU load {shown}" in reason


def test_monitor_names_every_limit_admission_can_hit():
    """Defect class: a new admission limit the Monitor shows only as "another admission check"."""
    from lu_machinery.api import runtime_router

    source = Path(adm.__file__).read_text(encoding="utf-8")
    names = set(re.findall(r'LimitFailure\(\s*"([a-z_]+)"', source)) | {"load", "memory_pressure"}
    assert names == set(runtime_router._ROUTING_LIMITS)


def test_without_proc_memory_and_cpu_are_unknown_and_only_the_cap_applies(tmp_path, monkeypatch):
    missing_proc = tmp_path / "no-proc"
    no_proc_probe = adm.read_host(missing_proc)
    assert no_proc_probe == adm.HostProbe(
        mem_available_bytes=None, load1=None, cpu_count=os.cpu_count(), proc_available=False
    )
    monkeypatch.setattr(adm, "probe_host", lambda *_a, **_k: no_proc_probe)
    tasks = tmp_path / "tasks"
    _record(tasks, "a", pid=11)

    admitted = adm.evaluate("workspace-write", tasks, pid_alive=lambda _pid: True, thresholds=_LIMITS)
    assert admitted.admitted
    summary = admitted.summary()
    assert "MemAvailable unknown" in summary
    assert "load unknown" in summary
    assert "only the worker cap is enforced" in summary

    _record(tasks, "b", pid=12)
    refused = adm.evaluate("workspace-write", tasks, pid_alive=lambda _pid: True, thresholds=_LIMITS)
    assert not refused.admitted
    assert [f.split(" reached")[0] for f in refused.failures] == ["live write workers 2/2"]


def test_probe_host_reads_meminfo_and_loadavg(tmp_path):
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "meminfo").write_text("MemTotal:       12582912 kB\nMemAvailable:    2621440 kB\n", encoding="ascii")
    (proc / "loadavg").write_text("3.25 2.00 1.00 2/900 12345\n", encoding="ascii")
    (proc / "stat").write_text("cpu  100 2 30 400 5 6 7 8 9 10\ncpu0 10 0 3 40 0 0 0 0 0 0\n", encoding="ascii")

    probe = adm.read_host(proc)

    assert probe.proc_available
    assert probe.mem_available_bytes == 2621440 * 1024
    assert probe.mem_available_gib == pytest.approx(2.5)
    assert (probe.load1, probe.load5) == (3.25, 2.0)
    assert probe.cpu_steal_ticks == 8
    assert probe.cpu_total_ticks == 558
    snapshot = adm.AdmissionDecision(
        mode="workspace-write", admitted=True, thresholds=_LIMITS, probe=probe
    ).to_record()
    assert (snapshot["cpu_steal_ticks"], snapshot["cpu_total_ticks"]) == (8, 558)


@pytest.mark.parametrize("stat_text", ["", "cpu  1 2 3\n", "cpu  1 2 3 4 5 6 7 invalid\n", "cpu  1 2 3 4 5 6 7 -1\n"])
def test_probe_host_marks_invalid_cpu_steal_unknown(tmp_path, stat_text):
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "stat").write_text(stat_text, encoding="ascii")

    probe = adm.read_host(proc)

    assert probe.cpu_steal_ticks is None
    assert probe.cpu_total_ticks is None


def test_thresholds_default_to_config_and_honour_env_overrides():
    from lu_machinery import config

    defaults = adm.load_thresholds({})
    assert defaults == adm.Thresholds(
        max_live_write_workers=config.DISPATCH_MAX_LIVE_WRITE_WORKERS,
        min_mem_available_gib=config.DISPATCH_MIN_MEM_AVAILABLE_GIB,
        max_load_per_cpu=config.DISPATCH_MAX_LOAD_PER_CPU,
    )
    assert (
        defaults.max_live_write_workers,
        defaults.min_mem_available_gib,
        defaults.max_load_per_cpu,
        defaults.worker_mem_reserve_gib,
        defaults.pool_burst_margin_gib,
    ) == (2, 4.0, 1.0, 2.5, 0.0)

    overridden = adm.load_thresholds(
        {
            adm.ENV_MAX_LIVE_WRITE_WORKERS: "0",
            adm.ENV_MIN_MEM_AVAILABLE_GIB: "6",
            adm.ENV_MAX_LOAD_PER_CPU: "0.75",
        }
    )
    assert overridden == adm.Thresholds(max_live_write_workers=0, min_mem_available_gib=6.0, max_load_per_cpu=0.75)


def test_defaults_allow_cap_slots_and_refuse_below_the_floor(tmp_path, probe):
    tasks = tmp_path / "tasks"
    defaults = adm.load_thresholds({})
    _record(tasks, "writer-00", pid=1000)

    before_cap = adm.evaluate("workspace-write", tasks, pid_alive=lambda _pid: True, thresholds=defaults)
    assert before_cap.admitted
    assert "live write workers 1/2" in before_cap.summary()

    _record(tasks, "writer-01", pid=1001)
    at_cap = adm.evaluate("workspace-write", tasks, pid_alive=lambda _pid: True, thresholds=defaults)
    assert not at_cap.admitted
    assert "live write workers 2/2 reached the cap" in at_cap.failures[0]

    probe["probe"] = adm.HostProbe(mem_available_bytes=int(3.9 * _GIB), load1=0.0, cpu_count=8, proc_available=True)
    below_floor = adm.evaluate("workspace-write", tmp_path / "empty", thresholds=defaults)
    assert not below_floor.admitted
    assert "below the floor of 4 GiB" in below_floor.failures[0]


@pytest.mark.parametrize(
    ("name", "raw"),
    [
        (adm.ENV_MAX_LIVE_WRITE_WORKERS, "five"),
        (adm.ENV_MAX_LIVE_WRITE_WORKERS, "2.5"),
        (adm.ENV_MAX_LIVE_WRITE_WORKERS_PER_METER_UNKNOWN, "0"),
        (adm.ENV_MAX_LIVE_WRITE_WORKERS_PER_METER_UNKNOWN, "-1"),
        (adm.ENV_MAX_LIVE_WRITE_WORKERS_PER_METER_UNKNOWN, "2.5"),
        (adm.ENV_MAX_LIVE_WRITE_WORKERS_PER_METER_UNKNOWN, "two"),
        (adm.ENV_MIN_MEM_AVAILABLE_GIB, "-1"),
        (adm.ENV_MAX_LOAD_PER_CPU, "nan"),
        (adm.ENV_WORKER_MEM_RESERVE_GIB, "inf"),
        (adm.ENV_WORKER_MEM_WARMUP_S, "-5"),
        (adm.ENV_WORKER_MEM_DECAY_MARGIN, "0.9"),
        (adm.ENV_WORKER_MEM_DECAY_FLOOR_GIB, "inf"),
        (adm.ENV_WORKER_MEM_RESERVE_MATRIX_GIB, "not-json"),
        (adm.ENV_WORKER_MEM_RESERVE_MATRIX_GIB, "[]"),
        (adm.ENV_WORKER_MEM_RESERVE_MATRIX_GIB, '{"agy-readonly": 0.5}'),
        (adm.ENV_WORKER_MEM_RESERVE_MATRIX_GIB, '{"agy:read-only": -1}'),
        (adm.ENV_WORKER_MEM_RESERVE_MATRIX_GIB, '{"agy:read-only": true}'),
        (adm.ENV_WORKER_MEM_RESERVE_MATRIX_GIB, '{"agy:read-only": NaN}'),
        (adm.ENV_WORKER_MEM_RESERVE_MATRIX_GIB, '{"agy:read-only": 0.5, "agy:read-only": 0.6}'),
    ],
)
def test_invalid_threshold_env_is_rejected(name, raw):
    with pytest.raises(ValueError, match=name):
        adm.load_thresholds({name: raw})


def test_admission_lock_is_exclusive_across_holders(tmp_path):
    tasks = tmp_path / "tasks"
    with adm.admission_lock(tasks), pytest.raises(adm.AdmissionLockTimeout), adm.admission_lock(tasks, timeout_s=0.1):
        pass
    # Released on exit: the next holder gets it at once.
    with adm.admission_lock(tasks, timeout_s=0.1):
        pass
    assert (tasks / adm.LOCK_FILE_NAME).is_file()


# --- #8717: pid-less records owned by a live dispatcher --------------------------------------


def _own_identity() -> dict:
    return worktree_prep.process_identity(os.getpid())


def _pidless_owned_record(tasks_dir: Path, task_id: str, *, block: str, owner: dict, age_s: float) -> Path:
    """A pid-less ``spawning`` write record whose ``block`` (worktree_prep or admission_hold) names ``owner``."""
    return _record(
        tasks_dir,
        task_id,
        status="spawning",
        pid=None,
        started_at=(datetime.now(UTC) - timedelta(seconds=age_s)).isoformat(),
        **{block: {"run_nonce": f"nonce-{task_id}", "owner_pid": owner["pid"], "owner_start": owner["start"]}},
    )


@pytest.mark.parametrize("block", ["worktree_prep", adm.ADMISSION_HOLD_KEY])
def test_pidless_record_of_a_live_dispatcher_holds_a_slot_past_the_grace_window(tmp_path, probe, block):
    """A slow ``git worktree add`` (up to 900 s) keeps its admitted slot while the dispatcher lives."""
    tasks = tmp_path / "tasks"
    _pidless_owned_record(tasks, "slow-prep", block=block, owner=_own_identity(), age_s=300)
    assert adm.PIDLESS_SPAWNING_GRACE_S < 300

    decision = adm.evaluate("workspace-write", tasks, thresholds=_LIMITS)

    assert decision.live_task_ids == ("slow-prep",)
    assert decision.dead_task_ids == ()


@pytest.mark.parametrize("block", ["worktree_prep", adm.ADMISSION_HOLD_KEY])
def test_pidless_record_of_a_dead_dispatcher_is_not_counted_and_is_handed_to_the_sweeper(tmp_path, probe, block):
    from tests.worktree_prep_helpers import exited_process_identity

    tasks = tmp_path / "tasks"
    pid, start = exited_process_identity()
    path = _pidless_owned_record(tasks, "orphan", block=block, owner={"pid": pid, "start": start}, age_s=10)
    swept: list[Path] = []

    decision = adm.evaluate("workspace-write", tasks, on_dead=lambda p, _state: swept.append(p), thresholds=_LIMITS)

    assert decision.live_task_ids == ()
    assert decision.dead_task_ids == ("orphan",)
    assert swept == [path]


def test_pidless_record_of_a_gone_dispatcher_without_start_time_is_not_counted_or_swept(tmp_path, probe):
    """Without a recorded start time a missing pid frees the slot, but is no proof for marking it crashed."""
    from tests.worktree_prep_helpers import exited_process_identity

    tasks = tmp_path / "tasks"
    pid, _start = exited_process_identity()
    _pidless_owned_record(tasks, "no-start", block="worktree_prep", owner={"pid": pid, "start": None}, age_s=10)

    decision = adm.evaluate("workspace-write", tasks, on_dead=lambda *_a: pytest.fail("no proof"), thresholds=_LIMITS)

    assert decision.live_task_ids == ()
    assert decision.dead_task_ids == ()


@pytest.fixture(autouse=True)
def _omit_live_slice(monkeypatch):
    """Admission fixtures do not read the host's lu-dispatch.slice."""
    monkeypatch.setattr(adm, "slice_usage_clause", lambda: None)


def test_summary_adds_active_slice_use_without_changing_the_decision(tmp_path, probe, monkeypatch):
    tasks = tmp_path / "tasks"
    _record(tasks, "writer", pid=11)
    monkeypatch.setattr(adm, "slice_usage_clause", lambda: "lu-dispatch.slice 0.4/11.0 GiB")

    decision = adm.evaluate("workspace-write", tasks, pid_alive=lambda _pid: True, thresholds=_LIMITS)

    assert decision.admitted
    assert decision.failures == ()
    assert "lu-dispatch.slice 0.4/11.0 GiB" in decision.summary()


def test_summary_omits_the_slice_when_it_is_not_reported(tmp_path, probe):
    tasks = tmp_path / "tasks"
    _record(tasks, "writer", pid=11)

    summary = adm.evaluate("workspace-write", tasks, pid_alive=lambda _pid: True, thresholds=_LIMITS).summary()

    assert "lu-dispatch.slice" not in summary


# --- Shared lu.slice pool headroom (#9975) --------------------------------------------------


def _fake_pool(
    directory: Path, *, current: int, file_cache: int, high: int = 21 * _GIB, peak: int | None = None
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "memory.current").write_text(f"{current}\n", encoding="ascii")
    (directory / "memory.high").write_text(f"{high}\n", encoding="ascii")
    (directory / "memory.max").write_text(f"{23 * _GIB}\n", encoding="ascii")
    (directory / "memory.stat").write_text(f"active_file {file_cache}\ninactive_file 0\n", encoding="ascii")
    if peak is not None:
        (directory / "memory.peak").write_text(f"{peak}\n", encoding="ascii")
    return directory


def test_full_shared_pool_refuses_a_write_worker(tmp_path, probe, monkeypatch):
    pool = _fake_pool(tmp_path / "lu.slice", current=21 * _GIB, file_cache=_GIB // 2)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    tasks = tmp_path / "tasks"

    decision = adm.evaluate("workspace-write", tasks, pid_alive=lambda _pid: True, thresholds=_LIMITS)

    assert not decision.admitted
    [failure] = decision.failures
    assert failure == (
        "lu.slice committed memory 20.5 GiB (non-cache use 20.5 GiB plus 0.0 GiB of reserves not yet used by "
        "0 live worker(s) of every mode; 0 unmeasured, 0 decayed) plus a 2.5 GiB worker reserve (default) exceeds "
        "MemoryHigh 21.0 GiB less 3.5 GiB read-only headroom "
        "(DISPATCH_WRITE_ADMISSION_HEADROOM_GIB=3.5, DISPATCH_WORKER_MEM_RESERVE_GIB=2.5)"
    )
    record = decision.to_record()
    assert record["pool_nonreclaimable_gib"] == 20.5
    assert record["pool_file_cache_gib"] == 0.5
    assert record["pool_limit_gib"] == 21.0
    assert record["worker_mem_reserve_gib"] == 2.5
    assert record["worker_mem_reserve_class"] == "default"
    assert record["pool_check_skipped"] is None


def _slice_limits() -> adm.Thresholds:
    """Reserves and headroom of the slice tests, whatever the deployment configures."""
    return replace(
        _LIMITS, write_admission_headroom_gib=3.5,
        worker_mem_reserve_matrix_gib=(("agy:read-only", 0.6), ("codex:read-only", 0.6), ("codex:workspace-write", 2.5)),
    )


@pytest.mark.parametrize(
    ("mode", "used", "ceiling"),
    [
        # Reader: 0.6 GiB reserve against the whole inner limit. Writer: 2.5 GiB, and 3.5 GiB must stay free for readers.
        ("read-only", 9.4, "MemoryHigh 10.0 GiB ("),
        ("workspace-write", 4.0, "MemoryHigh 10.0 GiB less 3.5 GiB read-only headroom "),
    ],
)
def test_start_waits_for_room_in_the_workers_own_slice_while_the_pool_has_plenty(
    tmp_path, probe, monkeypatch, mode, used, ceiling
):
    """A full lu-dispatch.slice inside a half-empty lu.slice admitted workers that did not fit (#2960)."""
    pool = _fake_pool(tmp_path / "lu.slice", current=12 * _GIB, file_cache=2 * _GIB, high=40 * _GIB)
    inner = pool / "lu-dispatch.slice"
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    limits = replace(_slice_limits(), worker_start_percent=None)  # Isolate the original reservation boundary.

    def start(noncache: float) -> adm.AdmissionDecision:
        _fake_pool(inner, current=math.floor(noncache * _GIB) + 2 * _GIB, file_cache=2 * _GIB, high=10 * _GIB)
        return adm.evaluate(mode, tmp_path / "tasks", thresholds=limits, agent="codex")

    roomy, full = start(used), start(used + 0.1)

    assert roomy.admitted, roomy.failures
    assert not full.admitted
    [failure] = full.failures
    assert failure.limit == "worker_memory_pool"  # The queue waits for this limit.
    assert failure.startswith("lu-dispatch.slice committed memory ")
    assert f"exceeds {ceiling}" in failure
    record = full.to_record()
    assert record["pool_binding_group"] == "lu-dispatch.slice"
    assert record["pool_limit_gib"] == 40.0
    assert record["dispatch_limit_gib"] == 10.0
    assert record["dispatch_nonreclaimable_gib"] == round(used + 0.1, 2)
    assert record["pool_committed_gib"] == record["dispatch_nonreclaimable_gib"]
    # A later replay needs the inner group's exact sample, which no record held before.
    attribution = record["psi_shadow"]["attribution"]
    assert (attribution["pool_limit_bytes"], attribution["dispatch_limit_bytes"]) == (40 * _GIB, 10 * _GIB)


@pytest.mark.parametrize("mode", ["read-only", "workspace-write"])
def test_unreadable_worker_slice_refuses_as_an_unknown_host_reading(tmp_path, probe, monkeypatch, mode):
    pool = _fake_pool(tmp_path / "lu.slice", current=_GIB, file_cache=0, high=40 * _GIB)
    inner = _fake_pool(pool / "lu-dispatch.slice", current=_GIB, file_cache=0, high=30 * _GIB)
    (inner / "memory.high").write_text("30G\n", encoding="ascii")
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))

    decision = adm.evaluate(mode, tmp_path / "tasks", thresholds=_LIMITS)

    assert not decision.admitted
    [failure] = decision.failures
    assert failure.limit == "host_reading"
    assert "lu-dispatch.slice memory.high is neither a number nor 'max'" in failure


def test_release_preflight_reads_the_workers_own_slice(tmp_path, probe, monkeypatch):
    pool = _fake_pool(tmp_path / "lu.slice", current=9 * _GIB, file_cache=0, high=40 * _GIB)
    _fake_pool(pool / "lu-dispatch.slice", current=9 * _GIB, file_cache=0, high=10 * _GIB)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))

    refusal, status = adm.read_only_routes_admission(tmp_path / "tasks", ("agy", "codex"), thresholds=_slice_limits())

    assert refusal is not None and refusal.limit == "worker_memory_pool"
    assert status.startswith("lu-dispatch.slice committed 9.0 GiB of MemoryHigh 10.0 GiB")


def test_file_cache_does_not_count_against_the_pool(tmp_path, probe, monkeypatch):
    pool = _fake_pool(tmp_path / "lu.slice", current=28 * _GIB, file_cache=14 * _GIB)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))

    decision = adm.evaluate("workspace-write", tmp_path / "tasks", thresholds=_LIMITS)

    assert decision.admitted
    assert "lu.slice 14.0/21.0 GiB non-cache (+14.0 GiB file cache; worker reserve 2.5 GiB)" in decision.summary()


def test_worker_reserve_env_override_changes_the_pool_decision(tmp_path, probe, monkeypatch):
    # 15 + 2.5 fits the 21 - 3.5 GiB write ceiling exactly; 15 + 5.5 does not.
    pool = _fake_pool(tmp_path / "lu.slice", current=15 * _GIB, file_cache=0)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    tasks = tmp_path / "tasks"

    roomy = adm.evaluate("workspace-write", tasks, thresholds=_LIMITS)
    strict = adm.evaluate(
        "workspace-write", tasks, thresholds=adm.load_thresholds({adm.ENV_WORKER_MEM_RESERVE_GIB: "5.5"})
    )

    assert roomy.admitted
    assert not strict.admitted
    assert any("DISPATCH_WORKER_MEM_RESERVE_GIB=5.5" in failure for failure in strict.failures)


def test_missing_pool_cgroup_skips_the_check_and_logs_why(tmp_path, probe, monkeypatch, caplog):
    monkeypatch.setenv("LU_SLICE_CGROUP", str(tmp_path / "absent" / "lu.slice"))

    with caplog.at_level("WARNING", logger=adm.__name__):
        decision = adm.evaluate("workspace-write", tmp_path / "tasks", thresholds=_LIMITS)

    assert decision.admitted
    assert "lu.slice pool check skipped (lu.slice memory.current unavailable: " in decision.summary()
    assert str(tmp_path) not in decision.summary()
    assert "memory.current unavailable" in decision.to_record()["pool_check_skipped"]
    [warning] = [r for r in caplog.records if "shared pool check skipped" in r.getMessage()]
    assert warning.levelname == "WARNING"


def test_malformed_memory_high_skips_with_reason_in_the_admitted_line(tmp_path, probe, monkeypatch, caplog):
    pool = _fake_pool(tmp_path / "lu.slice", current=25 * _GIB, file_cache=0)
    (pool / "memory.high").write_text("28G\n", encoding="ascii")
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))

    with caplog.at_level("WARNING", logger=adm.__name__):
        decision = adm.evaluate("workspace-write", tmp_path / "tasks", thresholds=_LIMITS)

    assert decision.admitted
    assert "lu.slice pool check skipped (lu.slice memory.high is neither a number nor 'max')" in decision.summary()
    assert "memory.high is neither a number nor 'max'" in caplog.text


def test_healthy_test_host_never_reads_the_real_pool(tmp_path, probe, monkeypatch):
    monkeypatch.delenv("LU_SLICE_CGROUP", raising=False)
    monkeypatch.setattr(adm.pool_headroom, "check_pool", lambda *_a, **_k: pytest.fail("real pool read"))

    decision = adm.evaluate("workspace-write", tmp_path / "tasks", thresholds=_LIMITS)

    assert decision.admitted
    assert decision.pool is not None
    assert decision.pool.skipped == "test host"
    assert "lu.slice pool check skipped (test host)" in decision.summary()


def test_pool_check_reserves_memory_for_every_live_worker_of_any_mode(tmp_path, monkeypatch):
    """Defect class: admission admits a burst whose already-admitted workers have not yet grown (#2107).

    The pool shows only what workers use now. Live workers of every mode (read-only, write, orchestrator turn,
    pid-less admission hold) still owe the rest of their reserve, so a new worker of any mode must be refused once
    that committed memory plus its own reserve exceeds the pool limit. A grown worker counts at its measured size.
    """
    pool = _fake_pool(tmp_path / "lu.slice", current=10 * _GIB, file_cache=0)
    grown = _fake_pool(pool / "lu-dispatch.slice" / "grown-unit.scope", current=4 * _GIB, file_cache=0)
    young = _fake_pool(pool / "lu-dispatch.slice" / "young-unit.scope", current=_GIB, file_cache=0)
    assert grown.is_dir() and young.is_dir()
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    monkeypatch.setattr(adm, "probe_host", lambda *_a, **_k: _healthy_probe())
    tasks = tmp_path / "tasks"
    _record(tasks, "grown-reader", pid=11, mode="read-only", launch_mode="scope", launch_unit="grown-unit")
    _record(tasks, "young-reader", pid=12, mode="read-only", launch_mode="scope", launch_unit="young-unit")
    _record(tasks, "unmeasured-reader", pid=13, mode="read-only", launch_mode="popen-fallback")
    _record(tasks, "turn", pid=14, orchestrator={"stream": "epic:1"})
    _record(tasks, "hold", pid=None, status="spawning", mode="read-only")
    limits = replace(_LIMITS, max_live_write_workers=10)

    decisions = {
        mode: adm.evaluate(mode, tasks, pid_alive=lambda _pid: True, thresholds=limits)
        for mode in ("read-only", "workspace-write")
    }

    # 10 GiB used; grown 4 GiB owes nothing, young 1 GiB owes 1.5, three unmeasured owe 2.5 each: 19 GiB committed.
    for mode, decision in decisions.items():
        assert not decision.admitted, mode
        assert decision.live_worker_ids == ("grown-reader", "hold", "turn", "unmeasured-reader", "young-reader")
        [failure] = decision.failures
        assert failure.startswith("lu.slice committed memory 19.0 GiB (non-cache use 10.0 GiB plus 9.0 GiB")
        assert "5 live worker(s) of every mode" in failure
        assert "exceeds MemoryHigh 21.0 GiB" in failure
        assert "default [5.00 GiB measured, 9.00 GiB unused reserve, 3 unmeasured]" in failure
        record = decision.to_record()
        assert record["live_workers"] == 5
        assert record["pool_committed_gib"] == 19.0
    with pytest.raises(host_admission.Refused) as refused:
        host_admission.report(decisions["read-only"])
    assert refused.value.code == 3
    assert "lu.slice committed memory 19.0 GiB" in str(refused.value)
    roomy = replace(limits, worker_mem_reserve_gib=2.0)
    assert adm.evaluate("read-only", tasks, pid_alive=lambda _pid: True, thresholds=roomy).admitted


def test_readonly_cloud_worker_uses_mode_reserve(tmp_path, probe, monkeypatch):
    """Defect class: flat-reserve over-booking of read-only cloud workers and settled scopes (#2121)."""
    now = datetime(2026, 12, 4, 23, 0, tzinfo=UTC)
    pool = _fake_pool(tmp_path / "lu.slice", current=6 * _GIB, file_cache=0, high=24 * _GIB)
    # Warm scoped AGY reader (launched 180 s ago, nonrec 0.25 GiB -> decays to 0.3125 GiB, pending 0.0625 GiB).
    _fake_pool(
        pool / "lu-dispatch.slice" / "warm-agy.scope",
        current=int(0.25 * _GIB), file_cache=0, peak=int(0.30 * _GIB),
    )
    # Warm scoped Codex reader with 1.2 GiB file cache & 2.6 GiB page-cache peak (nonrec 0.20 GiB -> decays to floor 0.25 GiB, pending 0.05 GiB).
    _fake_pool(
        pool / "lu-dispatch.slice" / "cache-codex.scope",
        current=int(1.40 * _GIB), file_cache=int(1.20 * _GIB), peak=int(2.60 * _GIB),
    )
    # Young scoped Claude reader (admitted 180 s ago, but provider launched 15 s ago < 60 s warmup)
    # -> keeps full class reserve 1.50 GiB (pending 1.20 GiB).
    _fake_pool(
        pool / "lu-dispatch.slice" / "young-claude.scope",
        current=int(0.30 * _GIB), file_cache=0, peak=int(0.32 * _GIB),
    )
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    tasks = tmp_path / "tasks"
    old_ts = (now - timedelta(seconds=180)).isoformat()
    _record(
        tasks, "warm-agy", pid=11, mode="read-only", agent="agy", launch_mode="scope",
        launch_unit="warm-agy", started_at=old_ts, provider_started_at=old_ts,
    )
    _record(
        tasks, "cache-codex", pid=12, mode="read-only", agent="codex", launch_mode="scope",
        launch_unit="cache-codex", started_at=old_ts, provider_started_at=old_ts,
    )
    _record(
        tasks, "young-claude", pid=13, mode="read-only", agent="claude", launch_mode="scope",
        launch_unit="young-claude", started_at=old_ts,
        provider_started_at=(now - timedelta(seconds=15)).isoformat(),
    )

    decision = adm.evaluate(
        "read-only", tasks, pid_alive=lambda _pid: True, thresholds=_LIMITS, now=now, agent="agy",
    )

    assert decision.admitted
    record = decision.to_record()
    assert record["worker_mem_reserve_class"] == "agy:read-only"
    assert record["worker_mem_reserve_gib"] == 0.6
    assert record["pool_decayed_workers"] == 2
    assert record["pool_unmeasured_workers"] == 0
    assert record["pool_measured_worker_bytes"] == (
        int(0.25 * _GIB) + (int(1.40 * _GIB) - int(1.20 * _GIB)) + int(0.30 * _GIB)
    )
    # Under real-use default (pool_burst_margin_gib=0.0), warm workers (warm-agy, cache-codex) are charged at
    # measured use (0 pending) while young-claude (< 60 s warmup) keeps its cold reserve (1.20 GiB pending).
    assert record["pool_pending_gib"] == pytest.approx(1.20, abs=0.02)
    assert record["pool_committed_gib"] == pytest.approx(7.20, abs=0.02)

    # With a positive pool_burst_margin_gib override, warm-worker HWM margins are included up to the cap:
    # Pending = 0.0625 + 0.05 + 1.20 = 1.3125 GiB; committed = 7.3125 GiB (vs 12.75 GiB under flat 2.5 GiB).
    buffered = replace(_LIMITS, pool_burst_margin_gib=2.5)
    buffered_dec = adm.evaluate(
        "read-only", tasks, pid_alive=lambda _pid: True, thresholds=buffered, now=now, agent="agy", record_shadow=False,
    )
    assert buffered_dec.to_record()["pool_pending_gib"] == pytest.approx(1.31, abs=0.02)
    assert buffered_dec.to_record()["pool_committed_gib"] == pytest.approx(7.31, abs=0.02)

    # A sampled spike keeps its reserve through the next window, then expires (observed under positive burst margin,
    # and drops to 0.0 GiB under the real-use 0.0 GiB default once young-claude also warms up).
    _fake_pool(pool / "lu-dispatch.slice" / "warm-agy.scope", current=int(0.40 * _GIB), file_cache=0)
    adm.evaluate("read-only", tasks, pid_alive=lambda _pid: True, thresholds=buffered, now=now, agent="agy")
    _fake_pool(pool / "lu-dispatch.slice" / "warm-agy.scope", current=int(0.25 * _GIB), file_cache=0)
    after_dip = adm.evaluate(
        "read-only", tasks, pid_alive=lambda _pid: True, thresholds=buffered, now=now, agent="agy", record_shadow=False,
    )
    assert after_dip.to_record()["pool_pending_gib"] == pytest.approx(1.50, abs=0.02)
    window = timedelta(seconds=adm.config.DISPATCH_WORKER_MEM_PEAK_WINDOW_S)
    next_window = adm.evaluate(
        "read-only", tasks, pid_alive=lambda _pid: True, thresholds=buffered, now=now + window, agent="agy",
    )
    after_expiry = adm.evaluate(
        "read-only", tasks, pid_alive=lambda _pid: True, thresholds=buffered, now=now + 2 * window, agent="agy",
        record_shadow=False,
    )
    # Claude is now warm too. After the peak expires, buffered mode books only current memory plus margin/floor,
    # while the real-use default books 0.0 GiB pending across all three warm workers.
    assert next_window.to_record()["pool_pending_gib"] == pytest.approx(0.375, abs=0.01)
    assert after_expiry.to_record()["pool_pending_gib"] == pytest.approx(0.1875, abs=0.01)
    real_use_warm = adm.evaluate(
        "read-only", tasks, pid_alive=lambda _pid: True, thresholds=_LIMITS, now=now + 2 * window, agent="agy",
        record_shadow=False,
    )
    assert real_use_warm.to_record()["pool_pending_gib"] == 0.0

    # Reserve matrix and decay settings come from configuration/env, not hardcoded host constants.
    custom = adm.load_thresholds({
        adm.ENV_WORKER_MEM_RESERVE_MATRIX_GIB: '{"agy:read-only": 18.0}',
        adm.ENV_WORKER_MEM_WARMUP_S: "300",
        adm.ENV_WORKER_MEM_DECAY_MARGIN: "1.5",
        adm.ENV_WORKER_MEM_DECAY_FLOOR_GIB: "0.5",
    })
    assert custom.worker_mem_warmup_s == 300.0
    assert custom.worker_mem_decay_margin == 1.5
    assert custom.worker_mem_decay_floor_gib == 0.5
    strict = adm.evaluate(
        "read-only", tasks, pid_alive=lambda _pid: True, thresholds=custom, now=now, agent="agy",
    )
    assert not strict.admitted
    assert "plus a 18 GiB worker reserve (agy:read-only)" in strict.failures[0]


def test_unmeasured_worker_keeps_full_reserve(tmp_path, probe, monkeypatch):
    """Defect class: fail-open when cgroup data, launch time, HWM store, or metadata is missing (#2121)."""
    now = datetime(2026, 12, 4, 23, 0, tzinfo=UTC)
    pool = _fake_pool(tmp_path / "lu.slice", current=10 * _GIB, file_cache=0, high=24 * _GIB)
    # Scoped worker with unreadable memory.stat -> unmeasured, fails closed to full 2.5 GiB reserve.
    broken_scope = pool / "lu-dispatch.slice" / "broken-stat.scope"
    broken_scope.mkdir(parents=True, exist_ok=True)
    (broken_scope / "memory.current").write_text(f"{int(0.25 * _GIB)}\n", encoding="ascii")
    # Scoped worker admitted 300 s ago, but provider_started_at is only 5 s ago -> must not decay (F1).
    _fake_pool(pool / "lu-dispatch.slice" / "fresh-launch.scope", current=int(0.15 * _GIB), file_cache=0)
    # Scoped worker admitted 300 s ago with missing provider_started_at -> must not decay (F1).
    _fake_pool(pool / "lu-dispatch.slice" / "no-launch-ts.scope", current=int(0.25 * _GIB), file_cache=0)
    # Scoped worker with future provider_started_at -> must not decay.
    _fake_pool(pool / "lu-dispatch.slice" / "future-start.scope", current=int(0.25 * _GIB), file_cache=0)
    # Scoped worker with malformed orchestrator field -> fails closed to full 2.5 GiB fallback reserve.
    _fake_pool(pool / "lu-dispatch.slice" / "bad-orch.scope", current=int(0.25 * _GIB), file_cache=0)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    tasks = tmp_path / "tasks"
    old_ts = (now - timedelta(seconds=300)).isoformat()
    # Missing cgroup directory for a running scoped read-only AGY worker -> full fallback reserve 2.5 GiB.
    _record(
        tasks, "missing-cgroup", pid=11, mode="read-only", agent="agy", launch_mode="scope",
        launch_unit="absent-unit", started_at=old_ts, provider_started_at=old_ts,
    )
    # Plain-process fallback for a running read-only AGY worker -> full fallback reserve 2.5 GiB.
    _record(
        tasks, "plain-fallback", pid=12, mode="read-only", agent="agy", launch_mode="popen-fallback",
        started_at=old_ts, provider_started_at=old_ts,
    )
    # Scoped worker missing memory.stat -> unmeasured -> full fallback reserve 2.5 GiB.
    _record(
        tasks, "broken-stat", pid=13, mode="read-only", agent="agy", launch_mode="scope",
        launch_unit="broken-stat", started_at=old_ts, provider_started_at=old_ts,
    )
    # Admitted 300 s ago, launched 5 s ago (claude:workspace-write) -> full 2.5 GiB (pending 2.35 GiB), never decays.
    _record(
        tasks, "fresh-launch", pid=14, mode="workspace-write", agent="claude", launch_mode="scope",
        launch_unit="fresh-launch", started_at=old_ts,
        provider_started_at=(now - timedelta(seconds=5)).isoformat(),
    )
    # Missing provider_started_at despite old started_at -> full class reserve 0.6 GiB (pending 0.35 GiB).
    _record(
        tasks, "no-launch-ts", pid=15, mode="read-only", agent="agy", launch_mode="scope",
        launch_unit="no-launch-ts", started_at=old_ts,
    )
    # Future provider_started_at -> keeps full class reserve 0.6 GiB (pending 0.35 GiB).
    _record(
        tasks, "future-start", pid=16, mode="read-only", agent="agy", launch_mode="scope",
        launch_unit="future-start", started_at=old_ts,
        provider_started_at=(now + timedelta(seconds=10)).isoformat(),
    )
    # Malformed orchestrator metadata -> fails closed to full fallback reserve 2.5 GiB (pending 2.25 GiB).
    _record(
        tasks, "bad-orch", pid=17, mode="workspace-write", agent="claude", launch_mode="scope",
        launch_unit="bad-orch", orchestrator={"stream": "not-canonical"}, started_at=old_ts,
        provider_started_at=old_ts,
    )

    summary = adm.summarize_pool_pending(
        adm.scan_task_records(tasks, pid_alive=lambda _pid: True, now=now).live_workers,
        _LIMITS,
        pool,
        now=now,
        tasks_dir=tasks,
        record_hwm=True,
    )
    pending_list = [entry.pending_bytes for entry in summary.workers]
    assert summary.decayed_workers == 0
    assert summary.unmeasured_workers == 3
    # Every worker fails closed (3 unmeasured at 2.5 GiB = 7.5 GiB; 4 cold/malformed measured workers = 5.3 GiB),
    # and none is warm so cold_pending retains all 12.80 GiB even with pool_burst_margin_gib=0.0.
    assert sum(pending_list) / _GIB == pytest.approx(12.80, abs=0.02)
    assert summary.pending_bytes / _GIB == pytest.approx(12.80, abs=0.02)
    assert pending_list.count(int(2.5 * _GIB)) == 3

    # Unknown provider for the incoming worker also fails closed to worker_mem_reserve_gib (2.5 GiB).
    _fake_pool(pool, current=10 * _GIB, file_cache=0, high=24 * _GIB)
    decision = adm.evaluate(
        "read-only", tasks, pid_alive=lambda _pid: True, thresholds=_LIMITS, now=now, agent="unknown-local",
    )
    assert not decision.admitted  # 10 + 12.80 + 2.5 = 25.30 > 24.0
    record = decision.to_record()
    assert record["worker_mem_reserve_class"] == "default"
    assert record["worker_mem_reserve_gib"] == 2.5
    assert record["pool_unmeasured_workers"] == 3
    assert record["pool_decayed_workers"] == 0

    # Corrupt HWM state fails closed on that cycle and self-heals for the next call; symlink stays untouched and fails closed.
    hwm_tasks = tmp_path / "corrupt-hwm-tasks"
    _fake_pool(pool / "lu-dispatch.slice" / "warm-ok.scope", current=int(0.25 * _GIB), file_cache=0)
    _record(
        hwm_tasks, "warm-ok", pid=18, mode="read-only", agent="agy", launch_mode="scope",
        launch_unit="warm-ok", started_at=old_ts, provider_started_at=old_ts,
    )
    hwm_file = hwm_tasks / adm.POOL_HWM_STATE_NAME
    hwm_file.write_text("{corrupt", encoding="utf-8")
    corrupt_dec = adm.evaluate(
        "read-only", hwm_tasks, pid_alive=lambda _pid: True, thresholds=_LIMITS, now=now, agent="agy",
    )
    assert corrupt_dec.pool_decayed_workers == 0
    assert corrupt_dec.pool_pending_bytes == int(0.6 * _GIB) - int(0.25 * _GIB)
    recovered_dec = adm.evaluate(
        "read-only", hwm_tasks, pid_alive=lambda _pid: True, thresholds=_LIMITS, now=now, agent="agy",
    )
    assert recovered_dec.pool_decayed_workers == 1

    target_file = tmp_path / "elsewhere.state"
    target_file.write_text("{}", encoding="utf-8")
    hwm_file.unlink()
    hwm_file.symlink_to(target_file)
    symlink_dec = adm.evaluate(
        "read-only", hwm_tasks, pid_alive=lambda _pid: True, thresholds=_LIMITS, now=now, agent="agy",
    )
    assert symlink_dec.pool_decayed_workers == 0
    assert symlink_dec.pool_pending_bytes == int(0.6 * _GIB) - int(0.25 * _GIB)
    assert hwm_file.is_symlink()


def test_write_worker_burst_still_refuses_above_memory_high(tmp_path, probe, monkeypatch):
    """Defect class: OOM guard loosened for write-worker bursts and idle dips above memory.high (#2121)."""
    now = datetime(2026, 12, 4, 23, 0, tzinfo=UTC)
    pool = _fake_pool(tmp_path / "lu.slice", current=12 * _GIB, file_cache=0, high=24 * _GIB)
    # Two warm write workers sampled while IDLE first (0.4 GiB non-cache, no prior burst observed): with no
    # test-slot burst accounting (the healthy test host skips the slot pool) write-capable classes do not decay,
    # so both keep their full 2.5 GiB class reserve (pending 2.1 GiB each).
    for idx in range(2):
        _fake_pool(
            pool / "lu-dispatch.slice" / f"burst-writer-{idx}.scope",
            current=int(0.4 * _GIB), file_cache=0, peak=int(0.45 * _GIB),
        )
    # Two young write workers (launched 10 s ago) keep full 2.5 GiB reserve (currently 0.3 GiB each).
    for idx in range(2):
        _fake_pool(
            pool / "lu-dispatch.slice" / f"young-writer-{idx}.scope",
            current=int(0.3 * _GIB), file_cache=0, peak=int(0.35 * _GIB),
        )
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    tasks = tmp_path / "tasks"
    old_ts = (now - timedelta(seconds=300)).isoformat()
    for idx in range(2):
        _record(
            tasks, f"burst-writer-{idx}", pid=20 + idx, mode="workspace-write", agent="claude",
            launch_mode="scope", launch_unit=f"burst-writer-{idx}",
            started_at=old_ts, provider_started_at=old_ts,
        )
        _record(
            tasks, f"young-writer-{idx}", pid=30 + idx, mode="workspace-write", agent="codex",
            launch_mode="scope", launch_unit=f"young-writer-{idx}",
            started_at=old_ts, provider_started_at=(now - timedelta(seconds=10)).isoformat(),
        )
    # One spawning write admission hold (claude:workspace-write = 2.5 GiB pending).
    _record(
        tasks, "spawning-writer", pid=None, status="spawning", mode="workspace-write", agent="claude",
        started_at=(now - timedelta(seconds=5)).isoformat(),
    )
    limits = replace(_LIMITS, max_live_write_workers=10)

    # Sample 1 (idle before any burst, without a readable slot pool): all 4 writers fail closed as non-warm
    # (2*2.1 + 2*2.2 = 8.6 GiB) + 2.5 GiB spawning hold = 11.1 GiB; committed = 23.1 GiB.
    # Incoming claude:workspace-write (+2.5 GiB) -> 25.6 GiB > 20.5 GiB write ceiling -> REFUSED.
    decision = adm.evaluate(
        "workspace-write", tasks, pid_alive=lambda _pid: True, thresholds=limits, now=now, agent="claude",
    )
    assert not decision.admitted
    [failure] = decision.failures
    assert "lu.slice committed memory 23.1 GiB" in failure
    assert "plus a 2.5 GiB worker reserve (claude:workspace-write) exceeds MemoryHigh 24.0 GiB" in failure
    assert decision.to_record()["pool_decayed_workers"] == 0
    assert decision.to_record()["pool_committed_gib"] == pytest.approx(23.1, abs=0.05)

    # Sample 2 (during active 2.0 GiB burst, pool rises by 3.2 GiB to 15.2 GiB): committed stays 23.1 GiB -> REFUSED.
    _fake_pool(pool, current=int(15.2 * _GIB), file_cache=0, high=24 * _GIB)
    for idx in range(2):
        _fake_pool(
            pool / "lu-dispatch.slice" / f"burst-writer-{idx}.scope",
            current=int(2.0 * _GIB), file_cache=0, peak=int(3.0 * _GIB),
        )
    burst_decision = adm.evaluate(
        "workspace-write", tasks, pid_alive=lambda _pid: True, thresholds=limits,
        now=now + timedelta(seconds=30), agent="claude",
    )
    assert not burst_decision.admitted
    [failure] = burst_decision.failures
    assert "lu.slice committed memory 23.1 GiB" in failure
    assert "plus a 2.5 GiB worker reserve (claude:workspace-write) exceeds MemoryHigh 24.0 GiB" in failure
    assert burst_decision.to_record()["pool_decayed_workers"] == 0
    assert burst_decision.to_record()["pool_committed_gib"] == pytest.approx(23.1, abs=0.05)


def _burst_slots(*holders: str) -> adm.SlotQueueProbe:
    """A readable eight-slot test pool whose holders are ``holders``."""
    return adm.SlotQueueProbe(depth=0, pool_size=8, holder_task_ids=frozenset(holders))


# A modelled 21-worker mix shaped like the 2026-12-06 load: per-scope non-cache GiB of 16 writers and 5 readers.
_LIVE_2026_12_06 = [
    *[("workspace-write", agent, gib) for agent, gib in (
        ("claude", 0.25), ("claude", 0.60), ("codex", 0.32), ("claude", 0.24), ("agy", 0.27), ("agy", 0.24),
        ("codex", 0.27), ("claude", 0.31), ("claude", 0.53), ("codex", 0.23), ("claude", 0.39), ("claude", 1.74),
        ("codex", 0.27), ("claude", 0.20), ("agy", 0.32), ("codex", 0.17),
    )],
    *[("read-only", agent, gib) for agent, gib in (
        ("agy", 0.43), ("codex", 0.18), ("claude", 0.14), ("agy", 0.32), ("codex", 0.32),
    )],
]


def test_replay_2026_12_06_warm_writers_leave_room_for_canaries_and_reviews(tmp_path, probe, monkeypatch):
    """Defect class: every idle write worker booking its peak test burst (AC-1, admission-reserve-fix).

    On 2026-12-06 committed memory read about four times real use because each write worker kept its full burst
    reserve for life; reviews and the release canary were refused. Warm writers must book near their high-water mark
    plus ONE shared burst pool, leaving room under MemoryHigh for the canary's three routes and two reviews.
    """
    now = datetime(2026, 12, 6, 11, 23, tzinfo=UTC)
    settled = (now - timedelta(seconds=600)).isoformat()
    pool = _fake_pool(tmp_path / "lu.slice", current=int(17 * _GIB), file_cache=int(6 * _GIB), high=24 * _GIB)
    tasks = tmp_path / "tasks"
    for idx, (wmode, wagent, gib) in enumerate(_LIVE_2026_12_06):
        unit = f"live-{idx:02d}"
        _fake_pool(pool / "lu-dispatch.slice" / f"{unit}.scope", current=int(gib * _GIB), file_cache=0)
        _record(tasks, unit, pid=100 + idx, mode=wmode, agent=wagent, launch_mode="scope", launch_unit=unit,
                started_at=settled, provider_started_at=settled)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    limits = replace(adm.config_defaults(), max_live_write_workers=24, min_mem_available_gib=3.5)
    alive = lambda _pid: True  # noqa: E731

    # With the test-slot pool disabled, write workers fail closed and keep their full cold reserves.
    monkeypatch.setattr(adm, "probe_test_slots", lambda: adm.SlotQueueProbe(skipped="pool disabled"))
    no_slots = adm.evaluate("read-only", tasks, pid_alive=alive, thresholds=limits, now=now, agent="claude",
                            record_shadow=False)
    assert not no_slots.admitted

    monkeypatch.setattr(adm, "probe_test_slots", lambda: _burst_slots())
    summary = adm.summarize_pool_pending(
        adm.scan_task_records(tasks, pid_alive=alive, now=now).live_workers, limits, pool, now=now,
        slots=_burst_slots(),
    )
    assert summary.decayed_workers == 21
    assert summary.decayed_write_workers == 16
    # At default pool_burst_margin_gib=0.0, all 21 warm workers and the idle shared test-burst pool are charged
    # at measured non-cache use (0.0 GiB advance pending), so committed is 11.0 GiB.
    assert summary.pending_bytes == 0
    assert summary.burst_pool_bytes == 0
    committed = 11 * _GIB + summary.pending_bytes
    assert committed / _GIB == pytest.approx(11.0, abs=0.01)

    # With an explicit 2.5 GiB burst-margin override, warm unused reserves (2.07 GiB) + idle burst pool cap at 2.5 GiB.
    worker_pending = sum(
        max(max(math.ceil(int(gib * _GIB) * 1.25), int(0.25 * _GIB)) - int(gib * _GIB), 0)
        for _mode, _agent, gib in _LIVE_2026_12_06
    )
    buffered_summary = adm.summarize_pool_pending(
        adm.scan_task_records(tasks, pid_alive=alive, now=now).live_workers,
        replace(limits, pool_burst_margin_gib=2.5), pool, now=now, slots=_burst_slots(),
    )
    assert buffered_summary.pending_bytes == int(2.5 * _GIB)
    assert buffered_summary.burst_pool_bytes == int(2.5 * _GIB) - worker_pending

    # The canary's three routes and two Claude reviews are admitted one after another through the code path.
    for idx, agent in enumerate(("agy", "codex", "claude", "claude", "claude")):
        decision = adm.evaluate("read-only", tasks, pid_alive=alive, thresholds=limits, now=now, agent=agent)
        assert decision.admitted, (agent, decision.failures)
        _record(tasks, f"canary-or-review-{idx}", pid=None, status="spawning", mode="read-only", agent=agent,
                started_at=now.isoformat())
    # 11.0 + 0.6 + 0.6 + 1.5 + 1.5 + 1.5 = 16.7 GiB <= 24 GiB MemoryHigh.
    assert decision.pool_committed_bytes is not None
    assert (decision.pool_committed_bytes + int(1.5 * _GIB)) / _GIB == pytest.approx(16.7, abs=0.01)

    # With a wider burst margin (exercising per-slot calibration directly), 20 low test-slot samples drop
    # test_slot_mem_gib from 0.5 GiB (4 GiB raw pool) to 0.25 GiB (2 GiB raw pool) and admit the writer.
    wide_limits = replace(limits, pool_burst_margin_gib=16.0)

    def write():
        return adm.evaluate("workspace-write", tasks, pid_alive=alive, thresholds=wide_limits, now=now,
                            agent="codex", record_shadow=False)

    _fake_pool(pool, current=8 * _GIB, file_cache=0, high=24 * _GIB)
    samples = {f"run-{i}": ("test-slot", _GIB // 8) for i in range(19)}
    adm._record_class_peaks(tasks, samples, now=now, window_days=7)
    before = write()
    assert before.pool_burst_bytes == 4 * _GIB and not before.admitted
    adm._record_class_peaks(tasks, {"outlier": ("test-slot", _GIB)}, now=now, window_days=7)
    after = write()
    assert after.pool_burst_bytes == 2 * _GIB and after.admitted  # p95 times margin hits the 0.25 GiB floor


def test_write_worker_test_burst_stays_out_of_its_high_water_mark(tmp_path, probe, monkeypatch):
    """Defect class: a sampled test burst becoming a warm write worker's standing reserve (admission-reserve-fix).

    A write worker sampled while it holds test slots must keep its recent steady peak, or every writer that ran
    tests books its burst again and the over-commit returns. The shared burst pool never books more than the class
    reserves the decayed writers gave up, and a writer never sampled outside a test burst keeps its class reserve.
    """
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    settled = (now - timedelta(seconds=600)).isoformat()
    pool = _fake_pool(tmp_path / "lu.slice", current=6 * _GIB, file_cache=0, high=24 * _GIB)
    scope = pool / "lu-dispatch.slice" / "writer.scope"
    _fake_pool(scope, current=int(0.4 * _GIB), file_cache=0)
    tasks = tmp_path / "tasks"
    _record(tasks, "writer", pid=11, mode="workspace-write", agent="claude", launch_mode="scope",
            launch_unit="writer", started_at=settled, provider_started_at=settled)
    default_limits = adm.config_defaults()
    # At the real-use default (pool_burst_margin_gib=0.0), a warm writer and the idle burst pool add 0 pending.
    real_use_steady = adm.summarize_pool_pending(
        adm.scan_task_records(tasks, pid_alive=lambda _pid: True, now=now).live_workers,
        default_limits, pool, now=now, tasks_dir=tasks, record_hwm=True, slots=_burst_slots(),
    )
    assert real_use_steady.pending_bytes == 0 and real_use_steady.burst_pool_bytes == 0
    # Exercise the underlying HWM and burst-released budget math with an explicit wide burst margin.
    limits = replace(default_limits, pool_burst_margin_gib=16.0)

    def account(slots: adm.SlotQueueProbe, *, record: bool = True, clock=now) -> adm.PoolPendingSummary:
        workers = adm.scan_task_records(tasks, pid_alive=lambda _pid: True, now=clock).live_workers
        return adm.summarize_pool_pending(workers, limits, pool, now=clock, tasks_dir=tasks, record_hwm=record,
                                          slots=slots)

    steady = account(_burst_slots())
    [entry] = steady.workers
    assert entry.decayed and entry.effective_reserve_bytes == math.ceil(int(0.4 * _GIB) * 1.25)
    # One decayed writer gave up (2.5 - 0.4) - (0.5 - 0.4) = 2.0 GiB of pending reserve: the burst pool books that,
    # not 8 slots * 0.5 GiB.
    assert steady.burst_pool_bytes == entry.burst_released_bytes == int(2.5 * _GIB) - entry.effective_reserve_bytes

    # Slots taken before the test's memory grows change nothing: the burst pool is not sized from free slots.
    taken = account(_burst_slots("writer"))
    assert taken.burst_pool_bytes == steady.burst_pool_bytes
    assert taken.pending_bytes == steady.pending_bytes

    _fake_pool(scope, current=int(2.2 * _GIB), file_cache=0)
    burst = account(_burst_slots("writer"))
    [entry] = burst.workers
    assert entry.decayed and entry.measured_hwm_bytes == int(0.4 * _GIB)
    assert entry.pending_bytes == 0
    # Un-decayed it would owe 2.5 - 2.2 = 0.3 GiB; decayed it owes 0, so it gave up 0.3 GiB. Its 1.7 GiB above the
    # decayed reserve is measured use, so the budget is 4.0 - 1.7 = 2.3 GiB, and the pool books min(2.3, 0.3).
    assert entry.burst_released_bytes == int(2.5 * _GIB) - int(2.2 * _GIB)
    assert burst.burst_pool_bytes == entry.burst_released_bytes
    assert burst.pending_bytes == int(2.5 * _GIB) - int(2.2 * _GIB)  # never above the un-decayed booking
    # No admission sampled the scope in the intervening windows. The test
    # still uses its slots, so both preflight and admission use its steady estimate.
    late = now + timedelta(seconds=3 * adm.config.DISPATCH_WORKER_MEM_PEAK_WINDOW_S)
    assert account(_burst_slots("writer"), record=False, clock=late) == burst
    assert account(_burst_slots("writer"), clock=late) == burst

    _fake_pool(scope, current=int(0.2 * _GIB), file_cache=0)
    after = account(_burst_slots(), clock=late)
    assert after.workers[0].effective_reserve_bytes == int(0.25 * _GIB)

    # A writer first seen inside a test burst has no steady sample yet: it keeps its full class reserve.
    _fake_pool(pool / "lu-dispatch.slice" / "new-writer.scope", current=int(2.0 * _GIB), file_cache=0)
    _record(tasks, "new-writer", pid=12, mode="workspace-write", agent="codex", launch_mode="scope",
            launch_unit="new-writer", started_at=settled, provider_started_at=settled)
    mixed = account(_burst_slots("new-writer"), clock=late)
    by_unit = {entry.measured_nonreclaimable_bytes: entry for entry in mixed.workers}
    newcomer = by_unit[int(2.0 * _GIB)]
    assert not newcomer.decayed and newcomer.effective_reserve_bytes == int(2.5 * _GIB)
    assert newcomer.burst_released_bytes == 0


def test_concurrent_test_bursts_refuse_new_writers_before_memavailable_floor(tmp_path, probe, monkeypatch):
    """Defect class: write decay loosening the OOM guard during a multi-worker test burst (AC-2).

    Every test slot is in use by four writers bursting 2 GiB above their steady use (far above the measured
    0.12-0.14 GiB per slot). New writers must be refused by the pool while the host's MemAvailable is still above
    its floor; a read-only review still fits in the read-only headroom.
    """
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    settled = (now - timedelta(seconds=600)).isoformat()
    model_ram_gib, outside_lu_gib, drivers_gib = 32.0, 2.0, 3.0
    limits = replace(adm.config_defaults(), max_live_write_workers=32)
    assert limits.min_mem_available_gib == 4.0
    tasks = tmp_path / "tasks"
    bursting = {f"w{idx:02d}" for idx in range(4)}
    monkeypatch.setattr(adm, "probe_test_slots", lambda: _burst_slots(*bursting))
    pool = tmp_path / "lu.slice"
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    for idx in range(3):
        _record(tasks, f"w{idx:02d}", pid=100 + idx, mode="workspace-write", agent="claude", launch_mode="scope",
                launch_unit=f"w{idx:02d}", started_at=settled, provider_started_at=settled)
    refused_at = None
    for count in range(4, 30):
        unit = f"w{count - 1:02d}"
        _record(tasks, unit, pid=100 + count, mode="workspace-write", agent="claude", launch_mode="scope",
                launch_unit=unit, started_at=settled, provider_started_at=settled)
        workers_gib = 0.0
        for idx in range(count):
            gib = 2.4 if f"w{idx:02d}" in bursting else 0.4
            _fake_pool(pool / "lu-dispatch.slice" / f"w{idx:02d}.scope", current=int(gib * _GIB), file_cache=0)
            workers_gib += gib
        nonrec_gib = drivers_gib + workers_gib
        _fake_pool(pool, current=int(nonrec_gib * _GIB), file_cache=0, high=24 * _GIB)
        mem_available_gib = model_ram_gib - outside_lu_gib - nonrec_gib
        probe["probe"] = adm.HostProbe(int(mem_available_gib * _GIB), 1.0, 16, True)
        if count == 4:  # seed every writer's steady high-water mark before its burst
            for idx in range(4):
                _fake_pool(pool / "lu-dispatch.slice" / f"w{idx:02d}.scope", current=int(0.4 * _GIB), file_cache=0)
            adm.summarize_pool_pending(adm.scan_task_records(tasks, pid_alive=lambda _p: True, now=now).live_workers,
                                       limits, pool, now=now, tasks_dir=tasks, record_hwm=True, slots=_burst_slots())
            for idx in range(4):
                _fake_pool(pool / "lu-dispatch.slice" / f"w{idx:02d}.scope", current=int(2.4 * _GIB), file_cache=0)
        decision = adm.evaluate("workspace-write", tasks, pid_alive=lambda _p: True, thresholds=limits, now=now,
                                agent="claude")
        if not decision.admitted:
            refused_at = (count, mem_available_gib, decision)
            break
    assert refused_at is not None
    count, mem_available_gib, decision = refused_at
    # At 18 warm writers (real-use default pool_burst_margin_gib=0.0): used 3 + 4 * 2.4 + 14 * 0.4 = 18.2 GiB;
    # committed = 18.2 GiB (0 warm/idle-burst pending); + 2.5 GiB = 20.7 GiB > 24 - 3.5 GiB. 17 writers fit at 20.3 GiB.
    assert count == 18
    [failure] = decision.failures
    assert failure.startswith("lu.slice committed memory 18.2 GiB")
    assert "less 3.5 GiB read-only headroom" in failure
    assert mem_available_gib == pytest.approx(11.8) and mem_available_gib > limits.min_mem_available_gib
    review = adm.evaluate("read-only", tasks, pid_alive=lambda _p: True, thresholds=limits, now=now, agent="claude")
    assert review.admitted, review.failures


def test_write_admission_keeps_read_only_headroom_and_fails_closed_without_slot_pool(tmp_path, probe, monkeypatch, caplog):
    """Defect classes: writers taking the last headroom reviews and the canary need; write decay failing open
    when the test-slot pool is unreadable; an infeasible write cap passing silently (admission-reserve-fix).
    """
    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    settled = (now - timedelta(seconds=600)).isoformat()
    pool = _fake_pool(tmp_path / "lu.slice", current=int(19.8 * _GIB), file_cache=0, high=24 * _GIB)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    tasks = tmp_path / "tasks"
    limits = replace(adm.config_defaults(), max_live_write_workers=16)

    # 19.8 + 0.6 fits under 24 for a reader, but 19.8 + 0.85 (an orchestrator turn) or + 2.5 (a writer) does not
    # fit under 24 - 3.5 = 20.5.
    reader = adm.evaluate("read-only", tasks, thresholds=limits, now=now, agent="agy")
    assert reader.admitted
    assert reader.to_record()["pool_admission_limit_gib"] == 24.0
    with caplog.at_level("WARNING", logger=adm.__name__):
        writer = adm.evaluate("workspace-write", tasks, thresholds=limits, now=now, agent="claude")
    assert not writer.admitted
    record = writer.to_record()
    assert record["pool_admission_limit_gib"] == 20.5
    assert record["write_admission_headroom_gib"] == 3.5
    warning = ("config warning: DISPATCH_MAX_LIVE_WRITE_WORKERS=16 write workers x 2.5 GiB cold write reserve = "
               "40 GiB exceeds the 20.5 GiB write ceiling (lu.slice memory.high 24.0 GiB less "
               "DISPATCH_WRITE_ADMISSION_HEADROOM_GIB=3.5); pool memory, not the cap, bounds cold write workers")
    assert record["pool_feasibility_warning"] == warning
    assert warning in writer.summary()
    assert warning in caplog.text
    feasible = adm.evaluate("workspace-write", tasks, thresholds=replace(limits, max_live_write_workers=8), now=now,
                            agent="claude")
    assert feasible.pool_feasibility_warning is None
    turn = adm.evaluate("workspace-write", tasks, thresholds=limits, now=now, agent="claude", orchestrator=True)
    assert not turn.admitted
    assert any("plus a 0.85 GiB worker reserve" in f and "less 3.5 GiB read-only headroom" in f for f in turn.failures)
    assert turn.pool_feasibility_warning is None

    # Unreadable or unattributed test-slot pool: warm writers keep their full class reserve and no burst pool is
    # booked; a recent peak survives the unreadable cycle.
    _fake_pool(pool, current=6 * _GIB, file_cache=0, high=24 * _GIB)
    _fake_pool(pool / "lu-dispatch.slice" / "writer.scope", current=int(0.4 * _GIB), file_cache=0)
    _record(tasks, "writer", pid=11, mode="workspace-write", agent="claude", launch_mode="scope",
            launch_unit="writer", started_at=settled, provider_started_at=settled)
    workers = adm.scan_task_records(tasks, pid_alive=lambda _pid: True, now=now).live_workers
    warm = adm.summarize_pool_pending(workers, limits, pool, now=now, tasks_dir=tasks, record_hwm=True,
                                      slots=_burst_slots())
    assert warm.decayed_write_workers == 1
    for unknown in (
        None,
        adm.SlotQueueProbe(skipped="pool_unavailable: the pool could not be read (OSError)"),
        adm.SlotQueueProbe(depth=0, pool_size=8),  # holders not reported
    ):
        closed = adm.summarize_pool_pending(workers, limits, pool, now=now, tasks_dir=tasks, record_hwm=True,
                                            slots=unknown)
        assert closed.decayed_write_workers == 0 and closed.burst_pool_bytes == 0
        assert closed.pending_bytes == int(2.5 * _GIB) - int(0.4 * _GIB)
    restored = adm.summarize_pool_pending(
        workers, limits, pool, now=now, tasks_dir=tasks, slots=_burst_slots("writer"),
    )
    assert restored.decayed_write_workers == 1
    assert restored.workers[0].measured_hwm_bytes == int(0.4 * _GIB)


def test_replay_2026_12_04_admits_review_and_refuses_56_batch_fanout(tmp_path, probe, monkeypatch):
    """Defect class: incident regression — 22:38-23:21Z review starvation, 0.1.97 canary, and 56-batch fan-out (#2121)."""
    now = datetime(2026, 12, 4, 23, 5, tzinfo=UTC)
    settled_ts = (now - timedelta(seconds=600)).isoformat()
    young_ts = (now - timedelta(seconds=15)).isoformat()

    # --- Part A: 2026-12-04 22:38-23:21Z shape (18 live workers, real non-cache 8.5 GiB vs 24 GiB MemoryHigh) ---
    pool_a = _fake_pool(
        tmp_path / "replay-a" / "lu.slice",
        current=int(14.5 * _GIB), file_cache=int(6.0 * _GIB), high=24 * _GIB,
    )
    tasks_a = tmp_path / "replay-a" / "tasks"
    mix = [
        *[("read-only", "agy", 0.28, 1.50, settled_ts, False) for _ in range(6)],
        *[("read-only", "codex", 0.30, 1.80, settled_ts, False) for _ in range(4)],
        *[("read-only", "claude", 0.38, 2.60, settled_ts, False) for _ in range(2)],
        ("workspace-write", "claude", 0.35, 1.65, settled_ts, True),
        ("workspace-write", "codex", 0.32, 1.40, settled_ts, True),
        *[("workspace-write", "claude", 0.42, 4.00, settled_ts, False) for _ in range(2)],
        ("workspace-write", "agy", 0.35, 3.00, settled_ts, False),
        ("workspace-write", "codex", 0.30, 0.35, young_ts, False),
    ]
    for idx, (wmode, wagent, nonrec_gib, peak_gib, started_at, is_orch) in enumerate(mix):
        unit = f"worker-{idx:02d}"
        _fake_pool(
            pool_a / "lu-dispatch.slice" / f"{unit}.scope",
            current=int((nonrec_gib + 0.15) * _GIB), file_cache=int(0.15 * _GIB), peak=int(peak_gib * _GIB),
        )
        extra = {"orchestrator": {"stream": f"epic:{idx + 1}"}} if is_orch else {}
        _record(
            tasks_a, unit, pid=100 + idx, mode=wmode, agent=wagent,
            launch_mode="scope", launch_unit=unit, started_at=started_at,
            provider_started_at=started_at, **extra,
        )

    # Confirm the legacy flat 2.0 GiB reserve model starved the review (committed > 35 GiB >> 24 GiB).
    live_workers_a = adm.scan_task_records(tasks_a, pid_alive=lambda _pid: True, now=now).live_workers
    legacy_pending_gib = adm.pool_pending_bytes(live_workers_a, int(2.0 * _GIB), pool_a) / _GIB
    assert 8.5 + legacy_pending_gib > 35.0

    # Under the calibrated model, even with page-cache-inflated memory.peak values, the critical review is admitted.
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool_a))
    review_decision = adm.evaluate(
        "read-only", tasks_a, pid_alive=lambda _pid: True, thresholds=_LIMITS, now=now, agent="claude",
    )
    assert review_decision.admitted
    review_rec = review_decision.to_record()
    assert review_rec["live_workers"] == 18
    assert review_rec["worker_mem_reserve_class"] == "claude:read-only"
    assert review_rec["worker_mem_reserve_gib"] == 1.5
    assert review_rec["pool_committed_gib"] + review_rec["worker_mem_reserve_gib"] <= 24.0
    assert review_rec["pool_committed_gib"] < 19.0

    # --- Part B: 2026-12-04 56-batch fan-out shape (56 concurrent AGY read-only verifier batches) ---
    memory_high_gib = 24.0
    base_nonrec_gib = 7.5
    pool_b = _fake_pool(
        tmp_path / "replay-b" / "lu.slice",
        current=int(base_nonrec_gib * _GIB), file_cache=0, high=int(memory_high_gib * _GIB),
    )
    tasks_b = tmp_path / "replay-b" / "tasks"
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool_b))

    admitted_count = 0
    refused_count = 0
    for batch_idx in range(56):
        decision = adm.evaluate(
            "read-only", tasks_b, pid_alive=lambda _pid: True, thresholds=_LIMITS, now=now, agent="agy",
        )
        if decision.admitted:
            admitted_count += 1
            assert decision.pool_committed_bytes is not None
            assert decision.pool is not None
            # Projected committed memory after admitting this batch never exceeds MemoryHigh.
            assert decision.pool_committed_bytes + decision.pool.reserve_bytes <= int(memory_high_gib * _GIB)
            _record(
                tasks_b, f"verifier-b{batch_idx:02d}", pid=None, status="spawning",
                mode="read-only", agent="agy", started_at=now.isoformat(),
            )
        else:
            refused_count += 1
            assert any("exceeds MemoryHigh 24.0 GiB" in f for f in decision.failures)

    # With 7.5 GiB base and 0.6 GiB per agy:read-only batch (1.43x observed 0.42 GiB max), at most 27 fit.
    assert admitted_count == 27
    assert refused_count == 29
    assert base_nonrec_gib + admitted_count * 0.6 <= memory_high_gib
    # Even if every admitted batch simultaneously hits the observed 0.42 GiB agy:read-only peak, memory.high holds.
    assert base_nonrec_gib + admitted_count * 0.42 <= memory_high_gib

    # --- Part C: 0.1.97 contract-canary shape (22 live workers, 9.4 GiB non-cache, realistic high page-cache peaks) ---
    pool_c = _fake_pool(
        tmp_path / "replay-c" / "lu.slice",
        current=int(15.4 * _GIB), file_cache=int(6.0 * _GIB), high=24 * _GIB,
    )
    tasks_c = tmp_path / "replay-c" / "tasks"
    mix_c = [
        *[("read-only", "agy", 0.28, 1.45, settled_ts, False) for _ in range(8)],
        *[("read-only", "codex", 0.30, 1.75, settled_ts, False) for _ in range(5)],
        *[("read-only", "claude", 0.38, 2.60, settled_ts, False) for _ in range(2)],
        ("workspace-write", "claude", 0.35, 1.63, settled_ts, True),
        ("workspace-write", "codex", 0.32, 1.50, settled_ts, True),
        *[("workspace-write", "claude", 0.40, 9.68, settled_ts, False) for _ in range(2)],
        *[("workspace-write", "agy", 0.35, 3.40, settled_ts, False) for _ in range(2)],
        ("workspace-write", "codex", 0.30, 0.35, young_ts, False),
    ]
    assert len(mix_c) == 22
    for idx, (wmode, wagent, nonrec_gib, peak_gib, started_at, is_orch) in enumerate(mix_c):
        unit = f"canary-live-{idx:02d}"
        _fake_pool(
            pool_c / "lu-dispatch.slice" / f"{unit}.scope",
            current=int((nonrec_gib + 0.15) * _GIB), file_cache=int(0.15 * _GIB), peak=int(peak_gib * _GIB),
        )
        extra = {"orchestrator": {"stream": f"epic:{idx + 1}"}} if is_orch else {}
        _record(
            tasks_c, unit, pid=200 + idx, mode=wmode, agent=wagent,
            launch_mode="scope", launch_unit=unit, started_at=started_at,
            provider_started_at=started_at, **extra,
        )

    live_workers_c = adm.scan_task_records(tasks_c, pid_alive=lambda _pid: True, now=now).live_workers
    legacy_pending_c_gib = adm.pool_pending_bytes(live_workers_c, int(2.0 * _GIB), pool_c) / _GIB
    assert 9.4 + legacy_pending_c_gib > 45.0

    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool_c))
    for canary_agent in ("agy", "codex", "claude"):
        canary_decision = adm.evaluate(
            "read-only", tasks_c, pid_alive=lambda _pid: True, thresholds=_LIMITS, now=now, agent=canary_agent,
        )
        assert canary_decision.admitted, canary_agent
        canary_rec = canary_decision.to_record()
        assert canary_rec["live_workers"] == 22
        assert canary_rec["pool_committed_gib"] < 22.0
        assert canary_rec["pool_committed_gib"] + canary_rec["worker_mem_reserve_gib"] <= 24.0


def test_deployment_env_file_fills_thresholds_the_environment_does_not_set(tmp_path):
    env_file = tmp_path / "admission.env"
    env_file.write_text(
        "# deployment overrides\n"
        f"export {adm.ENV_MAX_LIVE_WRITE_WORKERS}=7\n"
        f"{adm.ENV_MIN_MEM_AVAILABLE_GIB}='5.5'\n"
        "UNRELATED=1\n"
        "not a line\n",
        encoding="utf-8",
    )
    limits = adm.load_thresholds(
        {adm.ENV_ADMISSION_FILE: str(env_file), adm.ENV_MIN_MEM_AVAILABLE_GIB: "9.5"}
    )
    assert limits.max_live_write_workers == 7  # from the file
    assert limits.min_mem_available_gib == 9.5  # the environment wins over the file
    assert limits.max_load_per_cpu == adm.config_defaults().max_load_per_cpu


def test_env_file_is_optional_and_can_be_disabled(tmp_path, monkeypatch):
    assert adm.load_thresholds({adm.ENV_ADMISSION_FILE: str(tmp_path / "missing.env")}) == adm.config_defaults()
    assert adm.admission_env_file({adm.ENV_ADMISSION_FILE: ""}, live=True) is None
    # An explicit mapping without the variable reads no file; the live default is XDG-based.
    assert adm.admission_env_file({}, live=False) is None
    assert adm.admission_env_file({"XDG_CONFIG_HOME": str(tmp_path)}, live=True) == (
        tmp_path / "machinery" / adm.ADMISSION_ENV_FILE_NAME
    )


def test_live_thresholds_read_the_default_env_file(tmp_path, monkeypatch):
    target = tmp_path / "machinery" / adm.ADMISSION_ENV_FILE_NAME
    target.parent.mkdir()
    target.write_text(f"{adm.ENV_MAX_LOAD_PER_CPU}=0.5\n", encoding="utf-8")
    monkeypatch.delenv(adm.ENV_ADMISSION_FILE, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert adm.load_thresholds().max_load_per_cpu == 0.5


def test_invalid_env_file_value_is_refused(tmp_path):
    env_file = tmp_path / "admission.env"
    env_file.write_text(f"{adm.ENV_MAX_LIVE_WRITE_WORKERS}=many\n", encoding="utf-8")
    with pytest.raises(ValueError, match="is not a whole number"):
        adm.load_thresholds({adm.ENV_ADMISSION_FILE: str(env_file)})


# --- Host test-slot queue (#10662) -----------------------------------------------------------


@pytest.fixture
def slot_pool(tmp_path, monkeypatch):
    """A private one-slot pool; an outer governed run's holder marker must not leak in."""
    from lu_machinery.common import test_slots

    monkeypatch.setenv(test_slots.ENABLE_ENV, "on")
    monkeypatch.setenv(test_slots.DIR_ENV, str(tmp_path / "test-slots"))
    monkeypatch.setenv(test_slots.COUNT_ENV, "1")
    monkeypatch.delenv(test_slots.HOLDER_ENV, raising=False)
    return test_slots


def test_a_long_test_slot_queue_refuses_a_write_worker(tmp_path, probe, monkeypatch):
    monkeypatch.setattr(adm, "probe_test_slots", lambda: adm.SlotQueueProbe(depth=5, pool_size=14))
    limits = adm.load_thresholds({adm.ENV_MAX_TEST_SLOT_QUEUE: "4"})

    decision = adm.evaluate("workspace-write", tmp_path / "tasks", thresholds=limits)

    assert not decision.admitted
    [failure] = decision.failures
    assert failure == "test-slot queue 5 is longer than 4 waiting runs (DISPATCH_MAX_TEST_SLOT_QUEUE=4)"
    record = decision.to_record()
    assert (record["test_slot_queue_depth"], record["max_test_slot_queue"]) == (5, 4)
    assert record["test_slot_queue_skipped"] is None


def test_a_queue_at_the_limit_is_admitted_and_reported(tmp_path, probe, monkeypatch):
    monkeypatch.setattr(adm, "probe_test_slots", lambda: adm.SlotQueueProbe(depth=4, pool_size=14))

    decision = adm.evaluate(
        "workspace-write", tmp_path / "tasks", thresholds=adm.load_thresholds({adm.ENV_MAX_TEST_SLOT_QUEUE: "4"})
    )

    assert decision.admitted
    assert "test-slot queue 4 (limit 4, pool 14)" in decision.summary()


def test_the_real_test_slot_queue_is_counted(tmp_path, probe, slot_pool):
    import subprocess
    import sys

    from tests.wait_helpers import wait_for_line

    repo = Path(__file__).resolve().parents[2]
    log = tmp_path / "waiter.log"
    with slot_pool.acquire(1, kind="pytest"):
        env = {k: v for k, v in os.environ.items() if k != slot_pool.HOLDER_ENV}
        env["PYTHONPATH"] = str(repo)
        with log.open("w", encoding="utf-8") as stderr:
            waiter = subprocess.Popen(
                [sys.executable, "-m", "lu_machinery.common.test_slots", "run", "--", sys.executable, "-c", "pass"],
                cwd=repo,
                env=env,
                stderr=stderr,
            )
        try:
            wait_for_line(log, stop_if=lambda: waiter.poll() is not None)
            strict = adm.load_thresholds({adm.ENV_MAX_TEST_SLOT_QUEUE: "0"})
            decision = adm.evaluate("workspace-write", tmp_path / "tasks", thresholds=strict)
        finally:
            waiter.terminate()
            waiter.wait(timeout=30)

    assert not decision.admitted
    assert decision.failures == (
        "test-slot queue 1 is longer than 0 waiting runs (DISPATCH_MAX_TEST_SLOT_QUEUE=0)",
    )


@pytest.mark.parametrize(("setting", "clause"), [("off", "pool disabled"), ("maybe", "invalid_configuration")])
def test_a_disabled_or_unreadable_pool_skips_the_queue_check_and_says_why(tmp_path, probe, slot_pool, monkeypatch, setting, clause):
    monkeypatch.setenv(slot_pool.ENABLE_ENV, setting)

    decision = adm.evaluate(
        "workspace-write", tmp_path / "tasks", thresholds=adm.load_thresholds({adm.ENV_MAX_TEST_SLOT_QUEUE: "0"})
    )

    assert decision.admitted
    assert f"test-slot queue check skipped ({clause}" in decision.summary()
    assert clause in decision.to_record()["test_slot_queue_skipped"]


def test_test_slot_queue_threshold_defaults_to_config_and_rejects_invalid_values():
    from lu_machinery import config

    assert adm.load_thresholds({}).max_test_slot_queue == config.DISPATCH_MAX_TEST_SLOT_QUEUE == 4
    assert adm.load_thresholds({adm.ENV_MAX_TEST_SLOT_QUEUE: "2"}).max_test_slot_queue == 2
    with pytest.raises(ValueError, match=adm.ENV_MAX_TEST_SLOT_QUEUE):
        adm.load_thresholds({adm.ENV_MAX_TEST_SLOT_QUEUE: "many"})


def test_read_only_dispatch_does_not_read_the_test_slot_pool(tmp_path, monkeypatch):
    monkeypatch.setattr(adm, "probe_test_slots", lambda: pytest.fail("read-only must not read the slot pool"))

    assert adm.evaluate("read-only", tmp_path / "tasks").admitted


def test_healthy_test_host_never_reads_the_real_test_slot_pool(tmp_path, probe, monkeypatch):
    monkeypatch.delenv(adm.test_slots.DIR_ENV, raising=False)
    monkeypatch.setattr(adm.test_slots, "status", lambda *_a, **_k: pytest.fail("real slot pool read"))

    decision = adm.evaluate("workspace-write", tmp_path / "tasks", thresholds=_LIMITS)

    assert decision.admitted
    assert decision.slots is not None and decision.slots.skipped == "test host"
    assert "test-slot queue check skipped (test host)" in decision.summary()


_KUBE_DOJO_URL = "https://github.com/kube-dojo/kube-dojo.github.io.git"
_LEARN_UKRAINIAN_URL = "git@github.com:learn-ukrainian/learn-ukrainian.github.io.git"


def _git(cwd: Path, *args: str) -> None:
    import subprocess

    from lu_machinery.orchestration.execution_safe_git import GIT, safe_git_env

    env = {**safe_git_env(), "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid"}
    env |= {"GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    subprocess.run([GIT, "-C", str(cwd), *args], env=env, check=True, capture_output=True, timeout=60)


def _checkout(path: Path, *origins: str) -> Path:
    """A real Git checkout at ``path`` with one commit and the given ``origin`` URLs."""
    path.mkdir(parents=True)
    _git(path, "init", "-q")
    _git(path, "commit", "-q", "--allow-empty", "-m", "init")
    for index, url in enumerate(origins):
        _git(path, "config", *(["--add"] if index else []), "remote.origin.url", url)
    return path


def _mark_curriculum(root: Path) -> None:
    marker = root / "curriculum" / "l2-uk-en" / "curriculum.yaml"
    marker.parent.mkdir(parents=True)
    marker.write_text("levels: {}\n", encoding="utf-8")


def _allow_eligible_parent_discovery(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """Normalize scratch-mount boundaries above ``root`` when pytest ``tmp_path`` sits on a separate mount."""
    import os
    import subprocess

    from lu_machinery.orchestration import execution_safe_git, fleet_repos

    real_run_git = execution_safe_git.run_git
    real_mount_table = fleet_repos._read_mount_table
    real_fd_mount_id = fleet_repos._read_fd_mount_id
    parent = root.resolve().parent
    scratch_ancestors = frozenset(str(p) for p in (parent, *parent.parents) if p.parent != p)
    flags = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    root_fd = os.open("/", flags)
    try:
        root_mount_id = real_fd_mount_id(root_fd)
    finally:
        os.close(root_fd)
    parent_fd = os.open(parent, flags)
    try:
        parent_dev = os.fstat(parent_fd).st_dev
        parent_mount_id = real_fd_mount_id(parent_fd)
    finally:
        os.close(parent_fd)

    def wrapped_mount_table() -> dict[int, str] | None:
        table = real_mount_table()
        return None if table is None else {mid: mp for mid, mp in table.items() if mp not in scratch_ancestors}

    def wrapped_fd_mount_id(fd: int) -> int | None:
        mount_id = real_fd_mount_id(fd)
        if (
            mount_id is not None
            and parent_mount_id is not None
            and root_mount_id is not None
            and mount_id == parent_mount_id
            and os.fstat(fd).st_dev == parent_dev
        ):
            return root_mount_id
        return mount_id

    def wrapped_run_git(args: list[str], *, cwd: Path, **kwargs: object):
        result = real_run_git(args, cwd=cwd, **kwargs)
        if (
            Path(cwd).resolve() == parent
            and "--show-toplevel" in args
            and result.returncode == 128
            and not result.stdout
            and result.stderr.startswith(b"fatal: not a git repository (or any parent up to mount point ")
        ):
            return subprocess.CompletedProcess(
                result.args,
                128,
                b"",
                b"fatal: not a git repository (or any of the parent directories): .git\n",
            )
        return result

    monkeypatch.setattr(fleet_repos, "_read_mount_table", wrapped_mount_table)
    monkeypatch.setattr(fleet_repos, "_read_fd_mount_id", wrapped_fd_mount_id)
    monkeypatch.setattr(execution_safe_git, "run_git", wrapped_run_git)


def test_consumer_without_admission_policy_uses_fail_closed_machinery_default(tmp_path, probe, monkeypatch):
    """Defect class (F5): a registered non-curriculum consumer without an admission policy file is refused
    (policy_missing), or its default policy admits Ukrainian content or seats."""
    from lu_machinery.orchestration import product_policy

    consumer = _checkout(tmp_path / "renamed-kd", _KUBE_DOJO_URL)
    _allow_eligible_parent_discovery(monkeypatch, consumer)
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(consumer))
    policy = adm.load_product_policy()
    assert policy.origin == product_policy.MACHINERY_DEFAULT_ORIGIN
    assert not adm.is_content_seat("curriculum-orchestrator")
    assert not any(adm.ukrainian_content_family_allowed(f) for f in ("anthropic", "google", "openai"))
    assert not adm.is_ukrainian_review_seat("agy", "google")
    assert not adm.requires_ukrainian_review(["curriculum/l2-uk-en/a1/lesson.md", "src/index.ts"])
    assert adm.required_review_receipts(["google"]) == frozenset({"google", "openai"})
    assert adm.precheck("workspace-write", thresholds=_LIMITS) is None
    assert adm.evaluate("workspace-write", tmp_path / "tasks", thresholds=_LIMITS).admitted

    # An explicit path is always read.
    with pytest.raises(product_policy.ProductPolicyError) as explicit_missing:
        adm.load_product_policy(tmp_path / "missing.json")
    assert explicit_missing.value.code == "policy_missing"


def test_precheck_refuses_overloaded_markerless_git_checkout_without_git(tmp_path, probe, monkeypatch, configured_roots):
    """Defect class (PR1305-F4): precheck spawns Git subprocesses (checkout identification for the
    policy path) before it refuses an overloaded host, so its refusal-only path is no longer cheap."""
    import subprocess

    from lu_machinery.orchestration import product_policy

    root = _checkout(tmp_path / "lu-origin", _LEARN_UKRAINIAN_URL)
    policy = root / product_policy.POLICY_REL
    policy.parent.mkdir(parents=True)
    policy.write_bytes((configured_roots.product / product_policy.POLICY_REL).read_bytes())
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(root))
    probe["probe"] = adm.HostProbe(mem_available_bytes=1 * _GIB, load1=40.0, cpu_count=8, proc_available=True)

    def forbidden(*_args, **_kwargs):
        pytest.fail("precheck spawned a subprocess before refusing an overloaded host")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    refused = adm.precheck("workspace-write", thresholds=_LIMITS)
    assert refused is not None and not refused.admitted
    assert refused.failures == tuple(adm.host_failures(probe["probe"], _LIMITS))


def _unidentifiable_roots(tmp_path: Path) -> dict[str, Path]:
    """Checkouts that must keep the Learn Ukrainian requirements: Git cannot tie each to one consumer row."""
    roots = {
        "no-git": tmp_path / "kube-dojo",
        "learn-ukrainian-origin": _checkout(tmp_path / "lu-origin", _LEARN_UKRAINIAN_URL),
        "unregistered-origin": _checkout(tmp_path / "other", "https://github.com/other/repo.git"),
        "lookalike-origin": _checkout(tmp_path / "lookalike", _KUBE_DOJO_URL.replace("k", "K", 1)),
        "two-origins": _checkout(tmp_path / "two", _KUBE_DOJO_URL, _LEARN_UKRAINIAN_URL),
        "no-origin": _checkout(tmp_path / "bare-name"),
        "include": _checkout(tmp_path / "include", _KUBE_DOJO_URL),
        "url-rewrite": _checkout(tmp_path / "rewrite", _KUBE_DOJO_URL),
        "marker": _checkout(tmp_path / "marked", _KUBE_DOJO_URL),
        "malformed-config": _checkout(tmp_path / "malformed", _KUBE_DOJO_URL),
    }
    roots["no-git"].mkdir()
    _git(roots["include"], "config", "include.path", "extra")
    _git(roots["url-rewrite"], "config", "url.https://github.com/learn-ukrainian/.insteadOf", "https://github.com/kube-dojo/")
    _mark_curriculum(roots["marker"])
    with (roots["malformed-config"] / ".git" / "config").open("a", encoding="utf-8") as config:
        config.write("[broken-header\n")
    # Per-worktree config adds a second origin URL that Git itself reports.
    worktree_config = _checkout(tmp_path / "wtconfig", _KUBE_DOJO_URL)
    _git(worktree_config, "config", "extensions.worktreeConfig", "2")
    _git(worktree_config, "config", "--worktree", "--add", "remote.origin.url", _LEARN_UKRAINIAN_URL)
    roots["worktree-config-origin"] = worktree_config
    # A linked worktree whose primary checkout carries the curriculum marker.
    marked_primary = _checkout(tmp_path / "marked-primary", _KUBE_DOJO_URL)
    _mark_curriculum(marked_primary)
    _git(marked_primary, "worktree", "add", "-q", "-b", "wt", str(tmp_path / "marked-linked"))
    roots["marked-primary"] = tmp_path / "marked-linked"
    # Only a primary checkout is identified: a linked worktree's shared Git directory is not its own
    # .git, and with Git metadata kept apart (--separate-git-dir, even in a directory named .git) Git
    # cannot name the checkout that carries the marker (#1285 R1 and R2 F6).
    consumer_linked = _checkout(tmp_path / "consumer-primary", _KUBE_DOJO_URL)
    _git(consumer_linked, "worktree", "add", "-q", "-b", "wt", str(tmp_path / "consumer-linked"))
    roots["linked-worktree"] = tmp_path / "consumer-linked"
    for name, metadata in (("separate-git-dir", "separate-meta"), ("separate-dot-git", "storage/.git")):
        original = tmp_path / f"{name}-original"
        (tmp_path / name / metadata).parent.mkdir(parents=True)
        _git(tmp_path, "init", "-q", f"--separate-git-dir={tmp_path / name / metadata}", str(original))
        _git(original, "commit", "-q", "--allow-empty", "-m", "init")
        _git(original, "config", "remote.origin.url", _KUBE_DOJO_URL)
        _mark_curriculum(original)
        _git(original, "worktree", "add", "-q", "-b", "wt", str(tmp_path / f"{name}-linked"))
        roots[name] = original
        roots[f"{name}-linked"] = tmp_path / f"{name}-linked"
    # A .git symlink to the Git directory of a checkout that carries the marker.
    (tmp_path / "symlinked-git").mkdir()
    (tmp_path / "symlinked-git" / ".git").symlink_to(roots["marker"] / ".git")
    roots["symlinked-git-dir"] = tmp_path / "symlinked-git"
    # A subdirectory of a consumer is not a checkout top; a symlink resolves to its target.
    consumer = _checkout(tmp_path / "consumer", _KUBE_DOJO_URL)
    (consumer / "sub").mkdir()
    roots["subdirectory"] = consumer / "sub"
    (tmp_path / "link-to-lu").symlink_to(roots["learn-ukrainian-origin"])
    roots["symlink-to-learn-ukrainian"] = tmp_path / "link-to-lu"
    # A gitfile Git refuses (no space after "gitdir:") naming the consumer's own Git directory.
    gitfile = tmp_path / "gitfile"
    gitfile.mkdir()
    (gitfile / ".git").write_text(f"gitdir:{consumer / '.git'}\n", encoding="utf-8")
    roots["gitfile-no-space"] = gitfile
    # An embedded-Git submodule inside an enclosing superproject (#1287 R1–R3 F2, R2 F5).
    # Configure a hostile core.fsmonitor hook on the superprojects after commit; checkout
    # identification must never execute it and must still fail closed when the parent index
    # is corrupt or missing or the parent config is corrupt.
    hook_marker = tmp_path / "fsmonitor-hook-ran"
    hook = tmp_path / "evil-fsmonitor.sh"
    hook.write_text(f"#!/bin/sh\ntouch '{hook_marker}'\necho '1'\n", encoding="utf-8")
    hook.chmod(0o755)
    for name, corrupt in (
        ("embedded-git-submodule", None),
        ("embedded-git-submodule-corrupt-index", "index"),
        ("embedded-git-submodule-missing-index", "missing-index"),
        ("embedded-git-submodule-corrupt-config", "config"),
    ):
        superproject = _checkout(tmp_path / f"super-{name}", _LEARN_UKRAINIAN_URL)
        embedded_sub = _checkout(superproject / "sub-consumer", _KUBE_DOJO_URL)
        _git(superproject, "add", "sub-consumer")
        _git(superproject, "commit", "-q", "-m", "track embedded submodule")
        _git(superproject, "config", "core.fsmonitor", str(hook))
        if corrupt == "index":
            (superproject / ".git" / "index").write_bytes(b"corrupt")
        elif corrupt == "missing-index":
            (superproject / ".git" / "index").unlink()
        elif corrupt == "config":
            with (superproject / ".git" / "config").open("a", encoding="utf-8") as cfg:
                cfg.write("[broken-header\n")
        roots[name] = embedded_sub
    # A non-directory or symlink ancestor along PRODUCT_MARKER fails closed (#1287 R1 F3).
    non_dir_ancestor = _checkout(tmp_path / "non-dir-ancestor", _KUBE_DOJO_URL)
    (non_dir_ancestor / "curriculum").write_text("not-a-dir\n", encoding="utf-8")
    roots["non-directory-marker-ancestor"] = non_dir_ancestor
    symlink_ancestor = _checkout(tmp_path / "symlink-ancestor", _KUBE_DOJO_URL)
    (symlink_ancestor / "curriculum").symlink_to(tmp_path / "missing-target")
    roots["symlink-marker-ancestor"] = symlink_ancestor
    return roots


_UNIDENTIFIABLE = [
    "no-git",
    "learn-ukrainian-origin",
    "unregistered-origin",
    "lookalike-origin",
    "two-origins",
    "no-origin",
    "include",
    "url-rewrite",
    "marker",
    "malformed-config",
    "worktree-config-origin",
    "marked-primary",
    "subdirectory",
    "symlink-to-learn-ukrainian",
    "gitfile-no-space",
    "linked-worktree",
    "separate-git-dir",
    "separate-git-dir-linked",
    "separate-dot-git",
    "separate-dot-git-linked",
    "symlinked-git-dir",
    "embedded-git-submodule",
    "embedded-git-submodule-corrupt-index",
    "embedded-git-submodule-missing-index",
    "embedded-git-submodule-corrupt-config",
    "non-directory-marker-ancestor",
    "symlink-marker-ancestor",
]


@pytest.mark.parametrize("case", _UNIDENTIFIABLE)
def test_unidentified_checkout_keeps_the_learn_ukrainian_policy_requirement(tmp_path, monkeypatch, case):
    """Defect class (F1/F3/F5): a checkout Git cannot tie to exactly one consumer row (or a curriculum
    checkout) silently drops the admission policy requirement instead of refusing policy_missing."""
    from lu_machinery.orchestration import fleet_repos, product_policy

    root = _unidentifiable_roots(tmp_path)[case]
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(root))
    # Inherited Git redirection must not substitute another repository's metadata.
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "consumer" / ".git"))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", f"'remote.origin.url'='{_KUBE_DOJO_URL}'")
    assert fleet_repos.fleet_repo_for_checkout(root) is None
    with pytest.raises(product_policy.ProductPolicyError) as exc_info:
        adm.evaluate("read-only", tmp_path / "tasks")
    assert exc_info.value.code == "policy_missing"
    assert not (tmp_path / "fsmonitor-hook-ran").exists()


def test_linked_consumer_worktree_fails_closed_with_typed_reason(tmp_path, monkeypatch):
    """Defect class (F8 primary-only contract): an ordinary linked worktree of a registered
    consumer configured as LU_PRODUCT_ROOT silently receives consumer defaults instead of failing
    closed with policy_missing and requiring the Sources server."""
    from lu_machinery.agent_runtime.sources_read_only import (
        SERVER_RELATIVE_PATH,
        sources_server_path,
        sources_tool_sets,
    )
    from lu_machinery.orchestration import fleet_repos, product_policy

    primary = _checkout(tmp_path / "kd-primary", _KUBE_DOJO_URL)
    linked = tmp_path / "kd-linked"
    _git(primary, "worktree", "add", "-q", "-b", "wt", str(linked))

    # Positive control: the consumer's primary checkout resolves to kube-dojo.
    _allow_eligible_parent_discovery(monkeypatch, primary)
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(primary))
    identified = fleet_repos.fleet_repo_for_checkout(primary)
    assert identified is not None and identified.key == "kube-dojo"
    assert adm.load_product_policy().origin == product_policy.MACHINERY_DEFAULT_ORIGIN
    assert sources_server_path() is None

    # Mount boundaries fail closed at the checkout root, at any ancestor (including same-device
    # bind mounts where st_dev matches and st_ino differs), on unreadable/malformed mountinfo
    # or fdinfo metadata, on cross-device parent stat mismatch/error, and during parent discovery
    # (PR1294-F2 / PR1297-F1).
    import os
    import subprocess
    from types import SimpleNamespace

    from lu_machinery.common import task_scratch
    from lu_machinery.orchestration import execution_safe_git

    resolved_primary = primary.resolve()
    root_st = os.lstat("/")
    real_lstat = os.lstat
    real_run_git = execution_safe_git.run_git
    for fake_table in (
        {42: "/", 99: str(resolved_primary)},
        {42: "/", 99: str(resolved_primary.parent)},
        {},
        None,
    ):
        with monkeypatch.context() as mp:
            mp.setattr(fleet_repos, "_read_mount_table", lambda _t=fake_table: _t)
            assert fleet_repos.fleet_repo_for_checkout(primary) is None
    for fake_fd_mount in (
        lambda fd, _r=(root_st.st_dev, root_st.st_ino): 42 if (os.fstat(fd).st_dev, os.fstat(fd).st_ino) == _r else 99,
        lambda _fd: None,
    ):
        with monkeypatch.context() as mp:
            mp.setattr(fleet_repos, "_read_mount_table", lambda: {42: "/"})
            mp.setattr(fleet_repos, "_read_fd_mount_id", fake_fd_mount)
            assert fleet_repos.fleet_repo_for_checkout(primary) is None
    # Parser-level and end-to-end refusal on raw malformed /proc/self/mountinfo and /proc/self/fdinfo files
    # (including oversized 5,000-digit / out-of-range kernel IDs, PR1297-F1). Fail closed by class
    # (PR1297-F4, CTO class decision): one non-canonical or non-printable field in ANY line, related or
    # not (CR, control, bidi or non-ASCII separator characters, undecodable bytes, raw backslashes,
    # non-kernel escapes, padding, non-normalized mount points), refuses the whole table.
    valid_root_line = b"42 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw\n"
    oversized_id = b"9" * 5000

    def _rec(mount_point=b"/other", *, opts=b"rw", optional=b"", fstype=b"ext4", source=b"/dev/sda1", sb=b"rw"):
        return b" ".join([b"99 42 8:1 /", mount_point, opts, *([optional] if optional else []), b"-", fstype, source, sb]) + b"\n"

    for idx, bad_mountinfo in enumerate(
        (
            valid_root_line + b"99 42 8:1\n",  # truncated record after valid root
            valid_root_line + b"99 42 8:1 / /mnt\n",  # invalid 5-field record missing '-'
            valid_root_line + b"42 1 8:1 / /other rw - ext4 /dev/sda1 rw\n",  # duplicate mount id
            valid_root_line + oversized_id + b" 42 8:1 / /other rw - ext4 /dev/sda1 rw\n",  # >4300-digit id
            valid_root_line + b"2147483648 42 8:1 / /other rw - ext4 /dev/sda1 rw\n",  # >int32 max id
            valid_root_line + b"099 42 8:1 / /other rw - ext4 /dev/sda1 rw\n",  # non-canonical id (leading zero)
            valid_root_line + _rec(b"/bad\\777"),  # invalid octal escape
            valid_root_line + _rec(b"/bad\\101"),  # escape of a byte the kernel never escapes
            valid_root_line + _rec(b"/bad\\x"),  # raw backslash
            valid_root_line + _rec(b"/bad\\011tab"),  # escaped control byte
            valid_root_line + _rec(b"/bad\\000"),  # escaped NUL
            valid_root_line + _rec(b"/mnt/unrelated\xff"),  # undecodable path byte (PR1297-F3 reversed)
            valid_root_line + _rec(b"/mnt/unrelated\rdir"),  # CR in path (PR1297-F3 reversed)
            valid_root_line + _rec("/mnt/\u202ertl".encode()),  # bidi format character (Cf)
            valid_root_line + _rec("/mnt/\u00a0nbsp".encode()),  # non-ASCII separator (Zs)
            valid_root_line + _rec("/mnt/\U0001fae9".encode()),  # Cn in Unicode 15.0 (So since 16.0): refused everywhere
            valid_root_line + _rec("/mnt/a\u00adb".encode()),  # SOFT HYPHEN: Cf, refused everywhere
            valid_root_line + _rec(b"/mnt/hash\\043"),  # '#' escape the path writer never emits
            valid_root_line + _rec(b"/mnt/"),  # non-normalized mount point
            valid_root_line + _rec(b"/mnt//x"),
            valid_root_line + _rec(b"/mnt/../x"),
            valid_root_line + _rec(b"//mnt"),
            valid_root_line + _rec(b"relative"),
            valid_root_line + _rec(opts=b"rw\r"),  # CR in mount options (PR1297-F4)
            valid_root_line + _rec(opts=b"rw\\054ro"),  # escape in an unescaped kernel field
            valid_root_line + _rec(optional=b"shared:1\r"),  # CR in an optional field (PR1297-F4)
            valid_root_line + _rec(optional=b"shared:1\x0b"),  # VT in an optional field
            valid_root_line + _rec(fstype=b"ext4\r"),  # CR in fs type (PR1297-F4)
            valid_root_line + _rec(source=b"/dev/sda1\r"),  # CR in source (PR1297-F4)
            valid_root_line + _rec(sb=b"rw\r"),  # CR in super options (PR1297-F4)
            valid_root_line + _rec(sb=b"rw,errors=\x1b"),  # ESC in super options
            valid_root_line + b"99 42 8:1 / /other rw  - ext4 /dev/sda1 rw\n",  # double-space padding
            valid_root_line + b" 99 42 8:1 / /other rw - ext4 /dev/sda1 rw\n",  # leading padding
            valid_root_line + b"99 42 8:1 / /other rw - ext4 /dev/sda1 rw \n",  # trailing padding
            valid_root_line + b"99\t42 8:1 / /other rw - ext4 /dev/sda1 rw\n",  # tab separator
            valid_root_line + b"\n",  # empty line
            valid_root_line.rstrip(b"\n"),  # missing trailing newline
            b"",
        )
    ):
        fake_mi = tmp_path / f"mountinfo-{idx}"
        fake_mi.write_bytes(bad_mountinfo)
        with monkeypatch.context() as mp:
            mp.setattr(task_scratch, "_MOUNTINFO_PATH", fake_mi)
            assert fleet_repos._read_mount_table() is None, bad_mountinfo[-80:]
            assert fleet_repos.fleet_repo_for_checkout(primary) is None
            with pytest.raises(product_policy.ProductPolicyError) as bad_pol:
                adm.load_product_policy()
            assert bad_pol.value.code == "policy_missing"
            assert sources_server_path() == primary / SERVER_RELATIVE_PATH
    with monkeypatch.context() as mp:
        mp.setattr(task_scratch, "_MOUNTINFO_PATH", tmp_path / "missing-mountinfo")
        assert fleet_repos.fleet_repo_for_checkout(primary) is None
    # Canonical kernel encodings of unrelated mounts keep the consumer eligible: escaped space and
    # backslash, literal '#' in paths, UTF-8 names (including code points assigned after Unicode 3.2.0
    # and printable in 15.0, PR1300-F2), nsfs roots, deleted mount points, mangle()'s '#' escape in fs
    # type and source (FUSE subtype and source), and escaped super-option commas.
    real_mi_bytes = task_scratch._MOUNTINFO_PATH.read_bytes()
    unrelated_valid_mi = tmp_path / "mountinfo-canonical-escapes"
    unrelated_valid_mi.write_bytes(
        real_mi_bytes
        + b"999001 1 8:1 /src /mnt/with\\040space\\134slash rw - ext4 /dev/sda1 rw\n"
        + "999002 1 0:4 net:[4026532617] /run/netns/дані rw shared:5 - nsfs nsfs rw\n".encode()
        + b"999003 1 0:52 / /mnt/gone\\040(deleted) rw,relatime - overlay overlay rw,lowerdir=/a\\054b\n"
        + b"999004 1 0:53 / /mnt/fuse#dir rw - fuse.sample\\043type sample\\043source rw,user_id=0\n"
        + "999005 1 8:1 / /mnt/\u20b4\u2184 rw - ext4 /dev/sda1 rw\n".encode()
    )
    with monkeypatch.context() as mp:
        mp.setattr(task_scratch, "_MOUNTINFO_PATH", unrelated_valid_mi)
        parsed = fleet_repos._read_mount_table()
        assert parsed is not None
        assert parsed[999001] == "/mnt/with space\\slash"
        assert parsed[999002] == "/run/netns/дані"
        assert parsed[999003] == "/mnt/gone (deleted)"
        assert parsed[999004] == "/mnt/fuse#dir"
        assert parsed[999005] == "/mnt/\u20b4\u2184"
        identified_with_unrelated = fleet_repos.fleet_repo_for_checkout(primary)
        assert identified_with_unrelated is not None and identified_with_unrelated.key == "kube-dojo"
    fake_fdinfo_dir = tmp_path / "fdinfo"
    fake_fdinfo_dir.mkdir()
    # Canonical kernel fdinfo parses, up to the int32 bound.
    (fake_fdinfo_dir / "100").write_bytes(b"pos:\t0\nflags:\t012200000\nmnt_id:\t2147483647\nino:\t2\n")
    with monkeypatch.context() as mp:
        mp.setattr(fleet_repos, "_FDINFO_DIR", fake_fdinfo_dir)
        assert fleet_repos._read_fd_mount_id(100) == 2147483647
    for fd_num, bad_fdinfo in enumerate(
        (
            b"pos:\t0\nflags:\t012200000\nmnt_id:\t42\nmnt_id:\t99\nino:\t2\n",  # conflicting ids
            b"pos:\t0\nmnt_id:\t42\nmnt_id:\t42\n",  # duplicate id
            b"pos:\t0\npos:\t0\nmnt_id:\t42\n",  # duplicate unrelated key
            b"pos:\t0\nmnt_id:\t42\n\x0bmnt_id:\t99\n",  # VT-padded key beside a canonical one (PR1297-F4)
            b"pos:\t0\nmnt_id :\t42\n",  # padded key
            b"pos:\t0\nMNT_ID:\t42\n",  # case variant key
            b"pos:\t0\nmnt_id: 42\n",  # space instead of tab
            b"pos:\t0\nmnt_id:\t 42\n",  # padded value
            b"pos:\t0\nmnt_id:\t42\r\n",  # CR
            b"pos:\t0\nmnt_id:\t042\n",  # non-canonical id
            b"pos:\t0\n\nmnt_id:\t42\n",  # empty line
            b"pos:\t\xff\nmnt_id:\t42\n",  # non-ASCII value
            b"pos:\t0\nmnt_id:\tbad\n",  # non-integer id
            b"pos:\t0\nino:\t2\n",  # missing mnt_id
            b"pos:\t0\nmnt_id:\t42",  # missing trailing newline
            b"pos:\t0\nmnt_id:\t" + oversized_id + b"\n",  # >4300-digit id
            b"pos:\t0\nmnt_id:\t2147483648\n",  # >int32 max id
            b"",
        ),
        start=101,
    ):
        (fake_fdinfo_dir / str(fd_num)).write_bytes(bad_fdinfo)
        with monkeypatch.context() as mp:
            mp.setattr(fleet_repos, "_FDINFO_DIR", fake_fdinfo_dir)
            assert fleet_repos._read_fd_mount_id(fd_num) is None, bad_fdinfo
    with monkeypatch.context() as mp:
        mp.setattr(fleet_repos, "_FDINFO_DIR", fake_fdinfo_dir)
        assert fleet_repos.fleet_repo_for_checkout(primary) is None
    for mode in ("cross-dev", "lstat-error"):
        with monkeypatch.context() as mp:
            def _fake_lstat(path, *, _mode=mode, _real=real_lstat, _parent=resolved_primary.parent):
                if Path(path) == _parent:
                    if _mode == "lstat-error":
                        raise OSError("stat failed")
                    st = _real(path)
                    return SimpleNamespace(st_mode=st.st_mode, st_dev=st.st_dev + 1, st_ino=st.st_ino)
                return _real(path)

            mp.setattr(os, "lstat", _fake_lstat)
            assert fleet_repos.fleet_repo_for_checkout(primary) is None
    with monkeypatch.context() as mp:
        def _fake_mount_stop(args, *, cwd, **kw):
            if Path(cwd) == resolved_primary.parent and "--show-toplevel" in args:
                return subprocess.CompletedProcess(
                    args,
                    128,
                    b"",
                    b"fatal: not a git repository (or any parent up to mount point /mnt)\n"
                    b"Stopping at filesystem boundary (GIT_DISCOVERY_ACROSS_FILESYSTEM not set).\n",
                )
            return real_run_git(args, cwd=cwd, **kw)

        mp.setattr(execution_safe_git, "run_git", _fake_mount_stop)
        assert fleet_repos.fleet_repo_for_checkout(primary) is None
    # The process root is never a consumer, even when Git reports it as a registered standalone
    # checkout: it has no parent to discover from and is itself a mount point (PR1294-F2 at "/").
    with monkeypatch.context() as mp:
        def _fake_root_checkout(args, *, cwd, **kw):
            if "--show-toplevel" in args:
                return subprocess.CompletedProcess(args, 0, b"/\n/.git\n", b"")
            if "config" in args:
                origin = b"remote.origin.url\n" + _KUBE_DOJO_URL.encode() + b"\0"
                return subprocess.CompletedProcess(args, 0, origin, b"")
            return real_run_git(args, cwd=cwd, **kw)

        mp.setattr(execution_safe_git, "run_git", _fake_root_checkout)
        mp.setattr(fleet_repos, "_read_mount_table", lambda: None)
        assert fleet_repos.fleet_repo_for_checkout(Path("/")) is None

    # Linked worktree of that same primary fails closed on both policy and Sources server.
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(linked))
    assert fleet_repos.fleet_repo_for_checkout(linked) is None
    with pytest.raises(product_policy.ProductPolicyError) as load_exc:
        adm.load_product_policy()
    assert load_exc.value.code == "policy_missing"
    with pytest.raises(product_policy.ProductPolicyError) as eval_exc:
        adm.evaluate("read-only", tmp_path / "tasks")
    assert eval_exc.value.code == "policy_missing"
    assert sources_server_path() == linked / SERVER_RELATIVE_PATH
    with pytest.raises(FileNotFoundError):
        sources_tool_sets()


def test_fleet_repos_validates_declared_product_files(tmp_path, monkeypatch):
    """Defect class (F5 config validation): a malformed product file declaration, a declaration naming a
    location machinery does not read, or a Learn Ukrainian row without both declarations is accepted."""
    import yaml

    from lu_machinery.agent_runtime.sources_read_only import sources_server_path
    from lu_machinery.orchestration import fleet_repos, product_policy

    lu_row = {
        "github": "learn-ukrainian/learn-ukrainian.github.io",
        "local_name": "learn-ukrainian",
        "default": True,
        "sources_server": ".mcp/servers/sources/server.py",
        "admission_policy": "scripts/curriculum/admission_policy.v1.json",
    }

    def load(rows: dict) -> dict:
        cfg = tmp_path / "fleet_repos.yaml"
        cfg.write_text(yaml.safe_dump({"version": 1, "repos": rows}), encoding="utf-8")
        fleet_repos.clear_repository_cache()  # the registry reader caches by path
        return fleet_repos.load_fleet_repos(cfg)

    load({"primary": lu_row})
    for field in ("sources_server", "admission_policy"):
        for bad in (None, "", " ", "\t\n", 123, ["x"]):
            with pytest.raises(fleet_repos.FleetRepoError, match=field):
                load({"primary": {**lu_row, field: bad}})
        for bad_path in ("tools/server.py", "policy/admission_policy.v1.json", "typo"):
            with pytest.raises(fleet_repos.FleetRepoError, match=f"{field} must be"):
                load({"primary": {**lu_row, field: bad_path}})
            with pytest.raises(fleet_repos.FleetRepoError, match=f"{field} must be"):
                load(
                    {
                        "primary": {
                            **lu_row,
                            "github": "learn-ukrainian/renamed",
                            "alternate_github": "learn-ukrainian/learn-ukrainian.github.io",
                            "repository_id": 1,
                            "visibility": "public",
                            field: bad_path,
                        }
                    }
                )
        for github in ("learn-ukrainian/learn-ukrainian.github.io", "Learn-Ukrainian/LEARN-UKRAINIAN.github.io"):
            with pytest.raises(fleet_repos.FleetRepoError, match=f"{field} is required"):
                load({"primary": {**{k: v for k, v in lu_row.items() if k != field}, "github": github}})

    # Read-time defense in depth: a row constructed with a non-canonical location refuses where read.
    consumer = _checkout(tmp_path / "consumer", _KUBE_DOJO_URL)
    _allow_eligible_parent_discovery(monkeypatch, consumer)
    catalog = {
        **load({"primary": lu_row}),
        "kube-dojo": fleet_repos.FleetRepo(
            key="kube-dojo",
            github="kube-dojo/kube-dojo.github.io",
            local_name="kube-dojo",
            role="",
            sources_server="tools/server.py",
            admission_policy="policy/admission_policy.v1.json",
        ),
    }
    monkeypatch.setattr(fleet_repos, "_bundled_catalog", lambda: catalog)
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(consumer))
    with pytest.raises(ValueError, match="sources_server must be"):
        sources_server_path()
    with pytest.raises(product_policy.ProductPolicyError) as exc_info:
        adm.load_product_policy()
    assert exc_info.value.code == "policy_origin_mismatch"


def test_strict_inventory_skips_foreign_json_beside_records(tmp_path):
    """Defect class: a strict reader refuses the whole store over a file the record parser calls foreign.

    Policy, build and receipt JSON objects written beside task records make no record claim, even
    with a ``status`` or a string ``schema_version`` as the live store's build and receipt files
    carry; the strict inventory skips them exactly as ``list_tasks(strict=True)`` does, so the turn
    child count works.
    """
    tasks = tmp_path / "tasks"
    child = _record(tasks, "turn-child", parent_task_id="turn-parent", parent_run_nonce="nonce-turn-parent")
    archive = tasks / "archive"
    archive.mkdir()
    (tasks / "atlas-01a193ab-parent11943-ac-policy.json").write_text(
        json.dumps({"criteria": [{"id": "AC-1", "applies": True}]}), encoding="utf-8"
    )
    (tasks / "turn-child.base-build.json").write_text(json.dumps({"status": "ok", "level": "a1"}), encoding="utf-8")
    (tasks / "turn-child.behavior-receipt.json").write_text(
        json.dumps({"schema_version": "code-review-receipt.v1", "exit_code": 0}), encoding="utf-8"
    )
    (archive / "turn-child.review-receipt.json").write_text(
        json.dumps({"schema": "behavior-receipt.v1", "task_id": "turn-child"}), encoding="utf-8"
    )
    (archive / "empty-list.json").write_text("[]", encoding="utf-8")

    records = adm.strict_task_inventory_in(tasks)

    assert [record["task_id"] for record in records] == ["turn-child"]
    assert records[0] == json.loads(child.read_text(encoding="utf-8"))
    assert adm.count_turn_children(tasks, "turn-parent", "nonce-turn-parent") == 1


_CLOSEOUT_REPORT = {
    "apply": True, "branch_status": {}, "criterion_receipts": [], "errors": [], "lifecycle_observations": [],
    "matched_worktrees": [], "ok": True, "pr": 7,
}


@pytest.mark.parametrize(
    ("suffix", "receipt"),
    [
        pytest.param(".closeout.json", _CLOSEOUT_REPORT, id="closeout"),
        pytest.param(".closeout-final.json", _CLOSEOUT_REPORT, id="closeout-final"),
        pytest.param(".merge-closeout.json", _CLOSEOUT_REPORT, id="merge-closeout"),
        pytest.param(
            ".landing-report.json",
            {
                "ci": "green", "enqueued": True, "failed_jobs": [], "implementation_changes": [], "merged": True,
                "new_review_rounds": 0, "new_tasks_or_prs": [], "pr": 7, "residual_owner": "none", "residuals": [],
                "review": "APPROVE",
            },
            id="landing-report",
        ),
        pytest.param(
            ".resolver-red_team.json",
            {
                "advisory": True, "branch_facts": {}, "catalog_reviewed_on": "2026-01-01", "claude_account": "a",
                "fail_closed_reason": None, "limitation": None, "policy_version": "v1", "quorum": [],
                "quorum_rule": "single", "resolved_risk": "high", "review_mode": "red_team", "routing_snapshot": {},
                "selected": {}, "substitution_note": None, "trace": [],
            },
            id="resolver-red_team",
        ),
        pytest.param(
            ".scope.json",
            {
                "frozen_files": [], "frozen_non_test_loc": 1, "intended_behavior": "x", "issue_ref": "#1",
                "non_goals": [], "owner_boundary": "x", "review_profile": "infra", "risk": "critical", "target": "x",
            },
            id="scope",
        ),
    ],
)
def test_strict_inventory_skips_review_tool_receipts_without_identity(tmp_path, suffix, receipt):
    """Defect class: a review tool's receipt (a PR number or review flag, no task_id) reads as a legacy record claim.

    The key sets are the live store's closeout, landing-report, resolver and scope receipts, with
    synthetic values; none names a task_id, repository, status or agent, so none claims a run.
    """
    tasks = tmp_path / "tasks"
    _record(tasks, "turn-child", parent_task_id="turn-parent", parent_run_nonce="nonce-turn-parent")
    (tasks / f"turn-child{suffix}").write_text(json.dumps(receipt), encoding="utf-8")

    assert [record["task_id"] for record in adm.strict_task_inventory_in(tasks)] == ["turn-child"]
    assert adm.count_turn_children(tasks, "turn-parent", "nonce-turn-parent") == 1


@pytest.mark.parametrize(
    ("name", "raw"),
    [
        pytest.param("truncated.json", b'{"task_id": "truncated", "status": "runn', id="damaged-record-claim"),
        pytest.param("bad-schema.json", b'{"task_id": "bad-schema", "schema_version": "2"}', id="invalid-schema"),
        pytest.param("zeroed-child.json", b"\x00" * 64, id="v2-name-zero-filled"),
        pytest.param("emptied-child.json", b"", id="v2-name-empty"),
        pytest.param(
            "bare-members.json", b'"task_id": "bare-members", "schema_version": 2, "status": "running"', id="bare-members"
        ),
        pytest.param(
            "array-record.json",
            b'[{"task_id": "array-record", "schema_version": 2, "status": "running"}]',
            id="array-of-record",
        ),
        pytest.param("lost-identity.json", b'{"schema_version": 2, "status": "running"}', id="int-schema-object"),
        pytest.param("note-list.json", b'["note"]', id="non-empty-foreign-array"),
        pytest.param("nan-report.json", b'{"status": "ok", "elapsed_s": NaN}', id="non-json-nan"),
        pytest.param("inf-report.json", b'{"status": "ok", "elapsed_s": Infinity}', id="non-json-infinity"),
        pytest.param("neg-inf-report.json", b'{"status": "ok", "elapsed_s": -Infinity}', id="non-json-negative-infinity"),
    ],
)
def test_strict_inventory_still_refuses_record_claims_that_fail_to_parse(tmp_path, name, raw):
    """Defect class: skipping foreign files also hides a damaged record, so a live child escapes the cap."""
    tasks = tmp_path / "tasks"
    _record(tasks, "turn-child", parent_task_id="turn-parent", parent_run_nonce="nonce-turn-parent")
    (tasks / name).write_bytes(raw)

    with pytest.raises(ValueError, match=rf"unreadable task record {name}"):
        adm.strict_task_inventory_in(tasks)
    with pytest.raises(ValueError, match="cannot verify turn child count"):
        adm.count_turn_children(tasks, "turn-parent", "nonce-turn-parent")


def _signed_policy(document: dict) -> dict:
    from lu_machinery.orchestration import product_policy

    payload = json.loads(json.dumps(document))
    payload[product_policy.DIGEST_FIELD] = product_policy.canonical_digest(payload)
    return payload


def _v1_policy_doc() -> dict:
    from lu_machinery.orchestration import product_policy

    return _signed_policy(
        {
            "schema": product_policy.SCHEMA,
            "schema_version": product_policy.SCHEMA_VERSION,
            "origin": product_policy.POLICY_REL,
            "seats": {
                "content_agent_types": sorted(product_policy._V1_CONTENT_AGENT_TYPE_FLOOR),
                "ukrainian_content_families": sorted(product_policy._V1_UKRAINIAN_CONTENT_FAMILY_CEILING),
                "ukrainian_review_seats": [
                    {"route": route, "family": family}
                    for route, family in sorted(product_policy._V1_REVIEW_SEAT_CEILING)
                ],
            },
            "receipts": {
                "learner_payload_paths": sorted(product_policy._V1_LEARNER_PAYLOAD_FLOOR),
                "review_receipts_by_author_family": {
                    author: sorted(families)
                    for author, families in sorted(product_policy._V1_RECEIPTS_BY_AUTHOR_FLOOR.items())
                },
                "review_receipts_default": sorted(product_policy._V1_RECEIPTS_DEFAULT_FLOOR),
            },
        }
    )


def _v2_policy_doc(*, seats: list[dict] | None = None) -> dict:
    from lu_machinery.orchestration import product_policy

    doc = _v1_policy_doc()
    doc["schema_version"] = product_policy.SCHEMA_VERSION_V2
    doc["origin"] = product_policy.POLICY_REL_V2
    doc["seats"]["ukrainian_review_seats"] = (
        seats
        if seats is not None
        else [
            {"route": "agy", "family": "google", "model": None, "transport": "agy", "requires_sources": True},
            {"route": "codex", "family": "openai", "model": None, "transport": "native_codex", "requires_sources": True},
            {
                "route": "claude",
                "family": "anthropic",
                "model": "claude-opus-5-6",
                "transport": "native_claude",
                "requires_sources": True,
            },
        ]
    )
    return _signed_policy(doc)


def test_a_v2_policy_admits_the_anthropic_ukrainian_seat_and_v1_still_refuses_it(
    tmp_path, probe, monkeypatch, capsys
):
    """Defect class: the loader cannot admit the operator-ordered Opus Ukrainian seat in v2, or admits it under v1."""
    from lu_machinery.orchestration import product_policy

    # v1 loads unchanged and does not admit claude/anthropic.
    v1_doc = _v1_policy_doc()
    v1_policy = product_policy.parse_policy(v1_doc, file_name="admission_policy.v1.json")
    assert v1_policy.schema_version == 1
    assert v1_policy.is_ukrainian_review_seat("agy", "google") is True
    assert v1_policy.is_ukrainian_review_seat("codex", "openai") is True
    assert v1_policy.is_ukrainian_review_seat("codex", "openai", sources_available=False) is False
    assert v1_policy.is_ukrainian_review_seat("claude", "anthropic") is False
    assert (
        v1_policy.is_ukrainian_review_seat(
            "claude", "anthropic", model="claude-opus-5-6", transport="native_claude", sources_available=True
        )
        is False
    )

    # Adding claude/anthropic under v1 still fails closed with policy_outside_v1_envelope.
    v1_plus_claude = json.loads(json.dumps(v1_doc))
    v1_plus_claude["seats"]["ukrainian_review_seats"].append({"route": "claude", "family": "anthropic"})
    with pytest.raises(product_policy.ProductPolicyError) as v1_refused:
        product_policy.parse_policy(_signed_policy(v1_plus_claude), file_name="admission_policy.v1.json")
    assert v1_refused.value.code == "policy_outside_v1_envelope"

    # v2-only fields are refused under v1.
    v1_extra_fields = json.loads(json.dumps(v1_doc))
    v1_extra_fields["seats"]["ukrainian_review_seats"][0]["requires_sources"] = True
    with pytest.raises(product_policy.ProductPolicyError) as v1_unknown:
        product_policy.parse_policy(_signed_policy(v1_extra_fields), file_name="admission_policy.v1.json")
    assert v1_unknown.value.code == "policy_field_unknown"

    # A v2 policy loads from a product checkout and admits the operator-ordered Opus seat.
    v2_doc = _v2_policy_doc()
    root = _checkout(tmp_path / "lu-v2", _LEARN_UKRAINIAN_URL)
    v2_path = root / product_policy.POLICY_REL_V2
    v2_path.parent.mkdir(parents=True)
    v2_path.write_text(json.dumps(v2_doc, indent=2), encoding="utf-8")
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(root))

    assert product_policy.default_policy_path() == v2_path
    loaded = adm.load_product_policy()
    assert loaded.schema_version == 2
    assert loaded.origin == product_policy.POLICY_REL_V2
    assert (
        adm.is_ukrainian_review_seat(
            "claude", "anthropic", model="claude-opus-5-6", transport="native_claude", sources_available=True
        )
        is True
    )
    assert adm.is_ukrainian_review_seat("agy", "google", transport="agy", sources_available=True) is True
    assert (
        adm.is_ukrainian_review_seat("codex", "openai", model="gpt-6.2-sol", transport="native_codex", sources_available=True)
        is True
    )
    assert (
        adm.is_ukrainian_review_seat("agy", "google", model="gemini-4-neon-high", transport="agy", sources_available=True)
        is True
    )
    assert adm.precheck("workspace-write", thresholds=_LIMITS) is None
    assert adm.evaluate("workspace-write", tmp_path / "tasks", thresholds=_LIMITS).admitted

    # Omitted or mismatched model/transport/Sources fail closed on v2 (and cross-family models fail closed on v1 too).
    assert adm.is_ukrainian_review_seat("claude", "anthropic") is False
    assert (
        adm.is_ukrainian_review_seat(
            "claude", "anthropic", model="claude-sonnet-5-5", transport="native_claude", sources_available=True
        )
        is False
    )
    assert (
        adm.is_ukrainian_review_seat(
            "claude", "anthropic", model="claude-opus-5-6", transport="agy", sources_available=True
        )
        is False
    )
    assert (
        adm.is_ukrainian_review_seat(
            "claude", "anthropic", model="claude-opus-5-6", transport="native_claude", sources_available=False
        )
        is False
    )
    assert (
        adm.is_ukrainian_review_seat("claude", "anthropic", model="claude-opus-5-6", transport="native_claude") is False
    )
    for bad_codex_model in (
        "claude-opus-5-6",
        "claude-sonnet-5-5",
        "gemini-4-neon-high",
        "grok-4.7-high",
        "gpt-6.2-sol-claude",
        "GPT-6.2-Sol",
        "codex",
        "openai",
        "codex-tools",
        "unknown",
    ):
        assert (
            adm.is_ukrainian_review_seat(
                "codex", "openai", model=bad_codex_model, transport="native_codex", sources_available=True
            )
            is False
        )
    for bad_agy_model in ("gpt-6.2-sol", "claude-opus-5-6", "claude-sonnet-5-5", "grok-4.7-high", "agy", "google"):
        assert adm.is_ukrainian_review_seat("agy", "google", model=bad_agy_model, transport="agy", sources_available=True) is False
    assert v1_policy.is_ukrainian_review_seat("codex", "openai", model="claude-sonnet-5-5") is False
    assert v1_policy.is_ukrainian_review_seat("agy", "google", model="gpt-6.2-sol") is False
    assert adm.is_ukrainian_review_seat("codex", "openai", transport="native_codex", sources_available=False) is False

    # Lookalike model/transport and invalid sources_available fail closed with typed errors.
    for call_kwargs in (
        {"model": "Claude-Opus-5-6", "transport": "native_claude", "sources_available": True},
        {"model": "claude-opus-5-6", "transport": "native-claude", "sources_available": True},
    ):
        with pytest.raises(product_policy.ProductPolicyError) as lookalike_exc:
            loaded.is_ukrainian_review_seat("claude", "anthropic", **call_kwargs)
        assert lookalike_exc.value.code == "lookalike_seat_name"
    with pytest.raises(product_policy.ProductPolicyError) as bad_sources_exc:
        loaded.is_ukrainian_review_seat(
            "claude", "anthropic", model="claude-opus-5-6", transport="native_claude", sources_available="yes"  # type: ignore[arg-type]
        )
    assert bad_sources_exc.value.code == "decision_input_invalid"

    # CLI validates v2 and reports schema v2.
    assert product_policy.main([str(v2_path)]) == 0
    assert f"valid: {product_policy.POLICY_REL_V2} schema v2" in capsys.readouterr().out

    # Preserved v1/v2 refusals: wrong version, renamed origin, altered/truncated payload, symlink, and v1+v2 ambiguity.
    for bad_version in (0, 3, True, "2", 2.0, None):
        bad_ver_doc = _signed_policy({**v2_doc, "schema_version": bad_version})
        with pytest.raises(product_policy.ProductPolicyError) as ver_exc:
            product_policy.parse_policy(bad_ver_doc, file_name="admission_policy.v2.json")
        assert ver_exc.value.code == "policy_version_incompatible"

    for doc, fname in (
        (_signed_policy({**v2_doc, "origin": product_policy.POLICY_REL}), "admission_policy.v1.json"),
        (v2_doc, "admission_policy.v1.json"),
        (v2_doc, "copied.json"),
        (v1_doc, "admission_policy.v2.json"),
    ):
        with pytest.raises(product_policy.ProductPolicyError) as origin_exc:
            product_policy.parse_policy(doc, file_name=fname)
        assert origin_exc.value.code == "policy_origin_mismatch"

    tampered = {**v2_doc, "content_sha256": "0" * 64}
    with pytest.raises(product_policy.ProductPolicyError) as digest_exc:
        product_policy.parse_policy(tampered, file_name="admission_policy.v2.json")
    assert digest_exc.value.code == "policy_digest_mismatch"

    truncated = tmp_path / "admission_policy.v2.json"
    truncated.write_text(json.dumps(v2_doc)[:40], encoding="utf-8")
    with pytest.raises(product_policy.ProductPolicyError) as trunc_exc:
        product_policy.load_policy(truncated)
    assert trunc_exc.value.code == "policy_not_json"

    symlink_root = _checkout(tmp_path / "lu-symlink", _LEARN_UKRAINIAN_URL)
    symlink_policy = symlink_root / product_policy.POLICY_REL_V2
    symlink_policy.parent.mkdir(parents=True)
    symlink_policy.symlink_to(v2_path)
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(symlink_root))
    with pytest.raises(product_policy.ProductPolicyError) as sym_exc:
        adm.load_product_policy()
    assert sym_exc.value.code == "policy_not_regular_file"

    # Both v1 and v2 present in one checkout fails closed with policy_ambiguous.
    v1_beside_v2 = root / product_policy.POLICY_REL
    v1_beside_v2.write_text(json.dumps(v1_doc, indent=2), encoding="utf-8")
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(root))
    with pytest.raises(product_policy.ProductPolicyError) as amb_exc:
        adm.load_product_policy()
    assert amb_exc.value.code == "policy_ambiguous"


def test_a_v2_policy_written_for_opus_55_still_loads_and_names_the_current_seat():
    """Defect class: moving the Claude seat makes a product's valid v2 file unreadable, which stops all its dispatches."""
    from lu_machinery.orchestration import product_policy

    seats = _v2_policy_doc()["seats"]["ukrainian_review_seats"]
    earlier = [{**seat, "model": "claude-opus-5-5"} if seat["route"] == "claude" else seat for seat in seats]
    policy = product_policy.parse_policy(_v2_policy_doc(seats=earlier), file_name="admission_policy.v2.json")
    admitted = {
        model: policy.is_ukrainian_review_seat(
            "claude", "anthropic", model=model, transport="native_claude", sources_available=True
        )
        for model in ("claude-opus-5-6", "claude-opus-5-5")
    }
    assert admitted == {"claude-opus-5-6": True, "claude-opus-5-5": False}


def test_a_v2_policy_with_any_other_new_seat_is_refused():
    """Defect class: schema v2 widens the safety envelope beyond the single operator-ordered Opus seat."""
    from lu_machinery.orchestration import product_policy

    base_v1_seats_in_v2 = [
        {"route": "agy", "family": "google", "model": None, "transport": "agy", "requires_sources": True},
        {"route": "codex", "family": "openai", "model": None, "transport": "native_codex", "requires_sources": True},
    ]

    # Positive tightening control: v2 with only the v1 seats (without anthropic) is admitted,
    # and still rejects cross-family models (including claude-opus-5-6) supplied to unpinned seats.
    tight_v2 = product_policy.parse_policy(_v2_policy_doc(seats=base_v1_seats_in_v2), file_name="admission_policy.v2.json")
    assert tight_v2.schema_version == 2
    assert not any(seat.family == "anthropic" for seat in tight_v2.ukrainian_review_seats)
    assert (
        tight_v2.is_ukrainian_review_seat(
            "codex", "openai", model="claude-opus-5-6", transport="native_codex", sources_available=True
        )
        is False
    )
    assert (
        tight_v2.is_ukrainian_review_seat(
            "codex", "openai", model="claude-sonnet-5-5", transport="native_codex", sources_available=True
        )
        is False
    )
    assert tight_v2.is_ukrainian_review_seat("agy", "google", model="gpt-6.2-sol", transport="agy", sources_available=True) is False
    assert (
        tight_v2.is_ukrainian_review_seat("codex", "openai", model="gpt-6.2-sol", transport="native_codex", sources_available=True)
        is True
    )
    assert tight_v2.is_ukrainian_review_seat("agy", "google", model="gemini-4-neon-high", transport="agy", sources_available=True) is True

    # Any other Anthropic model, transport, route, or Sources bypass is refused by the v2 envelope.
    forbidden_extra_seats = [
        {"route": "claude", "family": "anthropic", "model": "claude-sonnet-5-5", "transport": "native_claude", "requires_sources": True},
        {"route": "claude", "family": "anthropic", "model": "claude-haiku-5-5", "transport": "native_claude", "requires_sources": True},
        {"route": "claude", "family": "anthropic", "model": "claude-fable-5-1", "transport": "native_claude", "requires_sources": True},
        {"route": "claude", "family": "anthropic", "model": None, "transport": "native_claude", "requires_sources": True},
        {"route": "claude", "family": "anthropic", "model": "claude-opus-5-6", "transport": "agy", "requires_sources": True},
        {"route": "claude", "family": "anthropic", "model": "claude-opus-5-6", "transport": "native_claude", "requires_sources": False},
        {"route": "opencode", "family": "anthropic", "model": "claude-opus-5-6", "transport": "opencode", "requires_sources": True},
        {"route": "opencode", "family": "google", "model": None, "transport": "opencode", "requires_sources": True},
        {"route": "cursor", "family": "openai", "model": None, "transport": "cursor", "requires_sources": True},
    ]
    for bad_seat in forbidden_extra_seats:
        doc = _v2_policy_doc(seats=[*base_v1_seats_in_v2, bad_seat])
        with pytest.raises(product_policy.ProductPolicyError) as exc_info:
            product_policy.parse_policy(doc, file_name="admission_policy.v2.json")
        assert exc_info.value.code in {"policy_outside_v2_envelope", "policy_lookalike_entries"}, bad_seat

    # Dropping requires_sources on an existing seat or pinning an unapproved model on agy/google is refused.
    for mutated_v2_seats in (
        [
            {"route": "agy", "family": "google", "model": None, "transport": "agy", "requires_sources": False},
            base_v1_seats_in_v2[1],
        ],
        [
            base_v1_seats_in_v2[0],
            {"route": "codex", "family": "openai", "model": None, "transport": "native_codex", "requires_sources": False},
        ],
        [
            {"route": "agy", "family": "google", "model": "gemini-4-neon", "transport": "agy", "requires_sources": True},
            base_v1_seats_in_v2[1],
        ],
    ):
        with pytest.raises(product_policy.ProductPolicyError) as exc_info:
            product_policy.parse_policy(_v2_policy_doc(seats=mutated_v2_seats), file_name="admission_policy.v2.json")
        assert exc_info.value.code == "policy_outside_v2_envelope"

    # Adding a non-Ukrainian family seat (e.g. cursor/xai or opencode/deepseek) fails closed even if added to content families.
    for route, family, transport in (("cursor", "xai", "cursor"), ("opencode", "deepseek", "opencode")):
        doc = _v2_policy_doc(
            seats=[
                *base_v1_seats_in_v2,
                {"route": route, "family": family, "model": None, "transport": transport, "requires_sources": True},
            ]
        )
        doc["seats"]["ukrainian_content_families"].append(family)
        with pytest.raises(product_policy.ProductPolicyError) as exc_info:
            product_policy.parse_policy(_signed_policy(doc), file_name="admission_policy.v2.json")
        assert exc_info.value.code == "policy_outside_v2_envelope"

    # Missing required v2 seat fields or non-boolean requires_sources fail closed.
    for missing_field in ("model", "transport", "requires_sources"):
        doc = _v2_policy_doc()
        del doc["seats"]["ukrainian_review_seats"][2][missing_field]
        with pytest.raises(product_policy.ProductPolicyError) as exc_info:
            product_policy.parse_policy(_signed_policy(doc), file_name="admission_policy.v2.json")
        assert exc_info.value.code == "policy_field_missing"

    for bad_bool in (1, "true", None):
        doc = _v2_policy_doc()
        doc["seats"]["ukrainian_review_seats"][2]["requires_sources"] = bad_bool
        with pytest.raises(product_policy.ProductPolicyError) as exc_info:
            product_policy.parse_policy(_signed_policy(doc), file_name="admission_policy.v2.json")
        assert exc_info.value.code == "policy_field_invalid"

    # Dropping any v1 floor under v2 (learner payload, content agent type, receipt floor) is refused.
    dropped_payload = _v2_policy_doc()
    dropped_payload["receipts"]["learner_payload_paths"].remove("curriculum/")
    dropped_agent = _v2_policy_doc()
    dropped_agent["seats"]["content_agent_types"] = ["other-orchestrator"]
    dropped_receipt = _v2_policy_doc()
    dropped_receipt["receipts"]["review_receipts_by_author_family"]["google"] = ["anthropic"]
    for doc in (dropped_payload, dropped_agent, dropped_receipt):
        with pytest.raises(product_policy.ProductPolicyError) as exc_info:
            product_policy.parse_policy(_signed_policy(doc), file_name="admission_policy.v2.json")
        assert exc_info.value.code == "policy_outside_v2_envelope"


# --- Release hold (#2132) ---------------------------------------------------------------------------------------------

_HOLD_NONCE = "a" * 32
_OTHER_NONCE = "b" * 32
_HOLD_HEAD = "c" * 40


def test_a_release_hold_holds_only_new_non_release_launches_and_ends_on_its_own(tmp_path, probe, monkeypatch):
    """Defect class: a release hold that blocks the canary itself, never ends after a dead cut, stops workers, or
    ends earlier for a dispatcher whose own setting is shorter than the owner's."""
    tasks = tmp_path / "tasks"
    _record(tasks, "running-writer", pid=11)
    start = datetime(2026, 12, 5, 4, 0, tzinfo=UTC)
    limits = replace(_LIMITS, max_live_write_workers=5, release_hold_s=600.0)
    adm.write_release_hold(tasks, nonce=_HOLD_NONCE, head=_HOLD_HEAD, expires_at=start.timestamp() + 600,
                           window_s=600.0, now=start.timestamp())
    assert not list(tasks.glob(".release-hold*"))  # nothing left beside the record

    def decide(mode, at, nonce=None):
        if nonce is None:
            monkeypatch.delenv(adm.ENV_RELEASE_HOLD_NONCE, raising=False)
        else:
            monkeypatch.setenv(adm.ENV_RELEASE_HOLD_NONCE, nonce)
        return adm.evaluate(mode, tasks, pid_alive=lambda _pid: True, thresholds=limits, now=at)

    during = start + timedelta(seconds=60)
    for mode in ("read-only", "workspace-write"):
        held = decide(mode, during)
        assert not held.admitted
        [failure] = held.failures
        assert failure.startswith(f"{adm.RELEASE_HOLD_ACTIVE}: a release contract canary at {_HOLD_HEAD[:12]}")
        assert "540s more" in failure
        # The hold's own launches and the running worker are untouched.
        assert decide(mode, during, _HOLD_NONCE).admitted
        assert not decide(mode, during, _OTHER_NONCE).admitted
    assert json.loads((tasks / "running-writer.json").read_text())["status"] == "running"
    # A dead cut's hold is stale at its recorded expiry.
    assert decide("read-only", start + timedelta(seconds=600)).admitted
    # The record decides, not this process's shorter setting; nothing is honoured past the 3600 s ceiling.
    record = json.loads(adm.release_hold_path(tasks).read_text())
    adm.release_hold_path(tasks).write_text(json.dumps({**record, "expires_at": record["created_at"] + 1200}))
    assert not decide("read-only", start + timedelta(seconds=1199)).admitted
    assert decide("read-only", start + timedelta(seconds=1200)).admitted
    adm.release_hold_path(tasks).write_text(json.dumps({**record, "expires_at": record["created_at"] + 7200}))
    assert not decide("read-only", start + timedelta(seconds=3599)).admitted
    assert decide("read-only", start + timedelta(seconds=3600)).admitted
    # An unusable record fails closed, but only until it is as old as the setting allows a hold to be.
    adm.release_hold_path(tasks).write_text("{not json")
    os.utime(adm.release_hold_path(tasks), (start.timestamp(), start.timestamp()))
    [failure] = decide("read-only", during).failures
    assert failure.startswith(f"{adm.RELEASE_HOLD_UNREADABLE}: ") and "not a JSON object" in failure
    assert decide("read-only", start + timedelta(seconds=600)).admitted
    with pytest.raises(ValueError, match="above 0 and at most 3600"):
        replace(_LIMITS, release_hold_s=3601.0)
    monkeypatch.setenv(adm.ENV_RELEASE_HOLD_S, "120")
    monkeypatch.setenv(adm.ENV_ADMISSION_FILE, "")
    assert adm.load_thresholds().release_hold_s == 120.0


def test_concurrent_release_holds_never_replace_each_other(tmp_path, monkeypatch):
    """Defect class: two cuts' canaries race and one silently replaces or removes the other's hold, a contender
    with a shorter setting displaces a live owner, or a dead cut's hold that admission ignores refuses the next cut."""
    import threading

    tasks = tmp_path / "tasks"
    now = 1_000_000.0
    barrier = threading.Barrier(2, timeout=5)
    outcomes: dict[str, str] = {}

    def claim(nonce: str) -> None:
        barrier.wait()
        try:
            adm.write_release_hold(tasks, nonce=nonce, head=_HOLD_HEAD, expires_at=now + 600, window_s=600.0, now=now)
            outcomes[nonce] = "held"
        except adm.ReleaseHoldBusy as exc:
            outcomes[nonce] = str(exc)

    threads = [threading.Thread(target=claim, args=(nonce,)) for nonce in (_HOLD_NONCE, _OTHER_NONCE)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    [winner] = [nonce for nonce, outcome in outcomes.items() if outcome == "held"]
    [loser] = [nonce for nonce in outcomes if nonce != winner]
    assert outcomes[loser].startswith(f"{adm.RELEASE_HOLD_ACTIVE}: another release hold")
    assert json.loads(adm.release_hold_path(tasks).read_text())["nonce"] == winner
    # Only the owner removes its hold; the loser's cleanup leaves it in place.
    assert adm.remove_release_hold(tasks, loser) is False
    assert adm.release_hold_path(tasks).exists()
    assert adm.remove_release_hold(tasks, winner) is True
    assert not adm.release_hold_path(tasks).exists()
    # An expired hold no longer blocks the next run.
    adm.write_release_hold(tasks, nonce=winner, head=_HOLD_HEAD, expires_at=now + 60, window_s=600.0, now=now)
    adm.write_release_hold(tasks, nonce=loser, head=_HOLD_HEAD, expires_at=now + 660, window_s=600.0, now=now + 60)
    assert json.loads(adm.release_hold_path(tasks).read_text())["nonce"] == loser
    # A contender with a shorter setting never displaces a live owner (this process) before its recorded expiry.
    with pytest.raises(adm.ReleaseHoldBusy, match="539s more"):
        adm.write_release_hold(tasks, nonce=winner, head=_HOLD_HEAD, expires_at=now + 181, window_s=60.0,
                               now=now + 121)
    # Admission keeps honouring that hold through its recorded expiry, whatever a dispatcher's own setting.
    limits = replace(_LIMITS, release_hold_s=60.0)
    assert adm.release_hold_refusal(tasks, limits, now=now + 121, holder_nonce=None).startswith(adm.RELEASE_HOLD_ACTIVE)
    # Once the owner is dead, the next canary reclaims its hold by the current setting and is never refused by it.
    probed: list[int] = []
    monkeypatch.setattr(adm, "process_alive", lambda pid: probed.append(pid) or False)
    adm.write_release_hold(tasks, nonce=winner, head=_HOLD_HEAD, expires_at=now + 181, window_s=60.0, now=now + 121)
    assert json.loads(adm.release_hold_path(tasks).read_text())["nonce"] == winner and probed == [os.getpid()]
    assert adm.release_hold_refusal(tasks, limits, now=now + 122, holder_nonce=winner) is None
    assert adm.release_hold_refusal(tasks, limits, now=now + 122, holder_nonce=loser).startswith(adm.RELEASE_HOLD_ACTIVE)
    with pytest.raises(ValueError, match="within its 60s window"):
        adm.write_release_hold(tasks, nonce=winner, head=_HOLD_HEAD, expires_at=now + 300, window_s=60.0,
                               now=now + 121)


def _hold_refusal(tasks: Path, at: float, nonce: str | None = None) -> str | None:
    return adm.release_hold_refusal(tasks, replace(_LIMITS, release_hold_s=600.0), now=at, holder_nonce=nonce)


def test_a_release_hold_ends_with_its_owner_process(tmp_path):
    """Defect class: an aborted release keeps every new start waiting until the hold expires (2026-12-25), or a
    living release loses its hold."""
    import subprocess
    import sys

    tasks = tmp_path / "tasks"
    now = time.time()
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from lu_machinery.orchestration import dispatch_admission as adm\n"
        "tasks, nonce, head, now = Path(sys.argv[1]), sys.argv[2], sys.argv[3], float(sys.argv[4])\n"
        "adm.write_release_hold(tasks, nonce=nonce, head=head, expires_at=now + 600, window_s=600.0, now=now)\n"
        "print('held', flush=True)\n"
        "sys.stdin.read()\n"
    )
    with subprocess.Popen(
        [sys.executable, "-c", script, str(tasks), _HOLD_NONCE, _HOLD_HEAD, repr(now)],
        cwd=Path(__file__).resolve().parents[2], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as owner:
        try:
            assert owner.stdout.readline() == "held\n"
            assert _hold_refusal(tasks, now + 1).startswith(adm.RELEASE_HOLD_ACTIVE)
            with pytest.raises(adm.ReleaseHoldBusy):
                adm.write_release_hold(tasks, nonce=_OTHER_NONCE, head=_HOLD_HEAD, expires_at=now + 601,
                                       window_s=600.0, now=now + 1)
        finally:
            owner.kill()
    assert adm.release_hold_path(tasks).exists()  # killed: nothing removed the record
    assert _hold_refusal(tasks, now + 1) is None
    # The next release is not blocked by the hold that admission ignores.
    adm.write_release_hold(tasks, nonce=_OTHER_NONCE, head=_HOLD_HEAD, expires_at=now + 601, window_s=600.0, now=now + 1)
    assert _hold_refusal(tasks, now + 2).startswith(adm.RELEASE_HOLD_ACTIVE)


def _hold_with_owner(tasks: Path, now: float, **identity) -> dict:
    """This process's hold, with its recorded owner identity changed."""
    adm.write_release_hold(tasks, nonce=_HOLD_NONCE, head=_HOLD_HEAD, expires_at=now + 600, window_s=600.0, now=now)
    path = adm.release_hold_path(tasks)
    record = json.loads(path.read_text())
    record["owner_identity"].update(identity)
    record["pid"] = record["owner_identity"]["pid"]
    path.write_text(json.dumps(record))
    return record


def test_a_reused_process_number_does_not_keep_a_dead_releases_hold(tmp_path):
    """Defect class: another process that received the dead owner's number looks like the living owner."""
    tasks = tmp_path / "tasks"
    now = 1_000_000.0
    record = _hold_with_owner(tasks, now)
    assert _hold_refusal(tasks, now + 1).startswith(adm.RELEASE_HOLD_ACTIVE)
    _hold_with_owner(tasks, now, start_time=record["owner_identity"]["start_time"] - 1)
    assert _hold_refusal(tasks, now + 1) is None


@pytest.mark.parametrize("unknown", ["older record", "other namespace", "unreadable process", "impossible number"])
def test_a_release_hold_whose_owner_cannot_be_judged_lasts_until_its_expiry(tmp_path, monkeypatch, unknown):
    """Defect class: "I cannot tell whether the owner lives" is taken for "the owner has ended" (or stops admission)."""
    import subprocess
    import sys

    from lu_machinery.orchestration import dead_worker_state

    tasks = tmp_path / "tasks"
    now = 1_000_000.0
    with subprocess.Popen([sys.executable, "-c", ""]) as gone:
        pass
    if unknown == "older record":
        record = _hold_with_owner(tasks, now, pid=gone.pid)
        del record["owner_identity"]
        adm.release_hold_path(tasks).write_text(json.dumps(record))
    elif unknown == "other namespace":
        _hold_with_owner(tasks, now, pid=gone.pid, pid_namespace="pid:[1]")
    elif unknown == "impossible number":
        _hold_with_owner(tasks, now, pid=10**30)
    else:
        # The start time would prove a reused number, but it cannot be read.
        _hold_with_owner(tasks, now, start_time=1)
        real = dead_worker_state._process_stat

        def unreadable(process: str) -> tuple[int, int]:
            if process != "self":
                raise PermissionError(process)
            return real(process)

        monkeypatch.setattr(dead_worker_state, "_process_stat", unreadable)
    assert _hold_refusal(tasks, now + 599).startswith(adm.RELEASE_HOLD_ACTIVE)
    assert _hold_refusal(tasks, now + 599, _HOLD_NONCE) is None
    assert _hold_refusal(tasks, now + 600) is None


def _seed_class_peaks(
    tasks: Path, pool: Path, agent: str, mode: str, gibs: list[float], now: datetime, *, first: int = 0,
) -> None:
    """Sample one scoped run per entry of ``gibs`` through the admission sampler, then settle it."""
    settled = (now - timedelta(seconds=600)).isoformat()
    for idx, gib in enumerate(gibs, start=first):
        unit = f"{agent}-{mode}-{idx:02d}"
        _fake_pool(pool / "lu-dispatch.slice" / f"{unit}.scope", current=int(gib * _GIB), file_cache=0)
        path = _record(tasks, unit, pid=4000 + idx, mode=mode, agent=agent, launch_mode="scope", launch_unit=unit,
                       started_at=settled, provider_started_at=settled)
        workers = adm.scan_task_records(tasks, pid_alive=lambda _pid: True, now=now).live_workers
        adm.summarize_pool_pending(workers, adm.config_defaults(), pool, now=now, tasks_dir=tasks, record_hwm=True)
        path.unlink()


def test_class_reserve_derived_from_measured_peak_percentile_admits_refusal_replay(tmp_path, probe, monkeypatch):
    """Defect class: a cold class reserve that ignores measured worker peaks refuses work the pool can hold (#2311).

    Modelled on the 2026-12-08 refusal: committed memory sat 0.3 GiB under the write ceiling, and the incoming
    codex write worker's 2.5 GiB matrix reserve was several times what codex write runs were measured to peak at.
    """
    now = datetime(2026, 12, 8, 11, 53, tzinfo=UTC)
    pool = _fake_pool(tmp_path / "lu.slice", current=int(20.2 * _GIB), file_cache=0, high=24 * _GIB)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    tasks = tmp_path / "tasks"
    limits = replace(adm.config_defaults(), max_live_write_workers=24, min_mem_available_gib=3.5)

    matrix = adm.evaluate("workspace-write", tasks, thresholds=limits, now=now, agent="codex")
    assert not matrix.admitted
    assert "plus a 2.5 GiB worker reserve (codex:workspace-write) exceeds" in matrix.failures[0]
    assert matrix.to_record()["worker_mem_reserve_basis"] == "configured"

    # Nineteen runs peaked at 0.2 GiB and one at 1.8 GiB: the nearest-rank p50 of twenty is the 10th, 0.2 GiB.
    _seed_class_peaks(tasks, pool, "codex", "workspace-write", [0.2] * 19 + [1.8], now)
    derived = adm.evaluate("workspace-write", tasks, thresholds=limits, now=now, agent="codex")
    assert derived.admitted, derived.failures
    record = derived.to_record()
    assert record["worker_mem_reserve_gib"] == math.ceil(int(0.2 * _GIB) * 1.25 * 100 / _GIB) / 100 == 0.25
    assert record["worker_mem_reserve_basis"] == "measured p50 of 20 runs in 7 d"
    # Another class has no measurements and keeps its matrix reserve.
    claude = adm.evaluate("workspace-write", tasks, thresholds=limits, now=now, agent="claude")
    assert not claude.admitted and claude.to_record()["worker_mem_reserve_basis"] == "configured"


def test_measured_peaks_over_ceiling_still_refuse(tmp_path, probe, monkeypatch):
    """Defect class: measured reserves letting an over-committed pool through (#2311).

    Measured use always counts: a pool whose measured use is already over the write ceiling refuses even the
    smallest derived reserve. Raising a class above its matrix entry must not make a newly decayed writer
    shrink the shared burst pool.
    """
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    pool = _fake_pool(tmp_path / "lu.slice", current=int(20.6 * _GIB), file_cache=0, high=24 * _GIB)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    tasks = tmp_path / "tasks"
    limits = replace(adm.config_defaults(), max_live_write_workers=24, min_mem_available_gib=3.5)
    _seed_class_peaks(tasks, pool, "codex", "workspace-write", [0.2] * 20, now)
    _seed_class_peaks(tasks, pool, "claude", "workspace-write", [2.4] * 20, now)

    full = adm.evaluate("workspace-write", tasks, thresholds=limits, now=now, agent="codex")
    assert not full.admitted
    assert ("committed memory 20.6 GiB (non-cache use 20.6 GiB plus 0.0 GiB of reserves" in full.failures[0])
    assert "plus a 0.25 GiB worker reserve (codex:workspace-write, measured p50 of 20 runs in 7 d)" in full.failures[0]

    _fake_pool(pool, current=int(17.8 * _GIB), file_cache=0, high=24 * _GIB)
    heavy = adm.evaluate("workspace-write", tasks, thresholds=limits, now=now, agent="claude")
    assert not heavy.admitted  # 17.8 + 3.0 exceeds 20.5 GiB, whereas the old 2.5 would fit.
    record = heavy.to_record()
    assert record["worker_mem_reserve_gib"] == 3.0
    assert record["worker_mem_reserve_basis"] == "measured p50 of 20 runs in 7 d"
    scaled = adm.evaluate("workspace-write", tasks, now=now, agent="claude", record_shadow=False,
                          thresholds=replace(limits, write_scaler=adm.WriteScalerConfig(7, 8, 180)))
    assert scaled.pool_feasibility_warning  # Seven 3 GiB starts exceed the ceiling, seven 2.5 GiB starts fit.
    assert adm.evaluate("workspace-write", tasks, thresholds=limits, now=now, agent="codex").admitted

    # A writer with a 2.5 GiB steady reserve did not decay at the configured ceiling. Its burst
    # cannot pay down the other writers' pool just because its measured class reserve rose to 3.
    settled = (now - timedelta(minutes=5)).isoformat()
    for i, unit in enumerate(("large", "idle1", "idle2")):
        _record(tasks, unit, pid=100 + i, mode="workspace-write", agent="claude", launch_mode="scope",
                launch_unit=unit, started_at=settled, provider_started_at=settled)
        _fake_pool(pool / "lu-dispatch.slice" / f"{unit}.scope", current=2 * _GIB if not i else _GIB // 4,
                   file_cache=0)
    workers = adm.scan_task_records(tasks, pid_alive=lambda _pid: True, now=now).live_workers
    derived, _ = adm.measured_class_reserves(limits, tasks, now=now)
    adm.summarize_pool_pending(workers, derived, pool, now=now, tasks_dir=tasks, record_hwm=True, slots=_burst_slots())
    _fake_pool(pool / "lu-dispatch.slice" / "large.scope", current=4 * _GIB, file_cache=0)
    summary = adm.summarize_pool_pending(
        workers, replace(derived, pool_burst_margin_gib=8.0), pool, now=now, tasks_dir=tasks,
        slots=_burst_slots("large"),
    )
    assert summary.decayed_write_workers == 3 and summary.burst_pool_bytes == 4 * _GIB
    bounded = adm.summarize_pool_pending(
        workers, derived, pool, now=now, tasks_dir=tasks, slots=_burst_slots("large"),
    )
    assert bounded.decayed_write_workers == 3 and bounded.pending_bytes == int(derived.pool_burst_margin_gib * _GIB)


def test_class_reserve_falls_back_to_matrix_when_history_thin_or_unreadable(tmp_path, monkeypatch):
    """Defect class: a derived reserve from too few, stale or untrusted measurements (#2311)."""
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    pool = _fake_pool(tmp_path / "lu.slice", current=_GIB, file_cache=0, high=24 * _GIB)
    tasks = tmp_path / "tasks"
    default_limits = adm.config_defaults()
    # At the real-use default (pool_burst_margin_gib=0.0), a warm writer and the idle burst pool add 0 pending.
    real_use_steady = adm.summarize_pool_pending(
        adm.scan_task_records(tasks, pid_alive=lambda _pid: True, now=now).live_workers,
        default_limits, pool, now=now, tasks_dir=tasks, record_hwm=True, slots=_burst_slots(),
    )
    assert real_use_steady.pending_bytes == 0 and real_use_steady.burst_pool_bytes == 0
    # Exercise the underlying HWM and burst-released budget math with an explicit wide burst margin.
    limits = replace(default_limits, pool_burst_margin_gib=16.0)
    state = tasks / adm.CLASS_PEAKS_STATE_NAME

    def reserve() -> float:
        derived, _basis = adm.measured_class_reserves(limits, tasks, now=now)
        return derived.reserve_matrix_map()["codex:workspace-write"]

    _seed_class_peaks(tasks, pool, "codex", "workspace-write", [0.2] * 19, now)
    assert reserve() == 2.5  # nineteen runs are below the minimum sample count
    _seed_class_peaks(tasks, pool, "codex", "workspace-write", [0.2], now, first=0)
    assert reserve() == 2.5  # a run sampled again is still one run
    _seed_class_peaks(tasks, pool, "codex", "workspace-write", [0.2], now, first=19)
    assert reserve() == 0.25
    # Runs older than the window no longer count.
    assert adm.measured_class_reserves(limits, tasks, now=now + timedelta(days=7))[0] == limits
    # One day ahead is clock skew around midnight; more is a state ahead of the clock and keeps the matrix.
    assert adm.measured_class_reserves(limits, tasks, now=now - timedelta(days=1))[0] != limits
    assert adm.measured_class_reserves(limits, tasks, now=now - timedelta(days=2))[0] == limits
    # One malformed entry beside twenty valid ones, and a symlinked state, keep the matrix.
    text = state.read_text(encoding="utf-8")
    entries = json.loads(text)
    for bad_key in ("bad key", f"{next(iter(entries)).rsplit('/', 1)[0]}/not-a-digest"):
        state.write_text(json.dumps({**entries, bad_key: 1}), encoding="utf-8")
        assert reserve() == 2.5, bad_key
    elsewhere = tmp_path / "elsewhere.state"
    elsewhere.write_text(text, encoding="utf-8")
    state.unlink()
    state.symlink_to(elsewhere)
    assert reserve() == 2.5
    assert adm.measured_class_reserves(limits, None, now=now)[0] == limits


def test_class_peak_history_records_settled_workers_and_prunes_window(tmp_path, probe, monkeypatch):
    """Defect class: a peak recorder that loses a run's later peak, double-counts it, never forgets, or records
    from a report-only dry run (#2311)."""
    now = datetime(2026, 12, 8, 23, 59, 30, tzinfo=UTC)
    settled = (now - timedelta(seconds=600)).isoformat()
    pool = _fake_pool(tmp_path / "lu.slice", current=_GIB, file_cache=0, high=24 * _GIB)
    tasks = tmp_path / "tasks"
    scope = pool / "lu-dispatch.slice" / "writer.scope"
    _record(tasks, "writer", pid=11, mode="workspace-write", agent="codex", launch_mode="scope", launch_unit="writer",
            started_at=settled, provider_started_at=settled)
    _record(tasks, "stranger", pid=12, mode="workspace-write", agent="nobody", launch_mode="scope",
            launch_unit="stranger", started_at=settled, provider_started_at=settled)
    _fake_pool(pool / "lu-dispatch.slice" / "stranger.scope", current=_GIB, file_cache=0)
    day = math.floor(now.timestamp() / 86400)
    _fake_pool(scope, current=int(0.3 * _GIB), file_cache=0)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    monkeypatch.setattr(host_admission, "tasks_dir", lambda: tasks)
    monkeypatch.setattr(adm, "load_thresholds", adm.config_defaults)
    monkeypatch.setattr(adm, "process_alive", lambda _pid: True)
    dry = host_admission.check("read-only", dry_run=True, disk_guard=False)
    assert dry.pool_measured_worker_bytes  # the dry run measured the live scopes...
    assert not (tasks / adm.CLASS_PEAKS_STATE_NAME).exists()  # ...and recorded none of them

    def sample(gib: float, clock: datetime, slots: adm.SlotQueueProbe | None = None) -> dict[str, int]:
        _fake_pool(scope, current=int(gib * _GIB), file_cache=0)
        workers = adm.scan_task_records(tasks, pid_alive=lambda _pid: True, now=clock).live_workers
        adm.summarize_pool_pending(workers, adm.config_defaults(), pool, now=clock, tasks_dir=tasks, record_hwm=True,
                                   slots=slots)
        return json.loads((tasks / adm.CLASS_PEAKS_STATE_NAME).read_text(encoding="utf-8"))

    sample(0.3, now, _burst_slots())
    # A test-burst sample raises the run's peak; a lower one does not; days later it is still one entry.
    held = replace(_burst_slots("writer"), holders=({"task_id": "writer", "slots": 3},))
    sample(1.1, now + timedelta(seconds=10), held)
    sample(0.7, now + timedelta(seconds=20), held)
    sample(0.2, now + timedelta(seconds=60))
    peaks = sample(0.2, now + timedelta(days=2))
    [(key, value), (slot_key, per_slot)] = sorted(peaks.items())  # unknown provider is never recorded
    assert key.startswith(f"{day}/codex:workspace-write/")
    assert value == int(1.1 * _GIB)
    assert slot_key.startswith(f"{day}/test-slot/")
    assert per_slot == math.ceil((int(1.1 * _GIB) - int(0.3 * _GIB)) / 3)
    calibrated, _ = adm.measured_class_reserves(replace(adm.config_defaults(), class_peak_min_samples=1),
                                                tasks, now=now)
    assert calibrated.test_slot_mem_gib == 0.34  # rounded up after the 1.25 margin
    # A writer whose clock was read just before midnight keeps the next day's entries another writer made.
    (tasks / "writer.json").unlink()
    _record(tasks, "later", pid=13, mode="read-only", agent="codex", launch_mode="scope", launch_unit="later",
            started_at=settled, provider_started_at=settled)
    _fake_pool(pool / "lu-dispatch.slice" / "later.scope", current=_GIB // 2, file_cache=0)
    sample(0.2, now + timedelta(days=1))
    peaks = sample(0.2, now)
    assert sorted(key.split("/")[:2] for key in peaks) == [
        [str(day), "codex:workspace-write"], [str(day), "test-slot"], [str(day + 1), "codex:read-only"],
    ]
    # Once a week has passed the settled run's entry is dropped by the next write.
    peaks = sample(0.2, now + timedelta(days=7))
    assert [key.split("/")[1] for key in peaks] == ["codex:read-only"]


def test_terminal_scan_cache_skips_unchanged_and_invalidates_on_replace_edit_or_symlink(tmp_path, monkeypatch):
    """Defect class: stale terminal-record scan cache skips a re-activated/edited record or fails to skip unchanged terminal records."""
    import time

    tasks = tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setattr(adm, "_TERMINAL_CACHE_MIN_FILES", 1)
    monkeypatch.setattr(adm, "_TERMINAL_CACHE_MEMO", {})

    old_ts = time.time() - 120.0
    done_a = tasks / "done-a.json"
    done_b = tasks / "done-b.json"
    active = tasks / "active-1.json"
    done_a.write_text(json.dumps({"task_id": "done-a", "status": "done", "agent": "agy"}), encoding="utf-8")
    done_b.write_text(json.dumps({"task_id": "done-b", "status": "done", "agent": "codex"}), encoding="utf-8")
    active.write_text(json.dumps({"task_id": "active-1", "status": "running", "agent": "agy"}), encoding="utf-8")
    os.utime(done_a, (old_ts, old_ts))
    os.utime(done_b, (old_ts, old_ts))

    # First scan populates cache and yields only the active record.
    first = [state["task_id"] for _, state in adm.iter_active_records(tasks)]
    assert first == ["active-1"]
    cache_path = adm._terminal_cache_path(tasks)
    assert cache_path.is_file()
    assert cache_path.parent != tasks  # never writes *.json or sidecars inside tasks_dir

    # Second scan skips opening unchanged terminal files.
    opened: list[str] = []
    real_open = Path.open

    def tracking_open(self, *args, **kwargs):
        if self.parent == tasks:
            opened.append(self.name)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", tracking_open)
    second = [state["task_id"] for _, state in adm.iter_active_records(tasks)]
    assert second == ["active-1"]
    assert opened == ["active-1.json"]

    # Invalidation 1: atomic os.replace reactivates a cached terminal record.
    tmp_replace = tasks / ".done-a.tmp"
    tmp_replace.write_text(json.dumps({"task_id": "done-a", "status": "running", "agent": "agy"}), encoding="utf-8")
    os.replace(tmp_replace, done_a)
    os.utime(done_a, (old_ts, old_ts))  # even with identical mtime, inode/ctime/size changed
    third = [state["task_id"] for _, state in adm.iter_active_records(tasks)]
    assert third == ["active-1", "done-a"]

    # Invalidation 2: in-place overwrite of a cached terminal record.
    done_b.write_text(json.dumps({"task_id": "done-b", "status": "spawning", "agent": "codex"}), encoding="utf-8")
    fourth = [state["task_id"] for _, state in adm.iter_active_records(tasks)]
    assert fourth == ["active-1", "done-a", "done-b"]

    # Invalidation 3: symlinks are never skipped via cache.
    target = tmp_path / "external.json"
    target.write_text(json.dumps({"task_id": "sym-1", "status": "running", "agent": "agy"}), encoding="utf-8")
    os.utime(target, (old_ts, old_ts))
    sym = tasks / "sym-1.json"
    sym.symlink_to(target)
    fifth = [state["task_id"] for _, state in adm.iter_active_records(tasks)]
    assert "sym-1" in fifth


def test_terminal_status_records_cache_filters_failed_and_invalidates(tmp_path, monkeypatch):
    """Defect class: iter_terminal_status_records misses a failed API record or serves stale metadata after replacement."""
    import time

    tasks = tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setattr(adm, "_TERMINAL_CACHE_MIN_FILES", 1)
    monkeypatch.setattr(adm, "_TERMINAL_CACHE_MEMO", {})

    old_ts = time.time() - 120.0
    ok_rec = tasks / "ok-1.json"
    fail_other = tasks / "fail-agy.json"
    fail_api = tasks / "fail-api.json"
    ok_rec.write_text(json.dumps({"task_id": "ok-1", "status": "done", "agent": "claude"}), encoding="utf-8")
    fail_other.write_text(json.dumps({
        "task_id": "fail-agy", "status": "failed", "agent": "agy", "finished_at": "2026-12-01T00:00:00+00:00",
    }), encoding="utf-8")
    fail_api.write_text(json.dumps({
        "task_id": "fail-api", "status": "failed", "agent": "claude", "claude_account": "szb",
        "finished_at": "2026-12-01T00:00:00+00:00", "error": "credit balance is too low",
    }), encoding="utf-8")
    for p in (ok_rec, fail_other, fail_api):
        os.utime(p, (old_ts, old_ts))

    def only_szb(status, agent, provider, claude_acc, codex_acc, finished_at):
        return status == "failed" and agent == "claude" and claude_acc == "szb"

    # First pass builds cache and yields all failed records (uncached pass reads candidates).
    first = [rec["task_id"] for _, rec in adm.iter_terminal_status_records(
        tasks, statuses=frozenset({"failed", "rate_limited"}), match_metadata=only_szb,
    )]
    assert "fail-api" in first

    # Second pass uses cached failure metadata to skip ok-1 and fail-agy without reading them.
    second = [rec["task_id"] for _, rec in adm.iter_terminal_status_records(
        tasks, statuses=frozenset({"failed", "rate_limited"}), match_metadata=only_szb,
    )]
    assert second == ["fail-api"]

    # Mutate ok-1 into a matching failed record: cache invalidates immediately.
    ok_rec.write_text(json.dumps({
        "task_id": "ok-1", "status": "failed", "agent": "claude", "claude_account": "szb",
        "finished_at": "2026-12-02T00:00:00+00:00",
    }), encoding="utf-8")
    third = [rec["task_id"] for _, rec in adm.iter_terminal_status_records(
        tasks, statuses=frozenset({"failed", "rate_limited"}), match_metadata=only_szb,
    )]
    assert third == ["fail-api", "ok-1"]


def _activate_slots(tmp_path, monkeypatch, limits=_LIMITS):
    """Complete an authorized transition before starting this fixture's workers."""
    from lu_machinery.orchestration import release_pause
    from tests.common.test_test_slots import _proof_path

    proof = _proof_path(tmp_path, monkeypatch)
    with monkeypatch.context() as transition:
        transition.setattr(release_pause, "inspect_active_pauses", lambda root: [{"pause_id": "release"}])
        transition.setattr(host_admission, "tasks_dir", lambda: tmp_path / "tasks")
        transition.setattr(adm, "load_thresholds", lambda: limits)
        with host_admission.test_slot_transition() as challenge:
            proof.write_bytes(challenge)
            proof.chmod(0o444)
    return proof


def test_measured_warm_wave_recovers_writer_without_spending_reader_room(tmp_path, probe, slot_pool, monkeypatch):
    """Idle slots restore every cold reserve, refusing a feasible warm wave (#2897)."""
    now = datetime.now(UTC)
    tasks = tmp_path / "tasks"
    pool = _fake_pool(tmp_path / "lu.slice", current=7 * _GIB, file_cache=0, high=24 * _GIB)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    monkeypatch.setenv(slot_pool.COUNT_ENV, "8")
    _activate_slots(tmp_path, monkeypatch)
    limits = replace(_LIMITS, max_live_write_workers=12)
    start = (now - timedelta(minutes=5)).isoformat()
    for i in range(5):
        unit = f"warm{i}"
        _record(tasks, unit, agent="codex", launch_mode="scope", launch_unit=unit,
                provider_started_at=start, started_at=start)
        _fake_pool(pool / "lu-dispatch.slice" / f"{unit}.scope", current=3 * _GIB // 8, file_cache=0)
    peaks = {f"slot{i}": ("test-slot", int(2.4961 * _GIB)) for i in range(58)}
    peaks.update({f"writer{i}": ("codex:workspace-write", int(2.398 * _GIB)) for i in range(20)})
    adm._record_class_peaks(tasks, peaks, now=now, window_days=7)

    def evaluate():
        return adm.evaluate("workspace-write", tasks, thresholds=limits, now=now, agent="codex",
                            pid_alive=lambda _: True, disk_guard=False)

    with monkeypatch.context() as legacy:
        legacy.setattr(adm, "probe_test_slots", _burst_slots)
        before = evaluate()
    # At default pool_burst_margin_gib=0.0, both legacy and idle lock-census paths charge warm workers and
    # idle slots at measured use (0.0 GiB advance pending).
    assert before.admitted, before.failures
    assert before.pool_pending_bytes == 0
    assert before.pool_burst_bytes == 0
    decision = evaluate()
    assert decision.admitted, decision.failures
    assert decision.pool_pending_bytes == 0
    assert decision.pool_burst_bytes == 0
    assert decision.pool_incoming_reserve_gib == 3.0
    assert decision.pool_admission_limit_bytes == 20.5 * _GIB
    # Once 2 test slots are actively locked under lock-census, both locked slots are charged in full.
    with slot_pool.acquire(2, kind="pytest", wait_s=0):
        active = evaluate()
        assert active.admitted, active.failures
        assert active.pool_burst_bytes == 2 * math.ceil(3.13 * _GIB)
        assert active.pool_pending_bytes == active.pool_burst_bytes
    probe["probe"] = replace(_healthy_probe(), load1=13)
    assert "per CPU" in evaluate().failures[0]
    probe["probe"] = _healthy_probe()
    _fake_pool(pool, current=18 * _GIB, file_cache=0, high=24 * _GIB)
    assert not evaluate().admitted  # 18 + 0.0 + 3.0 = 21.0 > 20.5 write ceiling


@pytest.mark.parametrize("writer_first", [False, True])
def test_cold_writer_and_extra_slots_cannot_both_spend_last_room(tmp_path, probe, slot_pool, monkeypatch, writer_first):
    """A competing test between locked evaluation and cold hold publication must not get a second grant."""
    from lu_machinery.common import admission_memory
    from lu_machinery.dispatcher import store

    pool = _fake_pool(tmp_path / "lu.slice", current=2 * _GIB, file_cache=0, high=12 * _GIB)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    monkeypatch.setenv(slot_pool.COUNT_ENV, "8")
    _activate_slots(tmp_path, monkeypatch)
    tasks = tmp_path / "tasks"
    monkeypatch.setattr(host_admission, "tasks_dir", lambda: tasks)
    monkeypatch.setattr(store, "tasks_dir", lambda: tasks)
    limits = replace(_LIMITS, test_slot_mem_gib=2, write_admission_headroom_gib=1)

    def evaluate(mode):
        return host_admission.evaluate(mode, thresholds=limits, agent="codex", sweep=False, disk_guard=False)

    def reserve(task, mode, initial):
        return host_admission.reserve(task, mode, initial, agent="codex", disk_guard=lambda: False)

    with reserve("reader", "read-only", evaluate("read-only")):
        assert admission_memory.read(slot_pool.pool_dir(), 8).workers == int(0.6 * _GIB)
    initial = evaluate("workspace-write")
    assert initial.admitted
    with slot_pool._pool_mutex(slot_pool.pool_dir()) as owned, monkeypatch.context() as busy:
        assert owned
        busy.setattr(adm, "DEFAULT_LOCK_TIMEOUT_S", 0.001)
        with (pytest.raises(host_admission.Refused, match="test slot capacity lock busy"),
              reserve("contended", "workspace-write", initial)):
            pytest.fail("busy capacity lock allowed a writer")
        assert not (tasks / "contended.json").exists()
    with slot_pool.acquire(2, kind="pytest", wait_s=0, task_id="ordinary"):
        if writer_first:
            real_write = store._write

            def before_cold_publication(*args, **kwargs):
                with pytest.raises(slot_pool.SlotError, match="wait_timeout"):
                    slot_pool.acquire(2, kind="pytest", wait_s=0)
                return real_write(*args, **kwargs)

            monkeypatch.setattr(store, "_write", before_cold_publication)
            with reserve("cold", "workspace-write", initial):
                assert admission_memory.read(slot_pool.pool_dir(), 8).workers == 2.5 * _GIB
                with pytest.raises(slot_pool.SlotError, match="wait_timeout"):
                    slot_pool.acquire(2, kind="pytest", wait_s=0)
                assert slot_pool.status()["queue_depth"] == 0
        else:
            with slot_pool.acquire(2, kind="pytest", wait_s=0, task_id="extra"):
                assert evaluate("workspace-write").pool_burst_bytes == 8 * _GIB
                with (pytest.raises(host_admission.Refused, match="committed memory"),
                      reserve("cold", "workspace-write", initial)):
                    pytest.fail("overcommitted")
                assert not (tasks / "cold.json").exists()
            assert evaluate("workspace-write").admitted


def test_a_holders_growth_cannot_pay_for_a_second_or_unattributed_claim(tmp_path, slot_pool, monkeypatch):
    """Large bursts, duplicate labels, foreign PIDs and draining tickets cannot earn another slot's credit."""
    from lu_machinery.common import admission_memory

    now = datetime.now(UTC)
    tasks = tmp_path / "tasks"
    pool = _fake_pool(tmp_path / "lu.slice", current=10 * _GIB, file_cache=0, high=24 * _GIB)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    monkeypatch.setenv(slot_pool.COUNT_ENV, "8")
    _activate_slots(tmp_path, monkeypatch)
    scope = pool / "lu-dispatch.slice" / "test.scope"
    path = _record(tasks, "holder", agent="codex", launch_mode="scope", launch_unit="test",
                   provider_started_at=(now - timedelta(minutes=5)).isoformat())
    workers = [json.loads(path.read_text())]
    _fake_pool(scope, current=_GIB // 4, file_cache=0)
    (scope / "cgroup.procs").write_text(f"{os.getpid()}\n")
    root = slot_pool._open_pool(os.environ)
    with slot_pool._pool_mutex(root) as owned:
        assert owned
        admission_memory.publish(root, pool, sampled_ns=adm.time.monotonic_ns(), size=8,
                                 charge=_GIB, workers=_GIB, ceiling=20 * _GIB)

    def summary():
        return adm.summarize_pool_pending(workers, _LIMITS, pool, now=now, slots=adm.probe_test_slots(),
                                          tasks_dir=tasks, record_hwm=True)

    summary()
    with slot_pool.acquire(1, kind="pytest", task_id="holder", wait_s=0):
        with slot_pool.acquire(3, kind="pytest", task_id="other", wait_s=0):
            assert summary().burst_pool_bytes == 4 * _GIB
            _fake_pool(scope, current=6 * _GIB, file_cache=0)
            assert summary().burst_pool_bytes == 3 * _GIB
            (scope / "cgroup.procs").write_text("0\n")
            assert summary().burst_pool_bytes == 4 * _GIB
            (scope / "cgroup.procs").write_text(f"{os.getpid()}\n")
        with slot_pool.acquire(3, kind="pytest", task_id="holder", wait_s=0):
            assert summary().burst_pool_bytes == 4 * _GIB
        with slot_pool.acquire(3, kind="pytest", task_id="unknown", wait_s=0):
            assert summary().burst_pool_bytes == 4 * _GIB


def test_settled_zero_growth_counts_without_poisoning_legacy_class_history(tmp_path, slot_pool, monkeypatch):
    """Live zero samples cannot lower p95. A settled run counts once even across multiple samples."""
    tasks = tmp_path / "tasks"
    now = datetime.now(UTC)
    pool = _fake_pool(tmp_path / "lu.slice", current=_GIB, file_cache=0)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    proof = _activate_slots(tmp_path, monkeypatch)
    scope = _fake_pool(pool / "lu-dispatch.slice" / "fixture.scope", current=_GIB // 4, file_cache=0)
    (scope / "cgroup.procs").write_text(f"{os.getpid()}\n")
    path = _record(tasks, "fixture", agent="codex", launch_mode="scope", launch_unit="fixture",
                   provider_started_at=(now - timedelta(minutes=5)).isoformat())
    limits = replace(_LIMITS, class_peak_min_samples=2)
    adm._record_class_peaks(tasks, {"prior": ("test-slot", _GIB)}, now=now, window_days=7)

    def sample():
        adm.summarize_pool_pending([json.loads(path.read_text())], limits, pool, now=now, tasks_dir=tasks,
                                   slots=adm.probe_test_slots(), record_hwm=True)
        return adm.measured_class_reserves(limits, tasks, now=now)[0].test_slot_mem_gib

    sample()
    with slot_pool.acquire(1, kind="pytest", task_id="fixture", wait_s=0):
        assert sample() == limits.test_slot_mem_gib
        _fake_pool(scope, current=_GIB // 8, file_cache=0)
        assert sample() == limits.test_slot_mem_gib
    assert sample() == 1.25
    with monkeypatch.context() as legacy_host:
        from lu_machinery.common import admission_memory

        legacy_host.setattr(admission_memory, "DRAIN_PROOF", proof.with_suffix(".missing"))
        assert adm.measured_class_reserves(limits, tasks, now=now)[0].test_slot_mem_gib == limits.test_slot_mem_gib
    legacy = json.loads((tasks / adm.CLASS_PEAKS_STATE_NAME).read_text())
    assert [v for k, v in legacy.items() if "/test-slot/" in k] == [_GIB]
    assert adm.measured_class_reserves(replace(limits, class_peak_min_samples=3), tasks,
                                       now=now)[0].test_slot_mem_gib == limits.test_slot_mem_gib
    with slot_pool.acquire(1, kind="pytest", task_id="fixture", wait_s=0):
        _fake_pool(scope, current=2 * _GIB, file_cache=0)
        assert sample() == 2.19
    assert sample() == 2.19


@pytest.mark.parametrize(("mode", "used", "committed", "burst", "incoming", "cpu", "after"), [
    ("workspace-write", 5.6, 20.3, 13.1, 3.00, 0.7, 9.575),
    ("workspace-write", 5.6, 17.501, 10.4, 3.00, 0.7, 9.476),
    ("workspace-write", 9.9, 19.7, 8.5, 3.00, 1.11, 13.575),
    ("read-only", 7.5, 24.3, 13.1, 1.16, 0.7, 11.735),
])
def test_recorded_refusals_keep_cpu_guard_with_idle_slots(
    tmp_path, probe, slot_pool, monkeypatch, mode, used, committed, burst, incoming, cpu, after,
):
    """Idle slot overbooking must not mask a real CPU refusal.

    Anonymized rounded diagnostics, not concurrency evidence. Zero locked slots,
    five warm scopes and the remaining cold reservation are synthetic controls,
    not observed identities.
    """
    now = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    tasks = tmp_path / "tasks"
    pool = _fake_pool(tmp_path / "lu.slice", current=int(used * _GIB), file_cache=0, high=24 * _GIB)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    monkeypatch.setenv(slot_pool.COUNT_ENV, "8")
    _activate_slots(tmp_path, monkeypatch)
    probe["probe"] = replace(_healthy_probe(), load1=cpu * 8)
    for idx in range(5):
        unit = f"warm{idx}"
        _record(tasks, unit, agent="warm", launch_mode="scope", launch_unit=unit,
                provider_started_at=(now - timedelta(minutes=5)).isoformat())
        _fake_pool(pool / "lu-dispatch.slice" / f"{unit}.scope", current=_GIB // 8, file_cache=0)
    _record(tasks, "pending", agent="cold", status="spawning", pid=None, started_at=now.isoformat())
    limits = replace(
        _LIMITS, max_live_write_workers=10, test_slot_mem_gib=3.13, max_load_per_cpu=1,
        worker_mem_reserve_matrix_gib=(
            ("warm:workspace-write", 0.25 + burst / 5),
            ("cold:workspace-write", committed - used - burst - 5 / 8),
            (f"request:{mode}", incoming),
        ),
    )

    def evaluate(use_limits=limits):
        return adm.evaluate(mode, tasks, thresholds=use_limits, now=now, agent="request",
                            pid_alive=lambda _: True, disk_guard=False, record_shadow=False)

    with monkeypatch.context() as legacy:
        legacy.setattr(adm, "probe_test_slots", _burst_slots)
        old_unbounded = evaluate(replace(limits, pool_burst_margin_gib=32.0))
        old_bounded = evaluate()
    assert not old_unbounded.admitted and any("committed memory" in f for f in old_unbounded.failures)
    assert old_unbounded.pool_committed_bytes / _GIB == pytest.approx(committed, abs=1e-8)
    assert old_unbounded.pool_burst_bytes / _GIB == pytest.approx(burst, abs=1e-8)
    assert old_bounded.admitted is (cpu <= 1)
    new = evaluate()
    assert new.pool_admission_limit_bytes == (24 if mode == "read-only" else 20.5) * _GIB
    assert (new.pool_committed_bytes + new.pool.reserve_bytes) / _GIB == pytest.approx(after, abs=1e-8)
    assert new.admitted is (cpu <= 1)
    if cpu > 1:
        assert len(new.failures) == 1 and "per CPU" in new.failures[0]


def test_unreadable_live_slots_do_not_give_a_false_green_route_preflight(tmp_path, probe, slot_pool, monkeypatch):
    """A missing charge for a live extra claim must refuse both preflight and real admission."""
    from lu_machinery.common import admission_memory

    tasks = tmp_path / "tasks"
    pool = _fake_pool(tmp_path / "lu.slice", current=_GIB, file_cache=0)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    monkeypatch.setenv(slot_pool.COUNT_ENV, "8")
    _activate_slots(tmp_path, monkeypatch)
    root = slot_pool._open_pool(os.environ)
    with slot_pool._pool_mutex(root) as owned:
        assert owned
        admission_memory.publish(root, pool, sampled_ns=adm.time.monotonic_ns(), size=8,
                                 charge=_GIB, workers=_GIB, ceiling=20 * _GIB)
    with slot_pool.acquire(3, kind="pytest", wait_s=0):
        (root / admission_memory.NAME).unlink()
        refusal, _ = adm.read_only_routes_admission(tasks, ["codex"], thresholds=_LIMITS)
        assert refusal == "test memory authority unavailable"
        for mode in ("read-only", "workspace-write"):
            assert refusal in adm.evaluate(mode, tasks, thresholds=_LIMITS, disk_guard=False).failures


def test_exact_worker_settlement_unblocks_the_same_aged_fifo_head(tmp_path, probe, slot_pool, monkeypatch):
    """Neither elapsed time nor a different nonce releases cold memory. A real exit and settlement do."""
    import subprocess
    import sys

    from lu_machinery.common import admission_memory
    from lu_machinery.dispatcher import store
    from tests.common.test_test_slots import _start, wait_for_line

    # Keep four slots within the child governor's own memory cap so it reaches the shared pool with all four.
    directory = _fake_pool(tmp_path / "lu.slice", current=2 * _GIB, file_cache=0, high=7 * _GIB)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(directory))
    monkeypatch.setenv(slot_pool.COUNT_ENV, "8")
    _activate_slots(tmp_path, monkeypatch)
    tasks = tmp_path / "tasks"
    monkeypatch.setattr(host_admission, "tasks_dir", lambda: tasks)
    monkeypatch.setattr(store, "tasks_dir", lambda: tasks)
    limits = replace(_LIMITS, test_slot_mem_gib=0.5, write_admission_headroom_gib=1)
    monkeypatch.setattr(adm, "load_thresholds", lambda: limits)
    initial = host_admission.evaluate("workspace-write", agent="codex", sweep=False, disk_guard=False)
    age = 2 * admission_memory.MAX_AGE_NS
    pool = slot_pool.pool_dir()
    with host_admission.reserve("leaving", "workspace-write", initial,
                                agent="codex", disk_guard=lambda: False) as hold:
        process = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
        record = dict(hold, status="running", pid=process.pid)
        store.replace(record, require_existing=True)
    # Advance both readers so even a newly booted host has a valid aged debit.
    now = admission_memory.time.monotonic_ns
    monkeypatch.setattr(admission_memory.time, "monotonic_ns", lambda: now() + age)
    head = _start(tmp_path, "same-head", 4, elapsed_ns=age)
    try:
        assert admission_memory.time.monotonic_ns() - admission_memory.read(pool, 8).published_ns >= age
        # 2 live + 2.5 worker + 4 * 0.5 slots + 1 reader > 7. The worker debit alone makes the difference.
        assert "queue position 1/1" in wait_for_line(head.queued, stop_if=head.out.exists)
        nonce = hold["run_nonce"]
        original = (pool / admission_memory.NAME).read_bytes()
        host_admission.refresh_after_settlement("leaving", nonce)
        assert (pool / admission_memory.NAME).read_bytes() == original
        process.communicate(b"finish\n", timeout=10)
        assert process.returncode == 0
        store.replace(dict(record, status="done", finished_at=store.now()), require_existing=True)
        host_admission.refresh_after_settlement("leaving", "different-run")
        assert (pool / admission_memory.NAME).read_bytes() == original
        assert not head.out.exists()
        host_admission.refresh_after_settlement("leaving", nonce)
        assert wait_for_line(head.out).split()[0] == "4"
        assert admission_memory.read(pool, 8).workers == 0
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
        if not head.out.exists():
            head.process.terminate()
        head.finish()


@pytest.mark.parametrize("layout", ["disabled", "ci", "uncapped", "missing", "lost"])
def test_locked_reserve_honors_standalone_modes_and_refuses_lost_budget(tmp_path, probe, slot_pool, monkeypatch, layout):
    """The final gate must agree with preflight without dropping a previously established debit."""
    from lu_machinery.common import admission_memory
    from lu_machinery.dispatcher import store

    directory = _fake_pool(tmp_path / "lu.slice", current=_GIB, file_cache=0)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(directory))
    monkeypatch.setenv(slot_pool.COUNT_ENV, "8")
    if layout in ("uncapped", "lost"):
        _activate_slots(tmp_path, monkeypatch)
    tasks = tmp_path / "tasks"
    monkeypatch.setattr(host_admission, "tasks_dir", lambda: tasks)
    monkeypatch.setattr(store, "tasks_dir", lambda: tasks)
    if layout == "disabled":
        monkeypatch.setenv(slot_pool.ENABLE_ENV, "off")
    elif layout == "ci":
        monkeypatch.delenv(slot_pool.ENABLE_ENV)
        monkeypatch.setenv("CI", "true")
    elif layout == "uncapped":
        for counter in ("memory.high", "memory.max"):
            (directory / counter).write_text("max")
    elif layout == "missing":
        (directory / "memory.current").unlink()

    def evaluate():
        return host_admission.evaluate("workspace-write", agent="codex", sweep=False,
                                       disk_guard=False, thresholds=_LIMITS)

    initial = evaluate()
    assert initial.admitted
    with host_admission.reserve("first", "workspace-write", initial, agent="codex", disk_guard=lambda: False):
        if layout == "uncapped":
            with slot_pool.acquire(4, kind="pytest", wait_s=0):
                assert slot_pool.status()["slots_in_use"] == 4
        elif layout == "lost":
            (directory / "memory.current").unlink()
            assert not evaluate().admitted
            with (pytest.raises(host_admission.Refused, match="test memory authority unavailable"),
                  host_admission.reserve("second", "workspace-write", initial, agent="codex", disk_guard=lambda: False)):
                pytest.fail("lost counter allowed another launch")
        else:
            assert not admission_memory.published(slot_pool.pool_dir())


@pytest.mark.parametrize("defect", [
    "removed", "writable", "trailing", "symlink", "old-boot", "other-runtime", "other-slice",
    "wrong-pool-size", "replayed-proof", "pre-gate-debit",
])
def test_untrusted_rollout_cannot_discount_or_refresh_over_a_surviving_holder(tmp_path, probe, slot_pool, monkeypatch, defect):
    """Stale numeric state must buy no capacity before, during or after a mixed-version launch."""
    from lu_machinery.common import admission_memory
    from lu_machinery.dispatcher import store

    directory = _fake_pool(tmp_path / "slice", current=_GIB, file_cache=0, high=64 * _GIB)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(directory))
    monkeypatch.setenv(slot_pool.COUNT_ENV, "8")
    proof = _activate_slots(tmp_path, monkeypatch)
    tasks = tmp_path / "tasks"
    monkeypatch.setattr(host_admission, "tasks_dir", lambda: tasks)
    monkeypatch.setattr(store, "tasks_dir", lambda: tasks)
    pool = slot_pool.pool_dir()
    debit = pool / admission_memory.NAME
    inode = debit.stat().st_ino
    # Keep a real extra claim through admission and both settlement paths.
    with slot_pool.acquire(3, kind="pytest", task_id="survivor", wait_s=0):
        prior = proof.read_bytes()
        monkeypatch.setenv("LU_TEST_SLOTS_DRAIN_PROOF", prior.decode().strip())
        monkeypatch.setenv("LU_TEST_SLOTS_ACTIVATED", "1")
        if defect == "removed":
            proof.unlink()
        elif defect == "writable":
            proof.chmod(0o644)
        elif defect in ("trailing", "replayed-proof"):
            proof.rename(tmp_path / "old-proof")
            proof.write_bytes(prior + (b" " if defect == "trailing" else b""))
            proof.chmod(0o444)
        elif defect == "symlink":
            proof.symlink_to(proof.rename(tmp_path / "elsewhere"))
        elif defect == "old-boot":
            old = admission_memory._boot()
            monkeypatch.setattr(admission_memory, "_boot", lambda: old ^ 1)
            monkeypatch.setitem(slot_pool._memory["generation"].__globals__, "_boot", admission_memory._boot)
        elif defect == "other-runtime":
            import shutil

            other = tmp_path / "other" / "common" / "admission_memory.py"
            other.parent.mkdir(parents=True)
            shutil.copyfile(admission_memory.__file__, other)
            monkeypatch.setattr(admission_memory, "__file__", str(other))
            monkeypatch.setitem(slot_pool._memory["generation"].__globals__, "__file__", str(other))
        elif defect == "other-slice":
            directory.rename(tmp_path / "old")
            _fake_pool(directory, current=_GIB, file_cache=0, high=64 * _GIB)
        elif defect == "wrong-pool-size":
            monkeypatch.setenv(slot_pool.COUNT_ENV, "7")
        elif defect == "pre-gate-debit":
            raw = admission_memory.read(pool, 8)._replace(boot=admission_memory._boot())
            debit.write_text(" ".join(map(str, raw)) + "\n")

        with pytest.raises(slot_pool.SlotError, match="wait_timeout"):
            slot_pool.acquire(1, kind="pytest", wait_s=0)
        with pytest.raises(slot_pool.SlotError, match="pool_unavailable"):
            slot_pool.prepare_launcher_pool(os.environ)
        assert adm.probe_test_slots().locked is None
        original = debit.read_bytes()
        foreign = defect == "wrong-pool-size"
        for mode in ("read-only", "workspace-write"):
            decision = host_admission.evaluate(mode, sweep=False, thresholds=_LIMITS, agent="codex", disk_guard=False)
            assert decision.admitted and decision.slot_charge == 0
            if foreign:
                with (pytest.raises(host_admission.Refused, match="transition changed"),
                      host_admission.reserve("new", mode, decision, agent="codex", disk_guard=lambda: False)):
                    pytest.fail("foreign dispatcher touched a live pool")
                assert debit.read_bytes() == original
                continue
            with host_admission.reserve("new", mode, decision, agent="codex", disk_guard=lambda: False):
                assert debit.read_bytes() == b""
                debit.write_bytes(original)
            assert debit.read_bytes() == b"" and debit.stat().st_ino == inode
            debit.write_bytes(original)
        _record(tasks, "settled", status="done")
        host_admission.refresh_after_settlement("settled", "nonce-settled", thresholds=_LIMITS)
        assert debit.read_bytes() == (original if foreign else b"")
        assert len(slot_pool.locked_slots(pool, 8)) == 3
        if foreign:
            with pytest.raises(slot_pool.SlotError, match="pool_unavailable"):
                slot_pool.prepare_launcher_pool(os.environ)
            return
        entries, _ = slot_pool.prepare_launcher_pool(os.environ)
        assert debit in entries and proof not in entries


def test_transition_requires_quiescence_authority_and_first_publication_under_both_locks(tmp_path, slot_pool, monkeypatch):
    """Neither an empty instant, a release hold nor a half-completed transition may activate the pool."""
    import fcntl

    from lu_machinery.common import admission_memory
    from lu_machinery.orchestration import release_pause
    from tests.common.test_test_slots import _proof_path

    directory = _fake_pool(tmp_path / "slice", current=_GIB, file_cache=0, high=64 * _GIB)
    tasks = tmp_path / "tasks"
    monkeypatch.setattr(host_admission, "tasks_dir", lambda: tasks)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(directory))
    monkeypatch.setenv(slot_pool.COUNT_ENV, "8")
    monkeypatch.setattr(adm, "load_thresholds", lambda: _LIMITS)
    pool = slot_pool._open_pool(os.environ)
    proof = _proof_path(tmp_path, monkeypatch)
    transition = host_admission.test_slot_transition
    with pytest.raises(RuntimeError, match="paused"), transition():
        pytest.fail("unpaused")
    paused = [{"pause_id": "release"}]
    monkeypatch.setattr(release_pause, "inspect_active_pauses", lambda root: paused)
    task = _record(tasks, "old", mode="read-only")
    with pytest.raises(RuntimeError, match="drained"), transition():
        pytest.fail("running reader")
    task.unlink()
    with (pool / "slot-007.lock").open("xb") as lock:
        os.fchmod(lock.fileno(), 0o600)
        fcntl.flock(lock, fcntl.LOCK_SH)
        with pytest.raises(RuntimeError, match="drained"), transition():
            pytest.fail("ticketless descendant")
    with pytest.raises(ValueError, match="unverified"), transition():
        pass
    with pytest.raises(RuntimeError, match="paused"), transition() as challenge:
        proof.write_bytes(challenge)
        proof.chmod(0o444)
        paused.clear()
    assert not admission_memory.published(pool)
    paused.append({"pause_id": "release"})
    with pytest.raises(ValueError, match="unverified"), transition():
        pass  # The previous approval cannot finish a different transition.
    proof.unlink()
    real_publish = admission_memory.publish

    def assert_exclusion():
        with pytest.raises(adm.AdmissionLockTimeout), adm.admission_lock(tasks, timeout_s=0):
            pytest.fail("admission reopened")
        with slot_pool._pool_mutex(pool) as owned:
            assert not owned

    def locked_publish(*args, **kwargs):
        assert_exclusion()
        real_publish(*args, **kwargs)

    monkeypatch.setattr(admission_memory, "publish", locked_publish)
    with transition() as challenge:
        assert_exclusion()
        proof.write_bytes(challenge)
        proof.chmod(0o444)
        assert not admission_memory.fits(pool, os.environ, 8, 3)
    assert admission_memory.current(pool, directory, 8).workers == 0
    assert len((pool / admission_memory.NAME).read_bytes().split()) == 12
    with slot_pool.acquire(8, kind="pytest", wait_s=0):
        assert adm.probe_test_slots().locked == 8


def test_identical_governors_share_approval_but_changed_code_cannot_grow(tmp_path, probe, slot_pool, monkeypatch):
    """A second wheel or checkout must not strand the FIFO head just because its inodes differ."""
    import runpy
    import shutil

    directory = _fake_pool(tmp_path / "slice", current=_GIB, file_cache=0, high=64 * _GIB)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(directory))
    monkeypatch.setenv(slot_pool.COUNT_ENV, "8")
    proof = _activate_slots(tmp_path, monkeypatch)
    root = Path(slot_pool.__file__).resolve().parents[1]
    copy = tmp_path / "second"
    for relative in ("common/admission_memory.py", "common/test_slots.py", "common/json_depth.py",
                     "dispatcher/host_admission.py", "orchestration/dispatch_admission.py"):
        (copy / relative).parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(root / relative, copy / relative)
    reader = runpy.run_path(str(copy / "common/test_slots.py"))
    reader["_memory"]["generation"].__globals__["DRAIN_PROOF"] = proof
    assert slot_pool.pool_dir() / slot_pool.MEMORY_FILE in reader["prepare_launcher_pool"](os.environ)[0]
    with reader["acquire"](3, kind="pytest", wait_s=0):
        assert adm.probe_test_slots().locked == 3
    (copy / "dispatcher/host_admission.py").write_text("# other version")
    with pytest.raises(reader["SlotError"], match="wait_timeout"):
        reader["acquire"](3, kind="pytest", wait_s=0)


@pytest.mark.parametrize("redirect", ["store", "count", "both"])
def test_redirected_admission_lock_cannot_replace_the_host_debit(tmp_path, probe, slot_pool, monkeypatch, redirect):
    """Worker environment pointing to an empty task store must not erase the real workers' reserves."""
    from lu_machinery.common import admission_memory
    from lu_machinery.dispatcher import store

    directory = _fake_pool(tmp_path / "slice", current=_GIB, file_cache=0, high=64 * _GIB)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(directory))
    monkeypatch.setenv(slot_pool.COUNT_ENV, "8")
    _activate_slots(tmp_path, monkeypatch)
    path = slot_pool.pool_dir() / admission_memory.NAME
    original = path.read_bytes()
    other = tmp_path / ("tasks" if redirect == "count" else "other-tasks")
    if redirect != "store":
        monkeypatch.setenv(slot_pool.COUNT_ENV, "7")
    monkeypatch.setattr(host_admission, "tasks_dir", lambda: other)
    monkeypatch.setattr(store, "tasks_dir", lambda: other)
    decision = host_admission.evaluate("read-only", sweep=False, thresholds=_LIMITS, agent="codex", disk_guard=False)
    with (pytest.raises(host_admission.Refused, match="transition changed"),
          host_admission.reserve("other", "read-only", decision, agent="codex", disk_guard=lambda: False)):
        pytest.fail("wrong admission lock")
    assert path.read_bytes() == original and not (other / "other.json").exists()
    host_admission.refresh_after_settlement("other", "unused", unused=True, thresholds=_LIMITS)
    assert path.read_bytes() == original
    from lu_machinery.orchestration import release_pause

    _record(other, "settled", status="done")
    monkeypatch.setattr(release_pause, "inspect_active_pauses", lambda root: [{"pause_id": "release"}])
    host_admission.refresh_after_settlement("settled", "nonce-settled", thresholds=_LIMITS)
    assert path.read_bytes() == original


# --- #2960 PR B: p50 booking, warm growth, fail-closed memory PSI gate, and fleet orchestrator cap ---


def _write_proc_memory_psi(proc_root: Path, text: str) -> None:
    pressure_dir = proc_root / "pressure"
    pressure_dir.mkdir(parents=True, exist_ok=True)
    (pressure_dir / "memory").write_text(text, encoding="ascii")


@pytest.mark.parametrize(
    ("mode", "orchestrator"),
    [("read-only", False), ("workspace-write", False), ("danger", False), ("workspace-write", True)],
)
def test_memory_psi_boundaries_equality_admits_excess_refuses_and_force_cannot_override(
    tmp_path, probe, monkeypatch, mode, orchestrator
):
    """Defect class: memory PSI gate mis-evaluates 20/15 boundaries, skips modes, latches across reads, or allows --force-admission (#2960)."""
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    proc_root = tmp_path / "proc"
    monkeypatch.setattr(adm, "PROC_ROOT", proc_root)
    monkeypatch.setattr(host_admission, "tasks_dir", lambda: tasks)
    monkeypatch.setattr(adm, "load_thresholds", lambda: _LIMITS)

    read_calls = 0
    real_read = adm.read_memory_pressure

    def counting_read(root: Path, *, now_mono: float | None = None) -> adm.MemoryPressureSample:
        nonlocal read_calls
        read_calls += 1
        return real_read(root, now_mono=now_mono)

    monkeypatch.setattr(adm, "read_memory_pressure", counting_read)

    # Exact equality on both avg10=20.00 and avg60=15.00 must admit (reading /proc/pressure/memory exactly once).
    _write_proc_memory_psi(
        proc_root,
        "some avg10=20.00 avg60=15.00 avg300=5.00 total=100\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n",
    )
    read_calls = 0
    at_limit = adm.evaluate(mode, tasks, thresholds=_LIMITS, orchestrator=orchestrator)
    assert at_limit.admitted is True, at_limit.failures
    assert at_limit.memory_pressure_refused is False
    assert read_calls == 1

    # avg10=20.01 refuses with retryable memory_pressure_high printing values and limits; --force-admission cannot override.
    _write_proc_memory_psi(
        proc_root,
        "some avg10=20.01 avg60=15.00 avg300=5.00 total=200\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n",
    )
    high_10 = adm.evaluate(mode, tasks, thresholds=_LIMITS, orchestrator=orchestrator)
    assert not high_10.admitted and high_10.memory_pressure_refused is True
    assert high_10.memory_pressure_reason == adm.MEMORY_PRESSURE_HIGH
    assert "memory_pressure_high" in high_10.refusal_line()
    assert "20.01%" in high_10.refusal_line() and "limit 20%" in high_10.refusal_line()
    assert "--force-admission cannot override the memory PSI gate" in high_10.refusal_line()
    assert not host_admission.allows(high_10, "emergency")
    assert high_10.to_record(force_reason="emergency")["forced"] is False
    with pytest.raises(host_admission.Refused) as exc_info:
        host_admission.report(high_10, force_reason="emergency")
    assert exc_info.value.code == 3
    assert exc_info.value.refusal_reason == host_admission.RefusalReason.HOST_CAPACITY
    assert exc_info.value.refusal_reason.retryable is True

    # avg60=15.01 refuses with retryable memory_pressure_high printing values and limits.
    _write_proc_memory_psi(
        proc_root,
        "some avg10=10.00 avg60=15.01 avg300=5.00 total=300\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n",
    )
    high_60 = adm.evaluate(mode, tasks, thresholds=_LIMITS, orchestrator=orchestrator)
    assert not high_60.admitted and high_60.memory_pressure_refused is True
    assert high_60.memory_pressure_reason == adm.MEMORY_PRESSURE_HIGH
    assert "15.01%" in high_60.refusal_line() and "limit 15%" in high_60.refusal_line()

    # No latch or journal continuity: dropping back to 20.00/15.00 immediately admits on the very next read.
    _write_proc_memory_psi(
        proc_root,
        "some avg10=20.00 avg60=15.00 avg300=5.00 total=300\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n",
    )
    recovered = adm.evaluate(mode, tasks, thresholds=_LIMITS, orchestrator=orchestrator)
    assert recovered.admitted is True


@pytest.mark.parametrize(
    ("mode", "orchestrator"),
    [("read-only", False), ("workspace-write", False), ("danger", False), ("workspace-write", True)],
)
@pytest.mark.parametrize(
    "case",
    ["missing", "malformed", "nan", "inf", "out_of_range", "negative_total", "stale"],
)
def test_memory_psi_unknown_or_stale_fails_closed_every_mode_even_under_force(
    tmp_path, probe, monkeypatch, mode, orchestrator, case
):
    """Defect class: missing, malformed, non-finite, or >5s stale memory PSI fails open or permits --force-admission (#2960)."""
    import time

    tasks = tmp_path / "tasks"
    tasks.mkdir()
    proc_root = tmp_path / "proc"
    monkeypatch.setattr(adm, "PROC_ROOT", proc_root)
    if case == "stale":
        stale_sample = adm.MemoryPressureSample(
            avg10=0.0, avg60=0.0, avg300=0.0, total=10, sampled_at=time.monotonic() - 5.05,
        )
        monkeypatch.setattr(adm, "probe_memory_pressure", lambda: stale_sample)
    elif case == "missing":
        pass  # proc_root/pressure/memory absent
    else:
        payloads = {
            "malformed": "not a psi file\n",
            "nan": "some avg10=nan avg60=0.00 avg300=0.00 total=0\n",
            "inf": "some avg10=0.00 avg60=inf avg300=0.00 total=0\n",
            "out_of_range": "some avg10=100.5 avg60=0.00 avg300=0.00 total=0\n",
            "negative_total": "some avg10=0.00 avg60=0.00 avg300=0.00 total=-5\n",
        }
        _write_proc_memory_psi(proc_root, payloads[case])

    decision = adm.evaluate(mode, tasks, thresholds=_LIMITS, orchestrator=orchestrator)
    assert not decision.admitted
    assert decision.memory_pressure_refused is True
    assert decision.memory_pressure_reason == adm.MEMORY_PRESSURE_UNKNOWN
    assert adm.MEMORY_PRESSURE_UNKNOWN in decision.refusal_line()
    assert not host_admission.allows(decision, "forced-override")
    with pytest.raises(host_admission.Refused) as exc_info:
        host_admission.report(decision, force_reason="forced-override")
    assert exc_info.value.code == 3
    assert exc_info.value.refusal_reason == host_admission.RefusalReason.HOST_CAPACITY
    assert exc_info.value.refusal_reason.retryable is True


@pytest.mark.parametrize("mode", ["read-only", "workspace-write"])
def test_admission_retains_slot_sample_basis_even_when_price_matches_configuration(tmp_path, probe, monkeypatch, mode):
    """Defect class: the record loses the per-slot sample count or reports the worker's percentile instead."""
    from lu_machinery.api import runtime_router

    now = datetime(2026, 12, 18, 12, tzinfo=UTC)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    limits = replace(_LIMITS, class_peak_min_samples=2, test_slot_mem_gib=0.25, test_slot_peak_percentile=95)
    pool = _fake_pool(tmp_path / "lu.slice", current=_GIB, file_cache=0, high=24 * _GIB)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    monkeypatch.setattr(adm, "probe_test_slots", _burst_slots)

    def snapshot():
        decision = adm.evaluate(mode, tasks, thresholds=limits, now=now, agent="codex", record_shadow=False)
        assert decision.admitted, decision.failures
        return json.loads(json.dumps(decision.to_record()))

    before = snapshot()
    adm._record_class_peaks(tasks, {"a": ("test-slot", _GIB // 8), "b": ("test-slot", _GIB // 8)},
                            now=now, window_days=7)
    same_price = snapshot()
    adm._record_class_peaks(tasks, {"c": ("test-slot", _GIB)}, now=now, window_days=7)
    measured = snapshot()
    assert before["test_slot_mem_basis"] == "configured"
    assert same_price["test_slot_mem_gib"] == before["test_slot_mem_gib"] == 0.25
    assert same_price["test_slot_mem_basis"] == "measured p95 of 2 runs in 7 d"
    assert measured["test_slot_mem_gib"] == 1.25
    assert measured["test_slot_mem_basis"] == "measured p95 of 3 runs in 7 d"
    assert measured["worker_mem_reserve_basis"] == "configured"
    monkeypatch.setattr(adm, "probe_test_slots", lambda: replace(_burst_slots(), locked=1, held_charge=2 * _GIB))
    held = snapshot()
    assert held["test_slot_mem_charge_bytes"] == 2 * _GIB
    assert held["test_slot_mem_gib"] == measured["test_slot_mem_gib"]
    legacy = {key: value for key, value in measured.items() if not key.startswith("test_slot_mem_")}
    row = runtime_router._routing_admission({"admission": legacy}, write=mode == "workspace-write", refusal=None)
    assert row["state"] == "admitted"


def test_worker_percentile_split_leaves_test_slot_price_at_p95_and_switches_at_20_samples(tmp_path):
    """Defect class: lowering worker booking percentile weakens test-slot p95 pricing or switches before 20 samples (#2960)."""
    now = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    base = adm.config_defaults()
    # 19 worker samples: stays on configured matrix (2.5 GiB).
    worker_samples_19 = {f"w-{i}": ("codex:workspace-write", int((0.4 if i < 15 else 2.0) * _GIB)) for i in range(19)}
    # 20 test-slot samples: 18 at 0.2 GiB, 2 at 1.6 GiB -> p95 (19th) is 1.6 GiB -> ceil(1.6 * 1.25) = 2.0 GiB; p50 would be 0.25 GiB.
    slot_samples_20 = {f"s-{i}": ("test-slot", int((0.2 if i < 18 else 1.6) * _GIB)) for i in range(20)}
    adm._record_class_peaks(tasks, {**worker_samples_19, **slot_samples_20}, now=now, window_days=7)

    below_20, basis_19 = adm.measured_class_reserves(base, tasks, now=now)
    assert below_20.reserve_matrix_map()["codex:workspace-write"] == 2.5
    assert "codex:workspace-write" not in basis_19
    assert below_20.test_slot_mem_gib == 2.0  # test-slot uses p95

    # Add 20th worker sample (2.0 GiB): now 15 at 0.4 GiB and 5 at 2.0 GiB -> p50 (10th) is 0.4 GiB -> 0.5 GiB reserve.
    adm._record_class_peaks(tasks, {"w-19": ("codex:workspace-write", int(2.0 * _GIB))}, now=now, window_days=7)
    at_20, basis_20 = adm.measured_class_reserves(base, tasks, now=now)
    assert at_20.reserve_matrix_map()["codex:workspace-write"] == 0.5
    assert basis_20["codex:workspace-write"] == "measured p50 of 20 runs in 7 d"
    assert at_20.test_slot_mem_gib == 2.0  # still p95

    # Changing worker_class_peak_percentile to 95 raises worker booking to 2.5 GiB, and changing it to 25 leaves test_slot_mem_gib at 2.0 GiB.
    p95_workers, _ = adm.measured_class_reserves(replace(base, worker_class_peak_percentile=95.0), tasks, now=now)
    p25_workers, _ = adm.measured_class_reserves(replace(base, worker_class_peak_percentile=25.0), tasks, now=now)
    assert p95_workers.reserve_matrix_map()["codex:workspace-write"] == 2.5
    assert p25_workers.reserve_matrix_map()["codex:workspace-write"] == 0.5
    assert p95_workers.test_slot_mem_gib == p25_workers.test_slot_mem_gib == 2.0


def test_warm_worker_above_p50_grows_reserve_up_to_memory_max_cap(tmp_path):
    """Defect class: warm worker reserve stays capped at initial p50 reserve or exceeds its MemoryMax cap (#2960)."""
    now = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    pool = _fake_pool(tmp_path / "lu.slice", current=4 * _GIB, file_cache=0, high=24 * _GIB)
    unit = "warm-grow"
    _fake_pool(pool / "lu-dispatch.slice" / f"{unit}.scope", current=int(1.2 * _GIB), file_cache=0)
    old_ts = (now - timedelta(minutes=5)).isoformat()
    state = {
        "task_id": "warm-grow",
        "run_nonce": "nonce-grow",
        "agent": "codex",
        "mode": "workspace-write",
        "status": "running",
        "launch_mode": "scope",
        "launch_unit": unit,
        "started_at": old_ts,
        "provider_started_at": old_ts,
    }
    limits = replace(
        adm.config_defaults(),
        worker_mem_reserve_matrix_gib=(("codex:workspace-write", 0.5),),
    )

    # Recent peak 2.0 GiB > initial 0.5 GiB: warm reserve grows to ceil(2.0 * 1.25) = 2.5 GiB, pending = 2.5 - 1.2 = 1.3 GiB.
    grown = adm.account_live_worker(
        state,
        limits,
        pool,
        now=now,
        measured=int(1.2 * _GIB),
        measured_provided=True,
        hwm_by_key={"warm-grow:nonce-grow": int(2.0 * _GIB)},
        burst_accounting=True,
    )
    assert grown.initial_reserve_bytes == int(0.5 * _GIB)
    assert grown.effective_reserve_bytes == math.ceil(int(2.0 * _GIB) * 1.25)
    assert grown.pending_bytes == grown.effective_reserve_bytes - int(1.2 * _GIB)
    assert grown.decayed is False and grown.burst_released_bytes == 0

    # Peak 9.0 GiB * 1.25 = 11.25 GiB exceeds workspace-write MemoryMax cap (8 GiB) -> bounded at 8 GiB.
    capped = adm.account_live_worker(
        state,
        limits,
        pool,
        now=now,
        measured=int(6.0 * _GIB),
        measured_provided=True,
        hwm_by_key={"warm-grow:nonce-grow": int(9.0 * _GIB)},
        burst_accounting=True,
    )
    assert capped.effective_reserve_bytes == 8 * _GIB
    assert capped.pending_bytes == 2 * _GIB

    # Explicit worker_memory_cap_bytes on the live task record bounds warm growth even tighter.
    explicit_cap = adm.account_live_worker(
        {**state, "worker_memory_cap_bytes": 6 * _GIB},
        limits,
        pool,
        now=now,
        measured=int(5.0 * _GIB),
        measured_provided=True,
        hwm_by_key={"warm-grow:nonce-grow": int(6.0 * _GIB)},
        burst_accounting=True,
    )
    assert explicit_cap.effective_reserve_bytes == 6 * _GIB
    assert explicit_cap.pending_bytes == 1 * _GIB


def test_admission_memory_fits_gains_extra_slot_headroom_under_p50_worker_reserves(tmp_path, probe, slot_pool, monkeypatch):
    """Defect class: lower p50 worker reserves fail to free extra test-slot headroom in admission_memory.fits() (#2960)."""
    from lu_machinery.common import admission_memory

    now = datetime.now(UTC)
    directory = _fake_pool(tmp_path / "slice", current=10 * _GIB, file_cache=0, high=24 * _GIB)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(directory))
    monkeypatch.setenv(slot_pool.COUNT_ENV, "8")
    base = replace(adm.config_defaults(), test_slot_mem_gib=2.0, write_admission_headroom_gib=3.5)
    _activate_slots(tmp_path, monkeypatch, limits=base)
    tasks = tmp_path / "tasks"
    monkeypatch.setattr(host_admission, "tasks_dir", lambda: tasks)
    pool = slot_pool.pool_dir()

    # 20 samples: 15 at 0.4 GiB, 5 at 4.0 GiB -> p50 reserve is 0.5 GiB, p95 reserve is 5.0 GiB.
    samples = {f"w-{i}": ("codex:workspace-write", int((0.4 if i < 15 else 4.0) * _GIB)) for i in range(20)}
    adm._record_class_peaks(tasks, samples, now=now, window_days=7)

    # Under p95 worker booking: 10 GiB used + 5.0 GiB incoming worker + 3*2.0 GiB slots + 3.5 GiB headroom = 24.5 > 24 GiB -> fits(3) False.
    p95_limits = replace(base, worker_class_peak_percentile=95.0)
    d_p95 = host_admission.evaluate("workspace-write", sweep=False, thresholds=p95_limits, agent="codex", disk_guard=False)
    host_admission._publish_capacity(pool, d_p95, time.monotonic_ns(), incoming=True)
    assert not admission_memory.fits(pool, os.environ, 8, 3)

    # Under p50 worker booking: 10 GiB used + 0.5 GiB incoming worker + 3*2.0 GiB slots + 3.5 GiB headroom = 20.0 <= 24 GiB -> fits(3) and fits(5) True!
    d_p50 = host_admission.evaluate("workspace-write", sweep=False, thresholds=base, agent="codex", disk_guard=False)
    host_admission._publish_capacity(pool, d_p50, time.monotonic_ns(), incoming=True)
    assert admission_memory.fits(pool, os.environ, 8, 3)
    assert admission_memory.fits(pool, os.environ, 8, 5)
    assert not admission_memory.fits(pool, os.environ, 8, 6)


def test_two_concurrent_starts_at_limit_admit_exactly_one(tmp_path, probe, monkeypatch):
    """Defect class: concurrent dispatch admission at a 1-slot limit admits both starters (#2960)."""
    import threading

    tasks = tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setattr(host_admission, "tasks_dir", lambda: tasks)
    monkeypatch.setattr(host_admission.store, "tasks_dir", lambda: tasks)
    limits = replace(_LIMITS, max_live_write_workers=1)
    decision = host_admission.evaluate("workspace-write", sweep=False, thresholds=limits, disk_guard=False, agent="codex")
    assert decision.admitted

    barrier = threading.Barrier(2)
    admitted: list[str] = []
    refused: list[str] = []
    lock = threading.Lock()
    hold_entered = threading.Event()
    loser_refused = threading.Event()
    release_winner = threading.Event()

    def attempt(task_id: str) -> None:
        barrier.wait(timeout=5)
        try:
            with host_admission.reserve(
                task_id, "workspace-write", decision, agent="codex", disk_guard=lambda: False,
            ):
                with lock:
                    admitted.append(task_id)
                hold_entered.set()
                release_winner.wait(timeout=5)
        except host_admission.Refused:
            with lock:
                refused.append(task_id)
            loser_refused.set()

    t1 = threading.Thread(target=attempt, args=("race-a",))
    t2 = threading.Thread(target=attempt, args=("race-b",))
    t1.start()
    t2.start()
    assert hold_entered.wait(timeout=5)
    assert loser_refused.wait(timeout=5)
    release_winner.set()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert len(admitted) == 1 and len(refused) == 1


def test_placed_orchestrator_turns_count_toward_fleet_cap_before_placed_early_return(tmp_path, probe):
    """Defect class: placed orchestrator turns bypass max_live_orchestrators or drop off when main PID is gone (#2960)."""
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    limits = replace(_LIMITS, max_live_orchestrators=2)

    # 1) Active placed orchestrator record with dead main PID (and another with pid=None) both count toward fleet cap.
    _record(
        tasks, "turn-peer-deadpid", pid=999991, status="running", mode="workspace-write",
        orchestrator={"stream": "epic:1"}, placement={"server": "peer"},
    )
    _record(
        tasks, "turn-peer-nopid", pid=None, status="running", mode="workspace-write",
        orchestrator={"stream": "epic:2"}, placement={"server": "peer"},
    )

    placed_refused = adm.evaluate(
        "workspace-write", tasks, pid_alive=lambda _pid: False, thresholds=limits, orchestrator=True, placed=True,
    )
    assert not placed_refused.admitted
    assert placed_refused.orchestrator_cap_refused is True
    assert len(placed_refused.live_orchestrator_ids) == 2
    assert "live orchestrator turns 2/2 reached the cap" in placed_refused.refusal_line()
    assert not host_admission.allows(placed_refused, "override")

    local_refused = adm.evaluate(
        "workspace-write", tasks, pid_alive=lambda _pid: False, thresholds=limits, orchestrator=True, placed=False,
    )
    assert not local_refused.admitted and local_refused.orchestrator_cap_refused is True

    # 2) Even when the hot task record is terminal or absent, an open placement charge for an orchestrator turn still counts.
    (tasks / "turn-peer-deadpid.json").unlink()
    (tasks / "turn-peer-nopid.json").unlink()
    _record(
        tasks, "turn-terminal-charged", pid=None, status="failed", mode="workspace-write",
        orchestrator={"stream": "epic:3"}, placement={"server": "peer"},
    )
    charges_dir = tasks / "placement" / "placement_charges" / "peer"
    charges_dir.mkdir(parents=True)
    (charges_dir / "turn-terminal-charged.aaaa1111.json").write_text(
        json.dumps({"h": "a" * 24, "task_id": "turn-terminal-charged", "nonce": "aaaa1111"}), encoding="utf-8",
    )
    (charges_dir / "turn-recordless.bbbb2222.json").write_text(
        json.dumps({"h": "b" * 24, "task_id": "turn-recordless", "nonce": "bbbb2222"}), encoding="utf-8",
    )
    # Non-orchestrator open charge must NOT count toward max_live_orchestrators.
    _record(tasks, "regular-worker", pid=None, status="running", mode="workspace-write", placement={"server": "peer"})
    (charges_dir / "regular-worker.cccc3333.json").write_text(
        json.dumps({"h": "c" * 24, "task_id": "regular-worker", "nonce": "cccc3333"}), encoding="utf-8",
    )

    by_charge = adm.evaluate(
        "workspace-write", tasks, pid_alive=lambda _pid: False, thresholds=limits, orchestrator=True, placed=True,
    )
    assert not by_charge.admitted and by_charge.orchestrator_cap_refused is True
    assert set(by_charge.live_orchestrator_ids) == {"turn-terminal-charged", "turn-recordless"}

    # Raising cap to 3 admits the placed orchestrator turn while regular-worker charge is excluded.
    roomy = adm.evaluate(
        "workspace-write", tasks, pid_alive=lambda _pid: False,
        thresholds=replace(limits, max_live_orchestrators=3), orchestrator=True, placed=True,
    )
    assert roomy.admitted is True and len(roomy.live_orchestrator_ids) == 2


def test_existing_cpu_memory_disk_queue_and_account_refusals_remain_active(tmp_path, monkeypatch):
    """Defect class: introducing the memory PSI gate disables existing CPU, MemAvailable, disk, slot-queue, or meter refusals (#2960)."""
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    now = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    healthy_psi = adm.MemoryPressureSample(avg10=1.0, avg60=1.0, avg300=0.0, total=10, sampled_at=time.monotonic())
    monkeypatch.setattr(adm, "probe_memory_pressure", lambda: healthy_psi)

    # CPU load refusal
    monkeypatch.setattr(adm, "probe_host", lambda: adm.HostProbe(64 * _GIB, 16.0, 8, True))
    cpu_ref = adm.evaluate("workspace-write", tasks, thresholds=_LIMITS, disk_guard=False, now=now)
    assert not cpu_ref.admitted and not cpu_ref.memory_pressure_refused and any("load " in f for f in cpu_ref.failures)

    # MemAvailable refusal
    monkeypatch.setattr(adm, "probe_host", lambda: adm.HostProbe(1 * _GIB, 0.5, 8, True))
    mem_ref = adm.evaluate("workspace-write", tasks, thresholds=_LIMITS, disk_guard=False, now=now)
    assert not mem_ref.admitted and any("MemAvailable" in f for f in mem_ref.failures)

    # Disk refusal
    monkeypatch.setattr(adm, "probe_host", lambda: adm.HostProbe(64 * _GIB, 0.5, 8, True))
    monkeypatch.setattr(adm, "probe_disk", lambda: adm.DiskProbe(used_bytes=95 * _GIB, free_bytes=5 * _GIB))
    monkeypatch.setattr(adm, "maybe_alert_disk", lambda *_a, **_k: "epics alert posted")
    disk_ref = adm.evaluate("workspace-write", tasks, thresholds=_LIMITS, disk_guard=True, now=now)
    assert not disk_ref.admitted and disk_ref.disk_refused is True

    # Test-slot queue refusal
    monkeypatch.setattr(adm, "probe_test_slots", lambda: adm.SlotQueueProbe(depth=10, pool_size=4))
    queue_ref = adm.evaluate("workspace-write", tasks, thresholds=_LIMITS, disk_guard=False, now=now)
    assert not queue_ref.admitted and any("test-slot queue" in f for f in queue_ref.failures)

    # Account/meter refusal (exhausted meter)
    monkeypatch.setattr(adm, "probe_test_slots", lambda: adm.SlotQueueProbe(depth=0, pool_size=4))
    budget = {
        "generated_at": now.isoformat(),
        "claude_accounts": {
            "claude:a": {
                "status": "ok",
                "stale": False,
                "age_s": 5.0,
                "weekly": {"left_pct": 0.0},
                "session5h": {"left_pct": 50.0},
            }
        },
    }
    meter_ref = adm.evaluate(
        "workspace-write", tasks, thresholds=_LIMITS, disk_guard=False, now=now,
        meter="claude:a", meter_budget=budget, agent="claude",
    )
    assert not meter_ref.admitted and meter_ref.meter_refused is True


def test_p50_above_median_warm_writers_keep_lock_census_credit_and_legacy_burst_pool(tmp_path, monkeypatch):
    """Defect class: p50 worker booking breaking lock-census test-slot credit or dropping legacy burst pool to zero (#2960)."""
    now = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    settled = (now - timedelta(minutes=10)).isoformat()
    base_limits = replace(
        adm.config_defaults(),
        worker_class_peak_percentile=50.0,
        test_slot_peak_percentile=95.0,
        test_slot_mem_gib=1.0,
    )
    # 20 codex:workspace-write runs: 12 at 1.5 GiB, 8 at 4.0 GiB -> p50 booking 1.88 GiB, p95 burst baseline 5.0 GiB.
    samples = {
        f"run-{i:02d}": ("codex:workspace-write", int((1.5 if i < 12 else 4.0) * _GIB))
        for i in range(20)
    }

    for steady_gib, expected_census_burst_gib in ((1.6, 3.2), (1.4, 3.0)):
        case_dir = tmp_path / f"steady-{steady_gib}"
        tasks = case_dir / "tasks"
        tasks.mkdir(parents=True)
        pool = _fake_pool(case_dir / "lu.slice", current=int(4 * (steady_gib + 1.6) * _GIB), file_cache=0, high=24 * _GIB)
        monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
        adm._record_class_peaks(tasks, samples, now=now, window_days=7)
        calibrated, _basis = adm.measured_class_reserves(base_limits, tasks, now=now)
        assert calibrated.reserve_matrix_map()["codex:workspace-write"] == 1.88
        assert dict(calibrated.worker_burst_baselines)["codex:workspace-write"] == 5 * _GIB
        assert dict(calibrated.burst_credit_ceilings)["codex:workspace-write"] == int(2.5 * _GIB)

        workers: list[dict[str, object]] = []
        claims: dict[str, tuple[int, int]] = {}
        holders: list[dict[str, object]] = []
        for idx in range(4):
            unit = f"w{idx}"
            pid = 5000 + idx
            rec = _record(
                tasks, unit, pid=pid, mode="workspace-write", agent="codex",
                launch_mode="scope", launch_unit=unit, started_at=settled, provider_started_at=settled,
            )
            workers.append(json.loads(rec.read_text(encoding="utf-8")))
            scope = _fake_pool(pool / "lu-dispatch.slice" / f"{unit}.scope", current=int(steady_gib * _GIB), file_cache=0)
            (scope / "cgroup.procs").write_text(f"{pid}\n", encoding="ascii")
            claims[unit] = (pid, 2)
            holders.append({"task_id": unit, "slots": 2})

        # Seed steady HWM outside test bursts and check real-use default (0.0 GiB), 2.5 GiB override, and wide unclipped anchor.
        idle_legacy = adm.summarize_pool_pending(
            workers, calibrated, pool, now=now, tasks_dir=tasks, record_hwm=True,
            slots=adm.SlotQueueProbe(depth=0, pool_size=8, holders=(), holder_task_ids=frozenset()),
        )
        assert idle_legacy.decayed_write_workers == 4
        assert idle_legacy.pending_bytes == 0
        assert idle_legacy.burst_pool_bytes == 0
        idle_bounded = adm.summarize_pool_pending(
            workers, replace(calibrated, pool_burst_margin_gib=2.5), pool, now=now, tasks_dir=tasks,
            record_hwm=False,
            slots=adm.SlotQueueProbe(depth=0, pool_size=8, holders=(), holder_task_ids=frozenset()),
        )
        assert idle_bounded.pending_bytes == int(2.5 * _GIB)
        assert idle_bounded.burst_pool_bytes > 0
        idle_wide = adm.summarize_pool_pending(
            workers, replace(calibrated, pool_burst_margin_gib=16.0), pool, now=now, tasks_dir=tasks,
            record_hwm=False,
            slots=adm.SlotQueueProbe(depth=0, pool_size=8, holders=(), holder_task_ids=frozenset()),
        )
        assert idle_wide.burst_pool_bytes == 8 * _GIB

        # Now each warm writer holds 2 verified test slots with 1.6 GiB of burst memory resident in its scope.
        for idx in range(4):
            _fake_pool(
                pool / "lu-dispatch.slice" / f"w{idx}.scope",
                current=int((steady_gib + 1.6) * _GIB),
                file_cache=0,
            )
        census_slots = adm.SlotQueueProbe(
            depth=0,
            pool_size=8,
            holders=tuple(holders),
            holder_task_ids=frozenset(claims),
            locked=8,
            held_charge=_GIB,
            claims=claims,
        )
        outcome = adm._pool_check(
            calibrated,
            tuple(workers),
            mode="workspace-write",
            agent="claude",
            orchestrator=False,
            now=now,
            tasks_dir=tasks,
            record_hwm=False,
            slots=lambda s=census_slots: s,
            reserve_basis={},
        )
        assert outcome.failure is None
        assert outcome.summary is not None
        assert outcome.summary.decayed_write_workers == 4
        assert abs(outcome.summary.burst_pool_bytes - int(expected_census_burst_gib * _GIB)) <= 8
        assert outcome.summary.pending_bytes == outcome.summary.burst_pool_bytes


def test_1918_utc_over_reservation_regression_admits_under_bounded_burst_and_fails_closed_at_ceiling_or_psi(
    tmp_path, probe, monkeypatch,
):
    """Defect class: stacking N unused worker reserves and a 12.5+ GiB idle burst pool refuses starts at low real memory (#2960)."""
    now = datetime(2026, 12, 18, 19, 18, tzinfo=UTC)
    settled = (now - timedelta(minutes=10)).isoformat()
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    # Reproduce the 19:18 UTC incident: 4.4 GiB measured non-cache in a 24.0 GiB lu.slice (20.5 GiB write ceiling),
    # 3 warm write workers (~0.4 GiB each) with high p95 burst baselines (~4.56 GiB) and 3.13 GiB/slot p95 test-slot
    # pricing that previously stacked 12.5+ GiB of shared test-burst pool (13.1 GiB pending -> 17.5 + 4.56 > 20.5).
    pool = _fake_pool(tmp_path / "lu.slice", current=int(4.4 * _GIB), file_cache=0, high=24 * _GIB)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    probe["probe"] = adm.HostProbe(int(19.0 * _GIB), 2.0, 8, True, load5=1.5)
    healthy_psi = adm.MemoryPressureSample(avg10=0.5, avg60=0.2, avg300=0.1, total=50, sampled_at=time.monotonic())
    monkeypatch.setattr(adm, "probe_memory_pressure", lambda: healthy_psi)

    samples = {
        **{f"w-{i:02d}": ("claude:workspace-write", int((0.5 if i < 12 else 3.64) * _GIB)) for i in range(20)},
        **{f"slot-{i:02d}": ("test-slot", int(2.5 * _GIB)) for i in range(20)},
    }
    adm._record_class_peaks(tasks, samples, now=now, window_days=7)

    for idx in range(3):
        unit = f"warm-w{idx}"
        _record(
            tasks, unit, pid=200 + idx, mode="workspace-write", agent="claude",
            launch_mode="scope", launch_unit=unit, started_at=settled, provider_started_at=settled,
        )
        _fake_pool(pool / "lu-dispatch.slice" / f"{unit}.scope", current=int(0.4 * _GIB), file_cache=0)

    limits = replace(adm.config_defaults(), max_live_write_workers=12)
    monkeypatch.setattr(adm, "probe_test_slots", lambda: _burst_slots())

    # 1) Legacy no-census path (the 19:18 UTC host path): real-use default (pool_burst_margin_gib=0.0) charges
    #    warm workers and the idle shared test-burst pool at measured use (0.0 GiB pending) -> ADMITS.
    admitted = adm.evaluate(
        "workspace-write", tasks, pid_alive=lambda _p: True, thresholds=limits, now=now,
        agent="claude", disk_guard=False,
    )
    assert admitted.admitted, admitted.failures
    assert admitted.pool_pending_bytes == 0
    assert admitted.pool_committed_bytes == int(4.4 * _GIB)
    assert admitted.to_record()["pool_burst_margin_gib"] == 0.0
    assert admitted.to_record()["pool_committed_gib"] == pytest.approx(4.4, abs=0.05)

    # 1b) Explicit DISPATCH_POOL_BURST_MARGIN_GIB=2.5 override restores bounded advance cushion (6.9 GiB committed).
    admitted_buffered = adm.evaluate(
        "workspace-write", tasks, pid_alive=lambda _p: True,
        thresholds=replace(limits, pool_burst_margin_gib=2.5), now=now,
        agent="claude", disk_guard=False, record_shadow=False,
    )
    assert admitted_buffered.admitted, admitted_buffered.failures
    assert admitted_buffered.pool_pending_bytes == int(2.5 * _GIB)
    assert admitted_buffered.to_record()["pool_committed_gib"] == pytest.approx(6.9, abs=0.05)

    # 2) Idle lock-census path (slots.locked == 0 with 3.13 GiB/slot charge): also 0.0 GiB pending -> ADMITS.
    idle_census = adm.SlotQueueProbe(depth=0, pool_size=8, holder_task_ids=frozenset(), locked=0, held_charge=0)
    with monkeypatch.context() as census_ctx:
        census_ctx.setattr(adm, "probe_test_slots", lambda: idle_census)
        admitted_census = adm.evaluate(
            "workspace-write", tasks, pid_alive=lambda _p: True, thresholds=limits, now=now,
            agent="claude", disk_guard=False, record_shadow=False,
        )
    assert admitted_census.admitted, admitted_census.failures
    assert admitted_census.pool_pending_bytes == 0

    # 3) Stacking 10 warm live workers still adds 0.0 GiB advance pending (charged at measured use),
    #    while a freshly started cold worker (< warmup_s) keeps its cold reserve until warm.
    for idx in range(7):
        unit = f"warm-extra-{idx}"
        _record(
            tasks, unit, pid=300 + idx, mode="workspace-write", agent="codex",
            launch_mode="scope", launch_unit=unit, started_at=settled, provider_started_at=settled,
        )
        _fake_pool(pool / "lu-dispatch.slice" / f"{unit}.scope", current=int(0.3 * _GIB), file_cache=0)
    admitted_ten = adm.evaluate(
        "workspace-write", tasks, pid_alive=lambda _p: True, thresholds=limits, now=now,
        agent="codex", disk_guard=False, record_shadow=False,
    )
    assert admitted_ten.admitted, admitted_ten.failures
    assert admitted_ten.pool_pending_bytes == 0

    # 4) Still fails closed when real measured memory + incoming exceeds write ceiling (20.5 GiB),
    #    while read-only reviews still fit in the 3.5 GiB read-only headroom below MemoryHigh (24.0 GiB).
    _fake_pool(pool, current=int(18.1 * _GIB), file_cache=0, high=24 * _GIB)
    refused_writer = adm.evaluate(
        "workspace-write", tasks, pid_alive=lambda _p: True, thresholds=limits, now=now,
        agent="codex", disk_guard=False, record_shadow=False,
    )
    assert not refused_writer.admitted  # 18.1 + 0.0 + 2.5 = 20.6 > 20.5
    assert any("committed memory" in f for f in refused_writer.failures)
    admitted_reader = adm.evaluate(
        "read-only", tasks, pid_alive=lambda _p: True, thresholds=limits, now=now,
        agent="claude", disk_guard=False, record_shadow=False,
    )
    assert admitted_reader.admitted, admitted_reader.failures  # 18.1 + 0.0 + 1.5 = 19.6 <= 24.0

    # 5) Fails closed when real measured memory + incoming exceeds MemoryHigh for read-only.
    _fake_pool(pool, current=int(22.6 * _GIB), file_cache=0, high=24 * _GIB)
    refused_reader = adm.evaluate(
        "read-only", tasks, pid_alive=lambda _p: True, thresholds=limits, now=now,
        agent="claude", disk_guard=False, record_shadow=False,
    )
    assert not refused_reader.admitted  # 22.6 + 0.0 + 1.5 = 24.1 > 24.0

    # 5b) Fails closed at the derived fixed real-free-memory floor (4.0 GiB) even when lu.slice is low and PSI is healthy.
    _fake_pool(pool, current=int(4.4 * _GIB), file_cache=0, high=24 * _GIB)
    probe["probe"] = adm.HostProbe(int(3.9 * _GIB), 2.0, 8, True, load5=1.5)
    below_floor = adm.evaluate(
        "workspace-write", tasks, pid_alive=lambda _p: True, thresholds=limits, now=now,
        agent="claude", disk_guard=False, record_shadow=False,
    )
    assert not below_floor.admitted
    assert any("below the floor of 4 GiB" in f for f in below_floor.failures)
    probe["probe"] = adm.HostProbe(int(19.0 * _GIB), 2.0, 8, True, load5=1.5)

    # 6) Fails closed on high or unknown memory PSI even at 4.4 GiB measured memory (not overridable by --force-admission).
    _fake_pool(pool, current=int(4.4 * _GIB), file_cache=0, high=24 * _GIB)
    for bad_psi, expected_reason in (
        (adm.MemoryPressureSample(avg10=20.01, avg60=5.0, avg300=1.0, total=100, sampled_at=time.monotonic()), adm.MEMORY_PRESSURE_HIGH),
        (adm.MemoryPressureSample(sampled_at=time.monotonic(), error="missing"), adm.MEMORY_PRESSURE_UNKNOWN),
    ):
        with monkeypatch.context() as psi_ctx:
            psi_ctx.setattr(adm, "probe_memory_pressure", lambda s=bad_psi: s)
            psi_ref = adm.evaluate(
                "workspace-write", tasks, pid_alive=lambda _p: True, thresholds=limits, now=now,
                agent="claude", disk_guard=False, record_shadow=False,
            )
        assert not psi_ref.admitted
        assert psi_ref.memory_pressure_refused is True
        assert psi_ref.memory_pressure_reason == expected_reason
        assert not host_admission.allows(psi_ref, "override")


def test_read_only_review_slot_classification_and_turn_child_counting_fail_closed(tmp_path):
    """Defect class: write workers, recon workers, advisory runs, or malformed metadata claim review slots,
    or live review children are miscounted against the general child cap (#2983)."""
    valid_review_records = (
        {"mode": "read-only", "pr": 42},
        {"mode": "read-only", "review_profile": "code"},
        {"mode": "read-only", "review_profile": "infra"},
        {"mode": "read-only", "review_profile": "ukrainian"},
        {"mode": "read-only", "require_review_verdict": True},
        {"mode": "read-only", "review_attempt": {"review_id": "rev-1"}},
        {"mode": "read-only", "review_risk": "critical"},
        {"mode": "read-only", "risk": "high"},
        {"mode": "read-only", "review_author_model": "gpt-6.3-astra"},
        {"mode": "read-only", "review_mode": "cross_family"},
        {
            "mode": "read-only",
            "status": "spawning",
            "pid": None,
            "run_nonce": "hold-nonce-1",
            "admission_hold": adm.new_admission_hold("hold-nonce-1"),
            adm.TURN_CHILD_SLOT_KEY: adm.TURN_CHILD_SLOT_REVIEW,
        },
    )
    for rec in valid_review_records:
        assert adm.is_read_only_review(rec) is True, rec

    fail_closed_non_review_records = (
        # Write-worker and danger smuggling attempts.
        {
            "mode": "workspace-write",
            "pr": 42,
            "review_profile": "code",
            "require_review_verdict": True,
            adm.TURN_CHILD_SLOT_KEY: adm.TURN_CHILD_SLOT_REVIEW,
        },
        {"mode": "danger", "pr": 42, "review_profile": "infra"},
        # Missing, null, or unknown modes.
        {"pr": 42, "review_profile": "code"},
        {"mode": None, "pr": 42},
        {"mode": "unknown", "pr": 42},
        # Ordinary non-review read-only recon/scouting/eval tasks.
        {"mode": "read-only"},
        {"mode": "read-only", "research_role": "recon"},
        {"mode": "read-only", "language_lane": "uk"},
        # Advisory consultation and orchestrator metadata never claim review slots.
        {"mode": "read-only", "pr": 42, "advisory_role": "design"},
        {"mode": "read-only", "pr": 42, adm.ORCHESTRATOR_KEY: {"stream": "epic:1"}},
        # Malformed review fields or non-hold/mismatched-hold slot spoofing.
        {"mode": "read-only", "pr": True},
        {"mode": "read-only", "pr": 0},
        {"mode": "read-only", "pr": -5},
        {"mode": "read-only", "require_review_verdict": "true"},
        {"mode": "read-only", "review_profile": "   "},
        {"mode": "read-only", adm.TURN_CHILD_SLOT_KEY: adm.TURN_CHILD_SLOT_REVIEW},
        {
            "mode": "read-only",
            "status": "spawning",
            "pid": None,
            "run_nonce": "other-nonce",
            "admission_hold": adm.new_admission_hold("hold-nonce-1"),
            adm.TURN_CHILD_SLOT_KEY: adm.TURN_CHILD_SLOT_REVIEW,
        },
    )
    for rec in fail_closed_non_review_records:
        assert adm.is_read_only_review(rec) is False, rec

    tasks = tmp_path / "tasks"
    parent_id = "turn-split-count"
    parent_nonce = "nonce-turn-split-count"
    for idx in range(3):
        _record(
            tasks, f"w-{idx}", mode="workspace-write", status="running",
            parent_task_id=parent_id, parent_run_nonce=parent_nonce, run_nonce=f"wn-{idx}",
        )
    # Ordinary read-only recon worker counts in general bucket, not review bucket.
    _record(
        tasks, "recon-0", mode="read-only", status="running",
        parent_task_id=parent_id, parent_run_nonce=parent_nonce, run_nonce="rn-recon-0",
    )
    # Verified read-only reviews + an active review admission hold count in review bucket.
    _record(
        tasks, "rev-0", mode="read-only", status="running", pr=42, review_profile="code",
        parent_task_id=parent_id, parent_run_nonce=parent_nonce, run_nonce="rn-rev-0",
    )
    _record(
        tasks, "rev-1", mode="read-only", status="running", require_review_verdict=True,
        parent_task_id=parent_id, parent_run_nonce=parent_nonce, run_nonce="rn-rev-1",
    )
    _record(
        tasks, "rev-hold", mode="read-only", status="spawning", pid=None,
        admission_hold=adm.new_admission_hold("rn-rev-hold"),
        turn_child_slot=adm.TURN_CHILD_SLOT_REVIEW,
        parent_task_id=parent_id, parent_run_nonce=parent_nonce, run_nonce="rn-rev-hold",
    )
    # Settled review is excluded.
    _record(
        tasks, "rev-done", mode="read-only", status="done", pr=99,
        parent_task_id=parent_id, parent_run_nonce=parent_nonce, run_nonce="rn-rev-done",
    )

    assert adm.count_turn_children_by_slot(tasks, parent_id, parent_nonce) == (4, 3)
    assert adm.count_turn_children(tasks, parent_id, parent_nonce, review=False) == 4
    assert adm.count_turn_children(tasks, parent_id, parent_nonce, review=True) == 3
    assert adm.count_turn_children(tasks, parent_id, parent_nonce) == 7

    # Unreadable record still fails closed for both review and general slot counts.
    (tasks / "corrupt.json").write_bytes(b'{"task_id": "corrupt", "status": "runn')
    for review_flag in (False, True, None):
        with pytest.raises(ValueError, match="cannot verify turn child count"):
            adm.count_turn_children(tasks, parent_id, parent_nonce, review=review_flag)


def test_a_published_hold_is_announced_before_pacing_can_wait(tmp_path, probe, monkeypatch):
    """Defect class (#3320): a caller whose shell ends while pacing waits never gets the nonce of a record that exists."""
    tasks = tmp_path / "tasks"
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setattr(host_admission, "tasks_dir", lambda: tasks)
    monkeypatch.setattr(host_admission, "_meter_budget", lambda *_a, **_k: (None, None, None))
    seen = []
    monkeypatch.setattr(host_admission, "pace_decision",
                        lambda *_a, **_k: seen.append("pacing") or {"mode": "observe", "admit": True})
    spec = SimpleNamespace(mode="read-only", agent="codex", model="gpt-6.2-sol", claude_account=None, codex_account="sub")
    initial = host_admission.check(spec.mode, dry_run=True, disk_guard=False)
    with host_admission.reserve(
        "announced", spec.mode, initial, agent="codex", disk_guard=lambda: False, spec=spec,
        on_published=lambda hold: seen.append(host_admission.store.read("announced", hold["run_nonce"])["status"]),
    ):
        assert seen == ["spawning", "pacing"]


def test_is_transient_admission_deferral_separates_deferrals_from_hard_refusals():
    """Defect class (#3325 AC-03/AC-05): transient deferrals record as failed or hard controls record as deferred."""
    # Transient deferrals -> True
    for kwargs in (
        {"never_started_reason": "admission_capacity", "refusal_reason": "subscription_capacity",
         "admission": {"limits_hit": ["subscription"], "meter_defer": "cadence", "meter_effective_cap": 8}},
        {"never_started_reason": "admission_capacity", "refusal_reason": "subscription_capacity",
         "admission": {"limits_hit": ["subscription"], "meter_defer": "cap", "meter_effective_cap": 2}},
        {"never_started_reason": "admission_capacity", "refusal_reason": "subscription_capacity",
         "admission": {"limits_hit": ["subscription"], "meter_defer": "ahead_of_line", "meter_effective_cap": 0}},
        {"never_started_reason": "admission_capacity", "refusal_reason": "host_capacity",
         "admission": {"limits_hit": ["load"]}},
        {"never_started_reason": "admission_capacity", "refusal_reason": "subscription_capacity",
         "admission": {"limits_hit": [], "pacing": {"mode": "enforce", "admit": False}}},
        {"never_started_reason": "admission_capacity", "refusal_reason": "admission_lock"},
        {"never_started_reason": "admission_capacity", "detail": "placement_server_ineligible: peer: load_above_aim"},
    ):
        assert adm.is_transient_admission_deferral(**kwargs) is True, kwargs

    # Hard refusals / AC-03 controls -> False
    for kwargs in (
        {"never_started_reason": "admission_capacity", "refusal_reason": "subscription_capacity",
         "admission": {"limits_hit": ["subscription"], "meter_defer": "conserve", "meter_effective_cap": 8}},
        {"never_started_reason": "admission_capacity", "refusal_reason": "subscription_capacity",
         "admission": {"limits_hit": ["subscription"], "meter_defer": "rate_limited", "meter_effective_cap": 8}},
        {"never_started_reason": "admission_capacity", "refusal_reason": "subscription_capacity",
         "admission": {"limits_hit": ["subscription"], "meter_defer": "cadence", "meter_effective_cap": 0}},
        {"never_started_reason": "admission_capacity", "refusal_reason": "disk_pressure",
         "admission": {"limits_hit": ["disk", "load"], "disk_refused": True}},
        {"never_started_reason": "admission_capacity", "refusal_reason": "host_capacity",
         "admission": {"limits_hit": ["release_hold", "subscription"], "meter_defer": "cadence", "meter_effective_cap": 8}},
        {"never_started_reason": "admission_capacity", "refusal_reason": "release_paused",
         "admission": {"limits_hit": ["release_pause", "load"], "release_pause_refused": True}},
        {"never_started_reason": "admission_capacity", "refusal_reason": "host_capacity",
         "admission": {"limits_hit": ["host_reading"]}},
        {"never_started_reason": "admission_capacity", "detail": "placement_server_ineligible: peer: quarantined"},
        {"never_started_reason": "route_eligibility", "admission": {"limits_hit": ["load"]}},
    ):
        assert adm.is_transient_admission_deferral(**kwargs) is False, kwargs

    # Deferred records keep status='failed' so classify_never_started_refusal never contradicts them.
    deferred_rec = {
        "task_id": "d1", "status": "failed", "pid": None,
        "never_started_reason": "admission_capacity", "admission_class": "deferred",
    }
    assert adm.classify_never_started_refusal(deferred_rec) == (True, None)
    assert adm.is_admission_deferred(deferred_rec) is True
    assert adm.is_admission_deferred({**deferred_rec, "pid": 999}) is False
    assert adm.is_admission_deferred({**deferred_rec, "status": "deferred"}) is False


@pytest.mark.parametrize("mode", ["read-only", "workspace-write", "danger"])
def test_start_pressure_uses_exact_worker_share_even_when_outer_pool_binds(tmp_path, probe, monkeypatch, mode):
    """The reservation fits, but net worker use already reaches the start threshold."""
    pool = _fake_pool(tmp_path / "lu.slice", current=75 * _GIB, file_cache=0, high=95 * _GIB)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    inner = pool / "lu-dispatch.slice"

    def start(delta=0, **kwargs):
        _fake_pool(inner, current=74 * _GIB + delta, file_cache=4 * _GIB, high=100 * _GIB)
        return adm.evaluate(mode, tmp_path / "tasks", thresholds=_LIMITS, **kwargs)

    assert start(-1).admitted
    assert start(placed=True).admitted
    decision = start()
    assert not decision.admitted
    assert decision.limits_hit == ("worker_memory_pool",)
    assert decision.psi_shadow["refusal_reason"] == "worker_start_pressure"
    assert not host_admission.allows(decision, "manual retry")
    assert not decision.to_record(force_reason="manual retry")["forced"]
    assert queue._can_wait(host_admission.Refused(decision.refusal_line(), 3, admission_record=decision.to_record()))
    assert not start(1).admitted


def test_start_pressure_reloads_setting_warns_and_preserves_existing_gates(tmp_path, probe, monkeypatch, caplog):
    """Invalid or disabled pressure must neither silently open admission nor discard the older pool refusal."""
    pool = _fake_pool(tmp_path / "lu.slice", current=80 * _GIB, file_cache=0, high=130 * _GIB)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    inner = _fake_pool(pool / "lu-dispatch.slice", current=71 * _GIB, file_cache=0, high=100 * _GIB)
    settings = tmp_path / "dispatch-admission.env"
    env = {"DISPATCH_ADMISSION_ENV_FILE": str(settings)}

    def start(raw):
        settings.write_text(f"DISPATCH_WORKER_START_PERCENT={raw}\n")
        return adm.evaluate("read-only", tmp_path / "tasks", thresholds=adm.load_thresholds(env, include_env_file=True))

    assert start("72").admitted
    assert not start("71").admitted
    for bad in ("", "0", "-1", "101", "NaN", "broken"):
        caplog.clear()
        assert not start(bad).admitted
        assert "DISPATCH_WORKER_START_PERCENT" in caplog.text and "70" in caplog.text
    assert start("off").admitted
    (inner / "memory.current").write_text(str(100 * _GIB))
    assert start("off").limits_hit == ("worker_memory_pool",)
    (inner / "memory.high").write_text("max")
    (inner / "memory.max").write_text(str(120 * _GIB))
    assert start("70").admitted  # No soft limit. Never substitute MemoryMax or the outer group's high.
    (inner / "memory.stat").unlink()
    assert start("70").limits_hit == ("host_reading",)
    (inner / "memory.current").unlink()
    assert start("70").admitted  # Idle worker slice.


def test_concurrent_retries_recheck_start_pressure_under_lock(tmp_path, probe, monkeypatch):
    """Two pending starts must both see a rise after their first check and can retry once the group recovers."""
    from concurrent.futures import ThreadPoolExecutor

    tasks = tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setattr(host_admission, "tasks_dir", lambda: tasks)
    monkeypatch.setattr(host_admission.store, "tasks_dir", lambda: tasks)
    pool = _fake_pool(tmp_path / "lu.slice", current=80 * _GIB, file_cache=0, high=130 * _GIB)
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))
    inner = _fake_pool(pool / "lu-dispatch.slice", current=69 * _GIB, file_cache=0, high=100 * _GIB)
    initial = host_admission.evaluate("workspace-write", sweep=False, thresholds=_LIMITS, disk_guard=False)
    assert initial.admitted
    barrier = threading.Barrier(2, timeout=10)

    def retry(task_id):
        barrier.wait()
        try:
            with host_admission.reserve(task_id, "workspace-write", initial, agent="codex", disk_guard=lambda: False):
                return "admitted"
        except host_admission.Refused as exc:
            return exc

    with ThreadPoolExecutor(2) as workers:
        (inner / "memory.current").write_text(str(70 * _GIB))
        for refusal in workers.map(retry, ("one", "two")):
            assert isinstance(refusal, host_admission.Refused) and queue._can_wait(refusal)
            assert refusal.admission_record["limits_hit"] == ["worker_memory_pool"]
        assert not list(tasks.glob("*.json"))
        (inner / "memory.current").write_text(str(69 * _GIB))
        assert list(workers.map(retry, ("one", "two"))) == ["admitted"] * 2

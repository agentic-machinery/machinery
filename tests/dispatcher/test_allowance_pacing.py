"""Regression cases for atomic allowance admission, using isolated meters and task stores."""

import copy
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest
import yaml

from lu_machinery.api import pool_burn_attribution, subscriptions
from lu_machinery.dispatcher import allowance_pacing as pacing
from lu_machinery.dispatcher import pace_ledger as ledger
from lu_machinery.dispatcher import store
from lu_machinery.dispatcher.types import TaskSpec

START = datetime.now(UTC).replace(microsecond=0) - timedelta(days=1)
POOL = "claude:a"


def iso(seconds):
    return (START + timedelta(seconds=seconds)).isoformat()


def budget(seconds=0, **changes):
    row = dict(status="cool", stale=False, spend_allowed=True, conserve=False, target_reason="reset",
               meter_read_at=iso(seconds), used_pct=20, target_at=iso(36000), weekly_resets_at=iso(36000),
               session={"used_pct": 20, "resets_at": iso(7200)}, burn_pct_per_hour=1)
    row.update(changes)
    return {"generated_at": iso(seconds), "pools": {POOL: row}}


@pytest.fixture
def config(monkeypatch, tmp_path):
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    result = subscriptions.read_pace_config()
    result["pacing"]["modes"][POOL] = "enforce"
    monkeypatch.setattr(subscriptions, "read_pace_config", lambda: result)
    return result


def spec(root, key="task"):
    return TaskSpec(key, "claude", "sample", None, "workspace-write", root, root / "p", root / "r",
                    claude_account="a", options={"job_kind": "everyday_code", "repo": "machinery"})


def decide(root, seconds=0, *, key="task", reading=None, request=None, preview=False, **hold):
    return pacing.decide(root, request or spec(root, key), dict(run_nonce=key, **hold),
                         reading if reading is not None else budget(seconds),
                         now=START + timedelta(seconds=seconds), preview=preview)


def test_refill_and_burst(config, tmp_path):
    """Cold start, unbounded idle accumulation and preview spending all create false headroom."""
    assert not decide(tmp_path, preview=True)["admit"]
    assert not list(tmp_path.iterdir())
    first = decide(tmp_path)
    assert first["reason"] == "refill" and not first["tracked"]
    assert first["windows"]["weekly"]["tokens"] == 0
    assert first["windows"]["five_hour"]["tokens"] == 0
    config["pacing"]["windows"]["weekly"]["burst"] = 3
    for time in (800, 1600):
        assert decide(tmp_path, time, preview=False, reading=budget(time, session={
            "used_pct": 99, "resets_at": iso(7200)}))["admit"] is False
    result = decide(tmp_path, 2400)
    assert result["windows"]["weekly"]["tokens"] == 3
    assert not result["admit"]  # session just reset under the old anchor
    assert decide(tmp_path, 2800)["admit"]


def test_toctou_double_admission(config, tmp_path):
    """Two simultaneous dispatchers with room for one five-hour debit cannot both launch."""
    decide(tmp_path)
    barrier = Barrier(2)

    def contender(key):
        barrier.wait(timeout=5)
        return decide(tmp_path, 300, key=key)

    with ThreadPoolExecutor(max_workers=2) as racers:
        outcomes = list(racers.map(contender, ["one", "two"]))
    assert sorted(result["admit"] for result in outcomes) == [False, True]
    state = ledger.read(tmp_path).pools[POOL]
    assert len(state.runs) == 1
    assert state.buckets["weekly"].tokens == pytest.approx((100 - 20 - 5 - 1 - 1) * 300 / 36000 - 0.5)
    assert state.buckets["five_hour"].tokens == pytest.approx(78 * 300 / 7200 - 3)


def test_five_hour_window_ignored(config, tmp_path):
    """A full short window must not debit an otherwise affordable weekly window."""
    decide(tmp_path)
    result = decide(tmp_path, 300, reading=budget(300, session={"used_pct": 100, "resets_at": iso(7200)}))
    assert not result["admit"]
    assert result["windows"]["weekly"]["reason"] == "admit"
    state = ledger.read(tmp_path).pools[POOL]
    assert not state.runs and state.buckets["weekly"].tokens == result["windows"]["weekly"]["tokens"]


@pytest.mark.parametrize("changes", [
    {"meter_read_at": iso(-901)}, {"meter_read_at": iso(11)}, {"stale": True}, {"session": None},
    {"used_pct": True}, {"used_pct": float("nan")}, {"status": "unknown"}, {"conserve": True},
    {"session": {"used_pct": 0, "resets_at": iso(-2)}}, {"target_at": iso(36001)},
    {"owner_reserve_pct": "2"}, {"spend_allowed": False}, {"target_reason": "plan_invalid"},
])
def test_stale_telemetry_treated_as_headroom(config, tmp_path, changes):
    """No fallback from a missing, contradictory or stale meter to a previous full bucket."""
    decide(tmp_path)
    result = decide(tmp_path, 10, reading=budget(10, **changes))
    assert not result["admit"] and not result["tracked"]
    assert ledger.read(tmp_path).pools[POOL].buckets == {}


def test_cold_reset_and_stale_recovery(config, tmp_path):
    """Never bank tokens through loss of telemetry, reset movement or an early reset."""
    decide(tmp_path)
    assert decide(tmp_path, 400, reading={})["reason"] == "budget_stale"
    assert not decide(tmp_path, 410)["admit"]
    result = decide(tmp_path, 810, reading=budget(810, used_pct=0))
    assert result["windows"]["weekly"]["tokens"] == 0
    moved = budget(1210, used_pct=1, weekly_resets_at=iso(64000), target_at=iso(64000))
    assert decide(tmp_path, 1210, reading=moved)["windows"]["weekly"]["tokens"] == 0


def test_double_counted_overlap(config, tmp_path):
    """One quota delta split 1:3 must never train two jobs at the entire pool delta."""
    points = [(0.0, 100.0, 100.0), (5.0, 99.0, 100.0), (10.0, 96.0, 100.0)]
    runs = {"a": dict(start=0, end=10, tokens=100), "b": dict(start=0, end=10, tokens=300)}
    assert pool_burn_attribution.attributed_costs(points, runs) == {"a": 1.0, "b": 3.0}
    runs["b"]["end"] = None
    assert not pool_burn_attribution.attributed_costs(points, runs)
    config["pacing"]["modes"][POOL] = "shadow"
    for key, tokens in (("a", 100), ("b", 300)):
        result = decide(tmp_path, key=key)
        assert not result["admit"] and result["tracked"]
        record = dict(task_id=key, run_nonce=key, agent="claude", status="done", finished_at=iso(200),
                      admission={"pacing": result}, usage={"input_tokens": tokens - 1, "output_tokens": 1,
                                                           "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0})
        store._write_atomic(tmp_path / f"{key}.json", record, False)
    now = budget(300, used_pct=24, session={"used_pct": 28, "resets_at": iso(7200)})
    result = decide(tmp_path, 300, reading=now, key="new", preview=True)
    assert result["windows"]["weekly"]["samples"] == 2
    assert result["windows"]["weekly"]["cost"] == 3
    assert result["windows"]["five_hour"]["cost"] == 6
    other = replace(spec(tmp_path), options={"job_kind": "review"})
    assert decide(tmp_path, 300, request=other, reading=now, preview=True)["windows"]["weekly"]["samples"] == 0


def test_leaked_reservation_on_crash(config, tmp_path, monkeypatch):
    """TTL alone never reaps live or unverifiable runs. Proven death or durable settlement does."""
    decide(tmp_path)
    result = decide(tmp_path, 300)
    record = dict(task_id="task", agent="claude", run_nonce="task", status="running", pid=42,
                  admission={"pacing": result})
    (tmp_path / "task.json").write_text(json.dumps(record))
    for moment, live in ((600, True), (900, None), (1200, False)):
        monkeypatch.setattr(ledger, "worker_liveness", lambda _, alive=live: alive)
        outcome = decide(tmp_path, moment, key="probe", reading={})
        assert not outcome["admit"]
        claim = ledger.read(tmp_path).pools[POOL].runs["task"]
        assert (claim.end is None) == (live is not False)
    ledger.settle(tmp_path, record, unused=True)
    assert ledger.read(tmp_path).pools[POOL].runs["task"] == claim


def test_failed_settlement_write_keeps_terminal_result_and_recovers_claim(config, tmp_path, monkeypatch, caplog):
    """A failed ledger replace must neither undo the task result nor strand a live debit forever."""
    decide(tmp_path)
    launch = decide(tmp_path, 300)
    record = dict(task_id="task", run_nonce="task", agent="claude", finished_at=iso(360), status="done",
                  admission={"pacing": launch})

    def fail_write(*_):
        raise OSError("private diagnostic")

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "atomic_write_json", fail_write)
        store._write(tmp_path / "task.json", record)
    assert store.read("task", tasks_root=tmp_path)["status"] == "done"
    assert "pacing settlement deferred (OSError)" in caplog.text and "private diagnostic" not in caplog.text
    assert ledger.read(tmp_path).pools[POOL].runs["task"].end is None
    decide(tmp_path, 601, key="next")
    assert ledger.read(tmp_path).pools[POOL].runs["task"].end == (START + timedelta(seconds=360)).timestamp()


def test_child_reserve_transfer(config, tmp_path):
    """A coordinator pays for an expected child once, with exact parent identity and once-only refunds."""
    decide(tmp_path)
    parent = decide(tmp_path, 650, key="parent", orchestrator={"stream": "example"})
    assert parent["admit"] and parent["windows"]["weekly"]["debit"] == 1
    child = decide(tmp_path, 651, key="child", parent_task_id="parent", parent_run_nonce="parent")
    assert child["admit"] and child["windows"]["weekly"]["debit"] == 0
    assert not decide(tmp_path, 652, key="third", parent_task_id="parent", parent_run_nonce="parent")["admit"]
    record = dict(task_id="child", run_nonce="child", admission={"pacing": child})
    ledger.settle(tmp_path, record, unused=True)
    after = ledger.read(tmp_path).pools[POOL]
    assert list(after.runs) == ["parent"]
    ledger.settle(tmp_path, record, unused=True)
    assert ledger.read(tmp_path).pools[POOL] == after


def test_priority_and_protected_balance(config, tmp_path):
    """A spare-capacity job cannot spend the curriculum share or the larger protected balance."""
    reading = budget(owner_reserve_pct=15, cto_reserve_pct=20)
    other = decide(tmp_path, reading=reading, preview=True)
    public = decide(tmp_path, request=replace(spec(tmp_path), options={"repo": "public"}), reading=reading, preview=True)
    assert other["windows"]["weekly"]["protected"] == 21
    assert public["windows"]["weekly"]["protected"] == 20


def test_exhaustion_lead(config, tmp_path):
    """Distant projected exhaustion paces consumption, imminent exhaustion requests a handoff."""
    decide(tmp_path)
    assert decide(tmp_path, 400, reading=budget(400, burn_pct_per_hour=30), preview=True)["admit"]
    assert decide(tmp_path, 400, reading=budget(400, burn_pct_per_hour=300))["reason"] == "handoff"


def test_credit_targets(config, tmp_path):
    """A pinned API route spends its own units, never the subscription's or a lower-bound balance."""
    key = "claude:a:api_credit"
    config["pacing"]["modes"][key] = "enforce"
    request = replace(spec(tmp_path), claude_account="kk")
    row = dict(status="cool", meter_read_at=iso(0), target_at=iso(36000), balance=200, unit="USD",
               route={"agent": "claude", "account": "kk"}, spend_lower_bound=False)
    reading = {"generated_at": iso(0), "credit_pools": {key: row}}
    result = decide(tmp_path, reading=reading, request=request)
    assert result["pool"] == key and list(result["windows"]) == ["USD"]
    row["spend_lower_bound"] = True
    assert decide(tmp_path, 600, reading=reading, request=request)["reason"] == "credit_unavailable"


def test_expiring_plan(config, tmp_path):
    """A stale binding or expired override cannot accelerate the dispatch bucket."""
    plan = subscriptions._parse_drain_plan({"window_resets_at": iso(36000), "deadline": iso(12000)}, POOL)
    assert plan
    for now, expected in ((0, "plan"), (13000, "plan_invalid")):
        instant = START + timedelta(seconds=now)
        row = dict(reading=dict(status="fresh", read_at=iso(now)), weekly=dict(status="ok", used_pct=20,
                   resets_at=iso(36000), window_minutes=10080), pace=dict(status="ok", headroom_pct=1,
                   expected_used_pct=21, lasts_to_reset=True))
        verdict = subscriptions.pool_status(row, pool=POOL, plans={POOL: plan}, now=instant)
        assert verdict["target_reason"] == expected
        reading = budget(now, **verdict)
        outcome = decide(tmp_path, now, reading=reading, preview=True)
        if now:
            assert outcome["reason"] == "plan_unavailable"
        else:
            assert outcome["windows"]["weekly"]["target"] == (START + timedelta(seconds=12000)).timestamp()


def test_pinned_dispatch_hold(config, tmp_path):
    """Pins, read-only reviews and retries cannot escape enforcement or switch accounts on a hold."""
    pinned = replace(spec(tmp_path), mode="read-only")
    assert not decide(tmp_path, request=pinned)["admit"]
    assert decide(tmp_path, 300, request=pinned, key="retry")["admit"]
    config["pacing"]["modes"][POOL] = "shadow"
    (tmp_path / ledger.LEDGER).write_text("broken")
    shadow = decide(tmp_path, 301, request=pinned)
    assert shadow["reason"] == "ledger_fault" and shadow["mode"] == "shadow"
    config["pacing"]["modes"][POOL] = "enforce"
    enforced = decide(tmp_path, 302, request=pinned)
    assert enforced["mode"] == "enforce" and not enforced["admit"]


def test_missing_situation_detectors_or_tests_cannot_ship():
    """Reject missing cases, fake test references and typos in switches or responses in CI."""
    doc = yaml.safe_load(subscriptions.PACE_CONFIG_PATH.read_text())
    policy = subscriptions.parse_pace_config(doc)["pacing"]
    rows = policy["situations"]
    assert set(rows) >= set(["P01", "P02", "P03", "P04_near", "P04_distant", "P05", "P06", "P07", "P08", "W09", "W10", "W11", "W12", "S13", "S14", "S15", "S16"])
    assert all(callable(globals().get(row["test"])) for row in rows.values())
    assert set(policy["modes"].values()) == {"shadow"}
    for field in ("owner", "detector", "response", "test"):
        bad = copy.deepcopy(doc)
        del bad["pacing"]["situations"]["P01"][field]
        with pytest.raises(subscriptions.PaceConfigError):
            subscriptions.parse_pace_config(bad)
    doc["pacing"]["modes"][POOL] = "enfroce"
    with pytest.raises(subscriptions.PaceConfigError):
        subscriptions.parse_pace_config(doc)


def test_forced_dispatch_obeys_pacing_and_releases_setup_hold(config, tmp_path, monkeypatch):
    """The actual host reservation must refuse before yield even under force, and leave an auditable retry."""
    from argparse import Namespace
    from types import SimpleNamespace

    from lu_machinery.dispatcher import admission, host_admission
    from lu_machinery.dispatcher.types import StartRefusal

    decision = SimpleNamespace(admitted=True, thresholds=None, meter_telemetry="fresh", meter_effective_cap=2,
                               to_record=lambda **_: {"meter": POOL})
    monkeypatch.setattr(host_admission, "evaluate", lambda *_, **kw: decision)
    monkeypatch.setattr(host_admission, "_meter_budget", lambda *_, **kw: (POOL, None, "unreachable"))
    request = replace(spec(tmp_path), mode="read-only")

    def reserve():
        return host_admission.reserve("task", "read-only", decision, agent="claude", disk_guard=lambda: False,
                                      spec=request, force_reason="test")

    args = Namespace(task_id="task", mode="read-only", dry_run=False, print_advisory_binding=False)
    with pytest.raises(host_admission.Refused) as refused, admission.record_refusal(
            args, "claude", StartRefusal.CAPACITY), reserve():
        pytest.fail("enforced hold reached launch")
    assert refused.value.code == 3 and not store.record_path("task").exists()
    record, = (json.loads(path.read_text()) for path in tmp_path.glob("*.json"))
    assert record["refusal_reason"] == "subscription_capacity"
    assert record["admission"]["pacing"]["reason"] == "budget_stale"
    config["pacing"]["modes"][POOL] = "shadow"
    with reserve() as hold:
        assert hold["admission"]["pacing"]["mode"] == "shadow"
        assert store.read("task")["admission"] == hold["admission"]
    assert not store.record_path("task").exists()


def test_retry_cannot_reuse_first_launch_debit(config, tmp_path):
    """Provider continuations must recheck both windows and retain the original nonce through settlement."""
    decide(tmp_path)
    assert decide(tmp_path, 300)["admit"]
    retry = pacing.decide(tmp_path, spec(tmp_path), {"run_nonce": "task"}, budget(301),
                          now=START + timedelta(seconds=301), retry=True)
    assert not retry["admit"]
    assert not ledger.read(tmp_path).pools[POOL].runs["task"].extra
    retry = pacing.decide(tmp_path, spec(tmp_path), {"run_nonce": "task"}, budget(590),
                          now=START + timedelta(seconds=590), retry=True)
    assert retry["admit"]
    assert ledger.read(tmp_path).pools[POOL].runs["task"].extra == {"weekly": 0.5, "five_hour": 3}


def test_handoff_only_for_live_enforced_run_once(config, tmp_path):
    """Account watch must warn a running job before depletion, without messaging during shadow or repeating."""
    from lu_machinery.fleet import account_watch

    decide(tmp_path)
    assert decide(tmp_path, 300)["admit"]
    config["pacing"]["modes"][POOL] = "shadow"
    sent = []

    def tick(seconds):
        reading = budget(seconds, burn_pct_per_hour=300, in_flight=1)
        return account_watch.tick(
            config=config, budget=reading, now=START + timedelta(seconds=seconds),
            state_dir=tmp_path / "watch", history_path=tmp_path / "empty",
            notify_fn=lambda recipient, text, key: sent.append((recipient, text)) or True,
            dispatch_fn=lambda _: pytest.fail("unexpected standby job"),
        )

    tick(301)
    assert not sent
    config["pacing"]["modes"][POOL] = "enforce"
    tick(302)
    tick(303)
    assert len(sent) == 1 and sent[0][0] == "task" and "handoff" in sent[0][1]


def test_settlement_excess_refunded_once_after_meter_catches_up(config, tmp_path):
    """Terminal rewrites and cached observations must neither lose spend nor mint refunds."""
    decide(tmp_path)
    launch = decide(tmp_path, 300)
    record = dict(task_id="task", run_nonce="task", agent="claude", finished_at=iso(360), status="done",
                  usage=dict(input_tokens=20, cache_read_input_tokens=0, cache_creation_input_tokens=0, output_tokens=5),
                  admission={"pacing": launch})
    ledger.settle(tmp_path, record)
    ledger.settle(tmp_path, record)
    delayed = decide(tmp_path, 380, reading=budget(300), key="probe", preview=True)
    assert delayed["windows"]["weekly"]["outstanding"] == 0.5
    reading = budget(400, used_pct=20.25)
    pacing.observe(tmp_path, reading, START + timedelta(seconds=400), config)
    settled = ledger.read(tmp_path).pools[POOL]
    weekly = settled.buckets["weekly"]
    expected = launch["windows"]["weekly"]["tokens"] - 0.5 + 0.25 + 100 * 72.75 / (36000 - 400)
    assert weekly.tokens == pytest.approx(expected)
    pacing.observe(tmp_path, reading, START + timedelta(seconds=400), config)
    assert ledger.read(tmp_path).pools[POOL].buckets["weekly"] == weekly


def test_spend_down_keeps_five_hour_cap_and_credit_identity(config, tmp_path):
    """Bought credits must not reopen an exhausted short window or bypass a stale plan-credit reading."""
    request = replace(spec(tmp_path), agent="codex", codex_account="sub", claude_account=None)
    config["subscription_pools"]["codex:a"]["spend_down"] = True
    config["pacing"]["modes"]["codex:a:credits"] = "enforce"
    reading = budget(0, spend_down=True, used_pct=100, credit_balance=500,
                     session=dict(used_pct=100, resets_at=iso(7200)))
    reading["pools"]["codex:a"] = reading["pools"].pop(POOL)
    credit = dict(status="cool", balance=500, unit="credits", route={"agent": "codex", "account": "sub"},
                  meter_read_at=iso(0), target_at=iso(72000))
    reading["credit_pools"] = {"codex:a:credits": credit}
    blocked = decide(tmp_path, request=request, reading=reading)
    assert blocked["windows"]["five_hour"]["reason"] == "protected_balance"
    assert blocked["windows"]["credits"]["cost"] == 10 and blocked["mode"] == "enforce"
    credit["meter_read_at"] = iso(-1800)
    assert decide(tmp_path, request=request, reading=reading)["reason"] == "meter_stale"


def test_unattributed_usage_cannot_create_a_second_live_charge(config, tmp_path):
    """Grow a named overrun from historical token cost, never add the same reading twice."""
    config["pacing"]["modes"][POOL] = "shadow"
    first = decide(tmp_path, key="known")
    ledger.settle(tmp_path, dict(task_id="known", run_nonce="known", agent="claude", finished_at=iso(200),
                                usage=dict(input_tokens=99, cache_read_input_tokens=0, cache_creation_input_tokens=0,
                                           output_tokens=1), admission={"pacing": first}))
    assert decide(tmp_path, 300, key="consumer", reading=budget(300, used_pct=21))["tracked"]
    measured = {"reading_state": "known", "consumers": {"top_consumers": [
        {"task": "consumer", "estimated": False, "last_hour_tokens": 400},
        {"task": "private task", "estimated": False, "last_hour_tokens": 900},
    ]}}
    reading = budget(400, used_pct=21, measured_burn=measured)
    pacing.observe(tmp_path, reading, START + timedelta(seconds=400), config)
    outcome = decide(tmp_path, 400, key="probe", reading=reading, preview=True)
    assert outcome["windows"]["weekly"]["outstanding"] == pytest.approx(4)


def test_public_budget_preserves_meter_times_and_owner_reserve(config, tmp_path):
    """The HTTP projection must not strip admission inputs from either subscription or credit rows."""
    from lu_machinery.api import state_router

    renewal = (START + timedelta(days=10)).date().isoformat()
    config["subscription_pools"][POOL]["owner_reserve_pct"] = 10
    row = dict(account="Claude a", plan=dict(status="ok", renews_on=renewal, next_renewal_on=renewal),
               reading=dict(status="fresh", read_at=iso(0)),
               weekly=dict(status="ok", used_pct=20, resets_at=iso(36000), window_minutes=10080),
               session=dict(status="ok", used_pct=20, resets_at=iso(7200)),
               pace=dict(status="ok", headroom_pct=1, expected_used_pct=21, lasts_to_reset=True))
    snapshot = dict(providers=[dict(accounts=[row])], _pace_config=config)
    verdicts = subscriptions.pool_statuses(snapshot, plans={}, now=START, config=config)
    pools = state_router._pool_view(dict(pools=verdicts, subscriptions=snapshot), {}, now=START,
                                   codex_accounts={pool: dict(reset_credits=0) for pool in verdicts})
    credits = subscriptions.credit_pool_statuses(snapshot, config, now=START, tasks=tmp_path)
    served = state_router._public_routing_budget(dict(generated_at=iso(0), pools=pools, credit_pools=credits))
    windows = decide(tmp_path, reading=served)["windows"]
    assert windows["weekly"]["protected"] == 11 and windows["five_hour"]["observed"] == START.timestamp()
    api = replace(spec(tmp_path), claude_account="kk")
    assert decide(tmp_path, reading=served, request=api)["windows"]["USD"]["observed"] == START.timestamp()


def test_superseded_terminal_releases_only_exact_nonce_despite_damaged_neighbor(config, tmp_path):
    """A damaged record must not block settlement from history or release unknown work."""
    config["pacing"]["modes"][POOL] = "shadow"
    decide(tmp_path, key="damaged")
    (tmp_path / "damaged.json").write_text("broken")
    decide(tmp_path, key="old")
    path = tmp_path / "old.json"
    path.write_text(json.dumps(dict(task_id="old", run_nonce="old", status="done", finished_at=iso(100))))
    store.archive_superseded(path)
    path.write_text(json.dumps(dict(task_id="old", run_nonce="other", status="running")))
    assert decide(tmp_path, 301, key="probe")["tracked"]
    runs = ledger.read(tmp_path).pools[POOL].runs
    assert runs["old"].end == (START + timedelta(seconds=100)).timestamp() and runs["damaged"].end is None


@pytest.mark.parametrize("used", [96, 99])
def test_spend_down_cannot_deadlock_at_weekly_floor_or_spend_explicit_reserve(config, tmp_path, used):
    """Spare credits can fund the final stretch, never an explicit reserve or a full short window."""
    request = replace(spec(tmp_path), agent="codex", codex_account="sub", claude_account=None)
    config["pacing"]["modes"]["codex:a"] = "enforce"

    def check(at, **changes):
        reading = budget(at, spend_down=True, used_pct=used, credit_balance=500, **changes)
        reading["pools"]["codex:a"] = reading["pools"].pop(POOL)
        reading["credit_pools"] = {"codex:a:credits": dict(
            status="cool", balance=500, unit="credits", route={"agent": "codex", "account": "sub"},
            meter_read_at=iso(at), target_at=iso(36000))}
        return decide(tmp_path, at, request=request, reading=reading, key=str(at))

    assert check(0)["reason"] == "refill"
    assert check(800)["admit"]
    assert not check(801, cto_reserve_pct=4)["admit"]
    assert not check(802, session=dict(used_pct=100, resets_at=iso(7200)))["admit"]


def test_setup_abort_keeps_recovery_evidence_on_failed_refund(config, tmp_path, monkeypatch):
    """A failed refund must not unlink the only proof the worker never started."""
    from lu_machinery.dispatcher import host_admission

    decide(tmp_path)
    launch = decide(tmp_path, 300)
    hold = dict(task_id="task", run_nonce="task", agent="claude", pid=None, status="spawning",
                admission_hold=dict(run_nonce="task"), admission={"pacing": launch})
    path = tmp_path / "task.json"
    path.write_text(json.dumps(hold))

    def fail_write(*_):
        raise OSError("ledger unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "atomic_write_json", fail_write)
        assert host_admission._discard_unused_hold("task", hold, yielded=True)
    assert path.exists()
    monkeypatch.setattr(ledger.admission, "is_orphaned_admission_hold", lambda record: record == store.read("task"))
    decide(tmp_path, 601, key="next")
    assert "task" not in ledger.read(tmp_path).pools[POOL].runs


def test_prelaunch_hold_replacement_refunds_only_the_original_claim(config, tmp_path):
    """A replaced hold before yield cannot strand a debit or remove another run's record."""
    from lu_machinery.dispatcher import host_admission

    decide(tmp_path)
    hold = dict(task_id="task", run_nonce="task", admission={"pacing": decide(tmp_path, 300)})
    (tmp_path / "task.json").write_text(json.dumps(dict(task_id="task", run_nonce="other", status="running")))
    assert not host_admission._discard_unused_hold("task", hold, yielded=False)
    assert store.read("task")["run_nonce"] == "other"
    assert "task" not in ledger.read(tmp_path).pools[POOL].runs

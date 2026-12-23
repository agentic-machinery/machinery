"""The approved selector acceptance table and the observation-only dispatch hook."""

import contextlib
import copy
import io
import json
import os
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from lu_machinery.dispatcher import cli
from lu_machinery.dispatcher import pool_selector as s
from tests.helpers.product_tree import configured_roots  # noqa: F401

NOW = datetime(2026, 1, 1, tzinfo=UTC)
SOON = NOW + timedelta(hours=1)
LATER = NOW + timedelta(days=1)


def pool(key, *, agent="codex", kind="subscription", **kw):
    return s.Pool(key, agent, kind, key, ("weekly",), authorized=True,
                  binding_verified=True, protects_held=True, **kw)


def meter(left=50, *, end=LATER, age=0, **kw):
    return s.Meter(NOW - timedelta(seconds=age), (s.Window("weekly", left, end),), "ok", **kw)


@pytest.mark.parametrize("case,expected,chosen,rejection", [
    ("unknown", s.Refused, None, "meter_not_checked"),
    ("stale", s.Refused, None, "meter_stale"),
    ("stale_boundary", s.Refused, None, "meter_stale"),
    ("future_observation", s.Refused, None, "meter_stale"),
    ("unknown_window", s.Refused, None, "window_not_checked"),
    ("malformed_window", s.Refused, None, "window_not_checked"),
    ("missing_deadline", s.Refused, None, "deadline_not_checked"),
    ("exhausted", s.Refused, None, "window_exhausted"),
    ("one_window_exhausted", s.Refused, None, "window_exhausted"),
    ("expiry_boundary", s.Selected, "second", "capacity_lapsed"),
    ("held", s.Selected, "second", "held"),
    ("unverified_protection", s.Refused, None, "held_credit_protection_not_checked"),
    ("deterministic_tie", s.Selected, "first", "lower_priority"),
    ("earliest_expiry", s.Selected, "second", "lower_priority"),
    ("claude_drain", s.Selected, "first", "lower_priority"),
    ("claude_99_switch", s.Selected, "second", "claude_99_percent_switch"),
    ("claude_session_relief", s.Selected, "second", "window_exhausted"),
    ("subscription_before_reset", s.Selected, "first", "lower_priority"),
    ("reset_before_api", s.ResetRequired, "second", "window_exhausted"),
    ("headless_api", s.Selected, "second", "headless_requires_api"),
    ("api_overflow", s.Selected, "second", "window_exhausted"),
    ("api_pool_exhausted", s.Refused, None, "pool_exhausted"),
])
def test_selector_acceptance_table(case, expected, chosen, rejection):
    first, second = pool("first"), pool("second")
    meters = {"first": meter(), "second": meter()}
    pools = [first]
    route, task = s.Route("codex", "approved-model"), s.Task()
    active = None
    if case == "unknown":
        meters = {}
    elif case.startswith("stale"):
        meters["first"] = meter(age=720 if case == "stale_boundary" else 721)
    elif case == "future_observation":
        meters["first"] = meter(age=-1)
    elif case == "unknown_window":
        meters["first"] = s.Meter(NOW, (), "ok")
    elif case == "malformed_window":
        meters["first"] = meter(float("nan"))
    elif case == "missing_deadline":
        meters["first"] = meter(end=None)
    elif case == "exhausted":
        meters["first"] = meter(0)
    elif case == "one_window_exhausted":
        meters["first"] = replace(meter(), windows=(*meter().windows, s.Window("session", 0, SOON)))
    elif case == "unverified_protection":
        pools = [replace(first, protects_held=False)]
    elif case == "api_pool_exhausted":
        pools = [pool("first", kind="api", account="synthetic-api")]
        assertion = s.Policy("test-policy", tuple(pools))
        failed = {"status": "failed", "finished_at": (NOW - timedelta(seconds=1)).isoformat(),
                  "agent": "codex", "model": "approved-model", "codex_account": "synthetic-api"}
        for error in ("credit balance is too low", "insufficient_quota", "HTTP 429: billing limit reached"):
            failed["error"] = error
            depleted = s.apply_exhaustion({"first": meter(age=10)}, assertion, [failed], NOW)
            assert depleted["first"].status == "pool_exhausted"
            assert s.apply_exhaustion({"first": meter()}, assertion, [failed], NOW)["first"].status == "ok"
            cleared = replace(assertion, pools=(replace(pools[0], cleared_at=NOW.isoformat()),))
            assert s.apply_exhaustion({"first": meter(age=10)}, cleared, [failed], NOW)["first"].status == "ok"
        assert not s.pool_exhausted("HTTP 429: five-hour window rate limit")
        meters = depleted
    else:
        pools = [first, second]
        if case == "expiry_boundary":
            pools = [replace(first, source="codex:a"), replace(second, source="codex:b")]
            def account_row(left, end):
                return {"codexbar": {"freshness": "fresh", "stale": False, "age_s": 0,
                    "fetched_at": NOW.isoformat(), "windows": {"weekly": {
                        "remaining_pct": left, "resets_at": end.isoformat()}}}}
            budget = {"agents": {"codex": account_row(0, NOW)}, "codex_accounts": {
                "codex:a": account_row(0, NOW), "codex:b": account_row(75, LATER)}}
            sources = s.budget_sources(budget, NOW)
            assert sources["codex"].windows[0].left == 0
            assert sources["codex:b"].windows[0].left == 75
            meters = s.pool_meters(s.Policy("test-policy", tuple(pools)), sources)
        elif case == "held":
            pools[0] = replace(first, held=True)
        elif case == "earliest_expiry":
            meters["second"] = meter(end=SOON)
        elif case.startswith("claude"):
            route = s.Route("claude", "approved-model")
            pools = [pool("first", agent="claude"), pool("second", agent="claude")]
            active = "first"
            meters["first"] = meter(1 if case == "claude_99_switch" else 1.01)
            meters["second"] = meter(end=SOON)
            if case == "claude_session_relief":
                meters["first"] = replace(meter(), windows=(*meter().windows, s.Window("session", 0, SOON)))
        elif case == "subscription_before_reset":
            pools[1] = pool("second", kind="reset")
            meters["second"] = meter(end=SOON)
        elif case == "reset_before_api":
            pools += [pool("third", kind="api")]
            pools[1] = pool("second", kind="reset")
            meters.update(first=meter(0), third=meter(end=SOON))
        elif case in {"headless_api", "api_overflow"}:
            pools[1] = pool("second", kind="api")
            if case == "headless_api":
                task = s.Task(headless=True)
            else:
                meters["first"] = meter(0)
    policy = s.Policy("test-policy", tuple(pools), claude_active_pool=active)
    original = copy.deepcopy((route, task, meters, policy))
    decision = s.choose_pool(route, task, meters, policy, NOW)
    assert type(decision) is expected
    assert getattr(decision, "pool", None) == chosen
    assert rejection in {r.reason for r in decision.rejected}
    # Candidate iteration order never affects either the decision or its explanation.
    assert s.choose_pool(route, task, meters, replace(policy, pools=tuple(reversed(pools))), NOW) == decision
    # The selector mutates no input. Compared by repr, which names every field: a NaN window is
    # unequal to itself, and from 3.13 dataclass equality compares fields without an identity check.
    assert repr((route, task, meters, policy)) == repr(original)


def test_dispatch_records_shadow_without_changing_account(tmp_path, monkeypatch):
    """A different shadow account reaches storage but cannot enter the launch spec."""
    from lu_machinery.dispatcher import store

    record = {"task_id": "shadow-hook", "status": "spawning", "agent": "claude", "model": "approved-model",
              "provider": None, "claude_account": "live-login", "prompt_file": str(tmp_path / "task.prompt")}
    seen = {}
    observed = datetime.now(UTC)
    expiry = (observed + timedelta(days=1)).isoformat()
    policy = s.Policy("hook-test", (
        s.Pool("shadow-account", "claude", "subscription", "claude:synthetic", ("session5h", "weekly"),
               authorized=True, binding_verified=True, protects_held=True),
        s.Pool("api-alternate", "claude", "api", "synthetic:api", ("balance",),
               authorized=True, binding_verified=True),
    ), claude_active_pool="shadow-account")
    budget = {
        "claude_accounts": {"claude:synthetic": {
            "status": "ok", "stale": False, "updated": observed.isoformat(),
            "session5h": {"left_pct": 50, "resets_at": expiry},
            "weekly": {"left_pct": 50, "resets_at": expiry},
        }},
        "api_accounts": {"synthetic": {
            "freshness": "fresh", "stale": False, "fetched_at": observed.isoformat(),
            "account_remaining_usd": 10, "expires_at": (observed + timedelta(hours=1)).isoformat(),
        }},
    }
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    args = cli.build_parser().parse_args(["dispatch", "--agent", "claude", "--model", "approved-model",
        "--task-id", "shadow-hook", "--prompt", "bounded task", "--mode", "read-only", "--worktree"])
    monkeypatch.setattr(cli.admission, "claude_account", lambda *_: {"claude_account": "live-login"})
    monkeypatch.setattr(cli.git, "resolve_repo", lambda *_: (tmp_path, {"key": "public", "github": "test/repo"}))
    monkeypatch.setattr(cli.git, "worktree_plan", lambda *_args, **_kw: (tmp_path, "test-branch", "a" * 40))
    monkeypatch.setattr(cli.git, "create_worktree", lambda *_args, **_kw: None)
    monkeypatch.setattr(cli.worker, "settle_left_worktrees", lambda: None)
    monkeypatch.setattr(cli.host_admission, "precheck", lambda *_args, **_kw: None)
    monkeypatch.setattr(cli.headroom, "check_plan", lambda *_args, **_kw: None)
    monkeypatch.setattr(cli.host_admission, "check_credit", lambda *_: None)
    monkeypatch.setattr(cli.host_admission, "check", lambda *_args, **_kw: None)
    monkeypatch.setattr(cli.host_admission, "reserve", lambda *_args, **_kw: contextlib.nullcontext())
    monkeypatch.setattr(cli.checks, "check_bounded_advisory", lambda *_: {})
    monkeypatch.setattr(cli.checks, "check_advisory_role", lambda *_: {})
    monkeypatch.setattr(cli.checks, "check_private_input", lambda *_: None)
    monkeypatch.setattr(cli.checks, "check_review_family", lambda *_: None)
    monkeypatch.setattr(cli.providers, "read_only_refusal", lambda *_: None)
    monkeypatch.setattr(cli, "child_env", lambda *_: {})
    monkeypatch.setattr(store, "read", lambda *_args, **_kw: None)
    monkeypatch.setattr(store, "record_path", lambda *_: tmp_path / "task.json")
    monkeypatch.setattr(store, "new_record", lambda *_args, **_kw: dict(record, run_nonce="nonce"))
    monkeypatch.setattr(s, "read_policy", lambda: policy)
    monkeypatch.setattr(s, "read_budget", lambda: budget)
    monkeypatch.setattr(store, "list_tasks", lambda *_args, **_kw: [])

    def start(spec, actual, prompt, *_):
        seen.update(spec_account=spec.claude_account)
        store.create(actual, prompt)

    monkeypatch.setattr(cli.worker, "start", start)
    assert cli._dispatch(args) == 0
    saved = json.loads((tmp_path / "task.json").read_text())
    assert seen["spec_account"] == "live-login"
    assert saved["claude_account"] == "live-login"
    assert saved["pool_shadow"]["decision"] == "Selected"
    assert saved["pool_shadow"]["pool"] == "shadow-account"
    assert saved["pool_shadow"]["shadow_only"] is True


def test_shadow_decision_uses_filtered_failure_scan_not_full_task_parse(monkeypatch):
    """Defect class: shadow_decision regresses to parsing every terminal task record instead of filtered failure scanning."""
    from lu_machinery.dispatcher import store

    now = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
    policy = s.Policy(
        "v1",
        (
            s.Pool("claude-api:szb", "claude", "api", "claude:api", ("balance",), True, True, account="szb"),
            s.Pool("claude-sub:a", "claude", "subscription", "claude:a", ("weekly",), True, True, True),
        ),
    )
    meters = {
        "claude-api:szb": s.Meter(datetime(2026, 12, 1, 0, 0, tzinfo=UTC), (s.Window("balance", 50, None, "USD"),), "unconfirmed"),
        "claude-sub:a": s.Meter(now, (s.Window("weekly", 80, now + timedelta(days=2)),), "ok"),
    }
    predicate = s._exhaustion_filter(meters, policy, now)
    assert predicate("failed", "claude", "", "szb", "", "2026-12-08T12:00:00+00:00") is True
    assert predicate("rate_limited", "claude", "", "szb", "", "2026-12-08T12:00:00+00:00") is True
    assert predicate("done", "claude", "", "szb", "", "2026-12-08T12:00:00+00:00") is False
    assert predicate("failed", "claude", "", "a", "", "2026-12-08T12:00:00+00:00") is False
    assert predicate("failed", "agy", "", "", "", "2026-12-08T12:00:00+00:00") is False

    captured: dict = {}

    def fake_list_tasks(*args, **kwargs):
        captured.update(kwargs)
        return []

    monkeypatch.setattr(s, "read_policy", lambda: policy)
    monkeypatch.setattr(s, "read_budget", lambda: {"claude_accounts": {}})
    monkeypatch.setattr(store, "list_tasks", fake_list_tasks)
    s.shadow_decision({"agent": "claude", "model": "claude-sonnet-5-5", "provider": None})
    assert captured.get("include_archive") is True
    assert captured.get("statuses") == frozenset({"failed", "rate_limited"})
    assert callable(captured.get("match_metadata"))


pytestmark = pytest.mark.usefixtures("configured_roots")


def test_dispatch_processes_share_one_budget_answer_for_a_short_time(monkeypatch, tmp_path):
    """Defect class (#3334): each waiting start asks Monitor on every retry, or a shared answer outlives its time."""
    from lu_machinery.dispatcher import git

    state = tmp_path / "state"
    (state / "batch_state").mkdir(parents=True)
    monkeypatch.setenv("LU_STATE_ROOT", str(state))
    asked = []

    def answer(url, timeout):
        asked.append(url)
        return io.BytesIO(json.dumps({"answer": len(asked)}).encode())

    monkeypatch.setattr(s.urllib.request, "urlopen", answer)
    assert [s.shared_budget()["answer"] for _ in range(3)] == [1, 1, 1]
    [shared] = (state / "batch_state").glob("*.json")
    for number, offset in ((2, -s.config.DISPATCH_MIN_METER_LAUNCH_INTERVAL_S - 1), (3, 60)):  # too old, then dated in the future
        os.utime(shared, (time.time() + offset,) * 2)
        assert s.shared_budget() == {"answer": number}
    shared.write_text("{")  # not readable: ask again, never fail
    assert s.shared_budget() == {"answer": 4}
    assert s.read_budget() == {"answer": 5}  # the reservation's own reading ignores the shared one
    assert s.shared_budget() == {"answer": 4}

    # Starts that find no answer together: one asks, the others wait for its answer instead of asking too.
    def another_asked_meanwhile(_lock, _deadline):
        shared.write_text('{"answer": "from the other start"}')
        return True

    shared.unlink()
    with monkeypatch.context() as waiting:
        waiting.setattr(git, "lock_until", another_asked_meanwhile)
        assert s.shared_budget() == {"answer": "from the other start"}
        shared.unlink()
        waiting.setattr(git, "lock_until", lambda _lock, _deadline: False)  # it takes too long: ask
        assert s.shared_budget() == {"answer": 6}

    monkeypatch.setenv("DELEGATE_MONITOR_API", "http://127.0.0.1:1")
    assert s.shared_budget() == {"answer": 7}  # another Monitor has its own answer

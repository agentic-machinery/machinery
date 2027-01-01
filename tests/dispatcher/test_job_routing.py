"""Job-kind routing: the approved table picks the model, pool pace picks among equals (#3103)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from lu_machinery.dispatcher import job_routing, pool_pace, store
from lu_machinery.review.model_catalog import load_model_catalog

NOW = datetime(2026, 12, 20, 18, 42, tzinfo=UTC)
ROUTES = {"claude:a": ("claude", "a"), "claude:b": ("claude", "b"), "codex:a": ("codex", "sub"),
          "codex:b": ("codex", "b-sub"), "agy:gemini": ("agy", "a"), "agy:gemini:b": ("agy", "b")}


def pool(name, deficit, *, reset_hours=50.0, used=50.0, **row):
    """One fresh pool row whose measured burn misses the required burn by ``deficit`` %/h."""
    agent, account = ROUTES[name]
    return {"route": {"agent": agent, "account": account}, "status": "cool", "target_model": "rolling",
            "weekly_resets_at": (NOW + timedelta(hours=reset_hours)).isoformat(), "used_pct": used,
            "required_burn_pct_per_hour": 1.0, "burn_pct_per_hour": 1.0 - deficit,
            "pace_deficit_pct_per_hour": deficit, **row}


def budget(**overrides):
    """Every pool slightly over pace, except the ones a test names (``claude_b=pool(...)``)."""
    pools = {name: pool(name, -0.1) for name in ROUTES}
    pools.update({key.replace("_", ":"): row for key, row in overrides.items()})
    return {"generated_at": NOW.isoformat(), "pools": pools}


@pytest.fixture(autouse=True)
def defaults(monkeypatch):
    from lu_machinery.dispatcher import admission

    monkeypatch.setattr(admission, "default_account", lambda agent: ("sub" if agent == "codex" else "a", "fixture"))


def choose(kind, snapshot, **kwargs):
    return job_routing.choose(kind, job_routing.load_table(), load_model_catalog(), snapshot, now=NOW, **kwargs)


def test_config_layer_refuses_a_job_tier_without_a_route(tmp_path):
    from lu_machinery.config_layer import ConfigOverrideError, load_config

    table = job_routing.load_table()
    table["jobs"]["everyday_code"]["tiers"] = [["unregistered"]]
    path = tmp_path / "job_routing.yaml"
    path.write_text(json.dumps(table))
    with pytest.raises(ConfigOverrideError, match="each model needs a route"):
        load_config(path.name, base_path=path)


def test_model_on_the_pool_behind_pace_beats_an_equal_model_on_an_over_pace_pool():
    """Defect class: a red (unspent) pool's eligible model loses to an over-pace pool's model in the same row."""
    record = choose("everyday_code", budget(claude_b=pool("claude:b", 0.27)))
    assert (record["model"], record["pool"]) == ("claude-opus-5-6", "claude:b")
    record = choose("everyday_code", budget(codex_b=pool("codex:b", 0.27)))
    assert (record["model"], record["pool"]) == ("gpt-6.2-sol", "codex:b")


def test_spend_down_pool_is_compared_by_its_measured_burn():
    """Defect class: a spend-down pool publishes no deficit, reads as 0 and beats every pool ahead of pace."""
    codex_a = pool("codex:a", -0.5, spend_down=True, credit_balance=10.0, pace_deficit_pct_per_hour=None)
    record = choose("everyday_code", budget(codex_a=codex_a, codex_b=pool("codex:b", -0.5)))
    assert record["model"] != "gpt-6.2-sol"


@pytest.mark.parametrize(("winner", "account"), [("claude:b", "kk"), ("codex:a", "api"), ("codex:b", "sub")])
def test_api_credit_cannot_displace_the_best_subscription_account(winner, account):
    snapshot = budget(**{winner.replace(":", "_"): pool(winner, 0.8)})
    agent = ROUTES[winner][0]
    snapshot["credit_pools"] = {f"{agent}:a:api_credit": {
        "route": {"agent": agent, "account": account}, "use": "dispatch", "status": "cool",
        "pace_deficit_pct_per_hour": 1.2,
    }}
    assert choose("everyday_code", snapshot)["pool"] == winner


def test_unknown_balance_and_stale_review_seat_cannot_become_eligible_by_losing_their_rows():
    unknown = pool("codex:a", 0.9, status="unknown", spend_down=True, credit_balance=None, spend_allowed=False)
    stale = pool("claude:a", 0.9, status="unknown", stale=True, spend_allowed=False)
    snapshot = budget(codex_a=unknown, codex_b=pool("codex:b", 0.5), claude_a=stale)
    assert choose("everyday_code", snapshot)["pool"] == "codex:b"
    assert choose("ukrainian_review", snapshot, author_model=NEON)["pool"] == "codex:b"
    snapshot["pools"]["claude:b"] = pool("claude:b", 0.5, status="near_cap")
    snapshot["pools"]["codex:b"] = pool("codex:b", 0.5, status="near_cap")
    assert choose("ukrainian_review", snapshot, author_model=NEON)["reason"] == "no_eligible_model"


def test_unmeasured_default_cannot_borrow_its_siblings_deficit_to_win():
    early = pool("claude:a", 0, burn_pct_per_hour=None, pace_deficit_pct_per_hour=None)
    record = choose("everyday_code", budget(claude_a=early, claude_b=pool("claude:b", 0.5),
                                            codex_b=pool("codex:b", 0.3)))
    assert record["pool"] == "codex:b"
    assert record["candidates"][OPUS]["deficit_pct_per_hour"] is None


def test_pool_limited_model_stays_in_its_job_kinds_until_the_pool_is_back_on_pace():
    """Defect class: a pool-limited model is chosen outside its allowed job kinds, or never returns."""
    table = job_routing.load_table()
    table["pool_limits"] = [{"model": ASTRA, "while": "over_pace", "only": ["ukrainian_writing", "council"]}]
    over = {name.replace(":", "_"): pool(name, -5.0) for name in ROUTES if not name.startswith("codex")}
    assert job_routing.choose("hard_code", table, load_model_catalog(), budget(**over), now=NOW)["model"] != ASTRA
    assert job_routing.choose("ukrainian_writing", table, load_model_catalog(), budget(**over), now=NOW)["model"] == ASTRA
    back = job_routing.choose("hard_code", table, load_model_catalog(), budget(**over, codex_b=pool("codex:b", 0.1)), now=NOW)
    assert (back["model"], back["pool"]) == (ASTRA, "codex:b")


def test_unmeasured_burn_keeps_the_pool_limit():
    """Defect class: a pool with no measured burn reads as on pace and lifts the limit."""
    table = job_routing.load_table()
    table["pool_limits"] = [{"model": ASTRA, "while": "over_pace", "only": ["ukrainian_writing", "council"]}]
    unknown = {f"codex_{label}": pool(f"codex:{label}", 1.0, burn_pct_per_hour=None) for label in ("a", "b")}
    assert job_routing.choose("hard_code", table, load_model_catalog(), budget(**unknown), now=NOW)["model"] != ASTRA


def test_imminent_reset_orders_accounts_but_never_beats_a_larger_deficit_of_another_provider():
    """Defect class: a pool in its last day outranks another provider that is further behind pace."""
    last_day = pool("claude:a", 0.1, reset_hours=3)
    record = choose("everyday_code", budget(claude_a=last_day, codex_b=pool("codex:b", 0.4)))
    assert (record["model"], record["pool"]) == ("gpt-6.2-sol", "codex:b")
    # Within the provider the last-day account still goes first (the existing account choice).
    record = choose("everyday_code", budget(claude_a=last_day, claude_b=pool("claude:b", 0.4)))
    assert (record["model"], record["pool"]) == ("claude-opus-5-6", "claude:a")


def test_each_spend_down_account_is_ranked_by_its_own_measured_burn():
    """Defect class: spend-down reads as deficit 0, hiding that the account is far behind pace."""
    codex_a = pool("codex:a", 0.6, spend_down=True, credit_balance=10.0, pace_deficit_pct_per_hour=None)
    record = choose("everyday_code", budget(codex_a=codex_a, claude_b=pool("claude:b", 0.3)))
    assert record["model"] == "gpt-6.2-sol"
    assert record["candidates"]["gpt-6.2-sol"]["deficit_pct_per_hour"] == pytest.approx(0.6)


SOL, ASTRA, LUNA = "gpt-6.2-sol", "gpt-6.3-astra", "gpt-6-luna"
OPUS, HAIKU = "claude-opus-5-6", "claude-haiku-5-5"
NEON, HELIUM, GROK = "gemini-4-neon", "gemini-helium", "xai-grok5"


def test_unapproved_models_and_dropped_jobs_cannot_hide_behind_a_winning_first_choice():
    """Exercise all 18 rows and each equal model, including fallback tiers and externally chosen seats."""
    rows = {
        "coordinator": [[SOL, OPUS, NEON]], "hard_code": [[ASTRA, OPUS, NEON, GROK]],
        "machinery_security_code": [[ASTRA]], "security_code": [[ASTRA, OPUS, SOL, NEON, GROK]],
        "everyday_code": [[SOL, ASTRA, OPUS, NEON, GROK]], "bounded_code": [[LUNA, "claude-sonnet-5-6", SOL, HAIKU]],
        "fact_gathering": [[HAIKU, LUNA, GROK]], "mechanical": [[HAIKU], [SOL]],
        "ukrainian_writing": [[NEON, ASTRA, SOL], [OPUS]], "ukrainian_review": [[NEON, SOL, OPUS]],
        "advice": [[OPUS, ASTRA, GROK], [SOL]], "council": [[ASTRA, OPUS, NEON, GROK]], "code_review": [],
        "kubedojo_coordinator": [[OPUS]], "kubedojo_writing": [[OPUS, NEON]],
        "kubedojo_hard_writing": [[ASTRA], [OPUS, NEON]], "kubedojo_review": [[SOL, NEON, OPUS]],
        "kubedojo_research": [[OPUS, SOL, GROK]],
    }
    table = job_routing.load_table()
    assert set(table["jobs"]) == set(rows)
    assert set(table["routes"]) == {model for tiers in rows.values() for tier in tiers for model in tier}
    for non_neon in ("advice", "fact_gathering", "mechanical", "bounded_code", "kubedojo_research"):
        assert all(NEON not in tier for tier in table["jobs"][non_neon]["tiers"])
    for kind, tiers in rows.items():
        result = choose(kind, budget(codex_a=pool("codex:a", 0.1)), named_model=ASTRA, author_model=NEON)
        if kind == "code_review":
            assert table["jobs"][kind] == {"via": "reviewer_resolver"}
            assert result["reason"] == "reviewer_resolver" and result["model"] is None
        else:
            assert table["jobs"][kind]["tiers"] == tiers
            assert list(result["candidates"]) == tiers[0]
            assert result["tier"] == 1 and result["model"] in tiers[0] and result["pool"] in ROUTES


@pytest.mark.parametrize("banned", ["grok-4.7", "claude-sonnet-5-5", "gemini-4-hydrogen"])
def test_never_list_wins_even_if_a_bad_row_and_route_both_include_the_model(banned):
    table = job_routing.load_table()
    table["jobs"]["everyday_code"]["tiers"][0].insert(0, banned)
    table["routes"][banned] = table["routes"][OPUS]
    result = job_routing.choose("everyday_code", table, load_model_catalog(), budget(), now=NOW)
    assert result["candidates"][banned]["excluded"] == "not_routable"
    assert result["model"] == SOL


@pytest.mark.parametrize(("kind", "model"), [("everyday_code", SOL), ("machinery_security_code", ASTRA)])
def test_funded_account_wins_even_when_sibling_resets_first_but_exhaustion_releases_it(kind, model):
    a = pool("codex:a", -0.5, spend_down=True, credit_balance=1, pace_deficit_pct_per_hour=None)
    snapshot = budget(codex_a=a, codex_b=pool("codex:b", 0.5, reset_hours=1))
    result = choose(kind, snapshot)
    assert result["candidates"][model]["pool"] == "codex:a"
    assert result["candidates"][model]["account_reason"] == "funded_preference"
    a.update(status="near_cap", credit_balance=0)
    assert choose(kind, snapshot)["pool"] == "codex:b"


def test_unknown_pace_cannot_admit_astra_or_invent_a_security_fallback():
    """Defect class (#3584 R1-F2): missing, stale, malformed, or provider-missing subscription budgets
    synthesize a default account and emit an eligible Astra recommendation instead of failing closed."""
    stale = budget(codex_a=pool("codex:a", 5.0, spend_down=True, credit_balance=1))
    stale["generated_at"] = (NOW - timedelta(hours=1)).isoformat()
    missing_codex = {"generated_at": NOW.isoformat(), "pools": {"claude:a": pool("claude:a", 0.2)}}
    for snapshot in (None, stale, {"generated_at": NOW.isoformat(), "pools": "damaged"}, missing_codex):
        sec = choose("machinery_security_code", snapshot)
        assert (sec["model"], sec["pool"], sec["reason"]) == (None, None, "no_eligible_model")
    for snapshot in (None, stale, {"generated_at": NOW.isoformat(), "pools": "damaged"}):
        hard = choose("hard_code", snapshot)
        assert (hard["model"], hard["pool"], hard["reason"]) == (None, None, "no_eligible_model")


def test_mechanical_keeps_haiku_in_tier_1_and_falls_back_to_sol_only_when_haiku_is_unavailable():
    """Defect class (#3584 R1-F3): a larger Codex deficit displaces eligible Haiku on mechanical jobs."""
    snap = budget(
        claude_a=pool("claude:a", 0.0, used=50.0, reset_hours=100.0, required_burn_pct_per_hour=0.5, burn_pct_per_hour=0.5),
        codex_a=pool("codex:a", 0.4, used=10.0, reset_hours=100.0, required_burn_pct_per_hour=0.9, burn_pct_per_hour=0.5),
    )
    first = choose("mechanical", snap)
    assert (first["model"], first["tier"]) == (HAIKU, 1)
    snap["pools"]["claude:a"]["status"] = "near_cap"
    snap["pools"]["claude:b"]["status"] = "near_cap"
    fallback = choose("mechanical", snap)
    assert (fallback["model"], fallback["tier"]) == (SOL, 2)


def test_measured_ok_peer_outranks_too_fast_model_across_reset_horizons():
    """Defect class (#3584 R1-F4): a too_fast model with a smaller negative hourly deficit beats an ok peer
    on a shorter reset horizon even though both are within their even lines."""
    claude_fast = pool("claude:a", -0.01, used=40.0, reset_hours=100.0,
                       required_burn_pct_per_hour=0.60, burn_pct_per_hour=0.61)
    gemini_ok = pool("agy:gemini", -0.10, used=80.0, reset_hours=10.0,
                     required_burn_pct_per_hour=2.00, burn_pct_per_hour=2.10)
    def near(name):
        return pool(name, 0.0, status="near_cap")
    snap = budget(
        codex_a=near("codex:a"), codex_b=near("codex:b"),
        claude_a=claude_fast, claude_b=near("claude:b"),
        agy_gemini=gemini_ok, agy_gemini_b=near("agy:gemini:b"),
    )
    pick = choose("everyday_code", snap)
    assert (pick["model"], pick["pool"]) == (NEON, "agy:gemini")
    assert pick["candidates"][OPUS]["verdict"] == "too_fast"
    assert pick["candidates"][NEON]["verdict"] == "ok"


def test_review_compares_both_accounts_of_a_seat_and_never_reviews_its_own_family():
    """Defect class: the table compares a review on the default account's pace while its twin is far behind."""
    snapshot = budget(agy_gemini_b=pool("agy:gemini:b", 5), claude_a=pool("claude:a", 0.2))
    review = choose("ukrainian_review", snapshot, author_model=ASTRA)
    assert (review["model"], review["pool"]) == (NEON, "agy:gemini:b")
    assert review["candidates"][NEON]["account_reason"] == "largest_deficit"
    assert choose("ukrainian_review", snapshot, author_model=NEON)["model"] == OPUS
    assert choose("ukrainian_review", snapshot, author_model=HAIKU)["model"] == NEON
    assert choose("ukrainian_review", snapshot)["reason"] == "author_family_unknown"
    assert choose("council", snapshot, named_model=SOL)["reason"] == "no_eligible_model"


def test_single_model_over_line_waits_and_reviews_pass_for_review_to_pool_pace():
    """Defect class (#3584): an over-line single-model job fails no_eligible_model or drops to a weaker model,
    and Ukrainian review cannot use review-reserved agy:gemini:b because for_review=True is omitted."""
    start = (NOW - timedelta(hours=20)).isoformat()
    over_a = pool("codex:a", -0.5, used=60.0, window_started_at=start, reset_hours=148.0)
    over_b = pool("codex:b", -0.4, used=55.0, window_started_at=start, reset_hours=148.0)
    sec = choose("machinery_security_code", budget(codex_a=over_a, codex_b=over_b))
    assert sec["model"] == ASTRA and sec["reason"] == "wait_over_line" and sec["wait_until"] is not None
    # When another equal model in the same tier is within its line, pick it instead of waiting.
    hard = choose("hard_code", budget(codex_a=over_a, codex_b=over_b,
                                      claude_a=pool("claude:a", 0.2, used=10.0, window_started_at=start, reset_hours=148.0)))
    assert hard["model"] == OPUS and hard["reason"] == "furthest_behind_pace"
    # Ukrainian review passes for_review=True so review-reserved agy:gemini:b wins over agy:gemini.
    snap = budget(agy_gemini=pool("agy:gemini", 0.1, reset_hours=120.0),
                  agy_gemini_b=pool("agy:gemini:b", 2.0, reset_hours=60.0, reserved_for_reviews=True))
    rev = choose("ukrainian_review", snap, author_model=OPUS)
    assert (rev["model"], rev["pool"]) == (NEON, "agy:gemini:b")


@pytest.mark.parametrize(("mode", "fields", "kind"), [
    ("workspace-write", {"orchestrator": {"stream": "example"}}, "coordinator"),
    ("workspace-write", {"research_task_family": "bounded_implementation"}, "bounded_code"),
    ("workspace-write", {"repo": "machinery", "owned_paths": ["lu_machinery/dispatcher/cli.py"]}, "machinery_security_code"),
    ("workspace-write", {"research_task_family": "ukrainian-authoring"}, "ukrainian_writing"),
    ("read-only", {"review_profile": "ukrainian"}, "ukrainian_review"),
    ("read-only", {"pr": 42}, "code_review"),
    ("read-only", {"research_task_family": "mechanical_classification"}, "mechanical"),
    ("read-only", {"research_role": "advisory"}, "advice"),
    ("read-only", {"repo": "kube-dojo"}, "kubedojo_research"),
    ("read-only", {}, "fact_gathering"),
])
def test_unlabelled_dispatch_maps_metadata_without_using_the_actual_model(mode, fields, kind):
    record = dict(agent="claude", model="opus", mode=mode, **fields)
    store.observe_job(record, {"kind": None})
    assert record["job_shadow"]["job_kind"] == kind
    assert record["job_shadow"]["source"] == "inferred"


def test_match_uses_canonical_model_and_pool_and_retains_the_original_wire_id():
    now_iso = datetime.now(UTC).isoformat()
    snap = budget(claude_a=pool("claude:a", 0.5))
    snap["generated_at"] = now_iso
    for label in ("a", "b"):
        task = dict(agent="claude", model="opus", claude_account=label, mode="read-only")
        record = job_routing.shadow(task, "advice", snap)
        assert record["actual_model"] == "opus" and record["actual_pool"] == f"claude:{label}"
        assert record["model"] == OPUS and record["match"] is (label == "a")


def test_unknown_label_and_broken_observer_cannot_leak_exception_text_or_change_the_task(monkeypatch):
    task = dict(agent="codex", model=SOL, mode="workspace-write")
    assert job_routing.shadow(task, "unknown", None)["reason"] == "unknown_job_kind"
    assert job_routing.shadow(task, "advice", None)["reason"] == "mode_mismatch"

    def broken():
        raise ValueError("private diagnostic")

    monkeypatch.setattr(job_routing, "load_table", broken)
    task["admission"] = {"pacing": {"pool": "codex:a"}}
    saved = task.copy()
    store.observe_job(task, {"kind": "hard_code"})
    assert "private" not in json.dumps(task)
    fallback = task.pop("job_shadow")
    assert fallback["reason"] == "shadow_unavailable"
    assert (fallback["actual_model"], fallback["actual_pool"]) == (SOL, "codex:a")
    assert task == saved


def test_shadow_cannot_exhaust_the_record_size_budget_or_hide_an_oversized_base(tmp_path, monkeypatch):
    target = tmp_path / "shadow.json"
    base = {"task_id": "shadow", "run_nonce": "nonce", "status": "running", "model": SOL}
    monkeypatch.setenv("LU_TASK_RECORD_MAX_BYTES", "256")
    store.replace(dict(base, job_shadow={"details": "x" * 512}), target)
    assert json.loads(target.read_text()) == base
    store.replace(dict(base, job_shadow={"model": SOL, "candidates": {"detail": "x" * 512}}), target)
    assert json.loads(target.read_text()) == dict(base, job_shadow={"model": SOL})
    with pytest.raises(store.TaskRecordTooLarge):
        store.replace(dict(base, payload="x" * 512, job_shadow={"details": "x" * 512}), target)
    assert json.loads(target.read_text()) == dict(base, job_shadow={"model": SOL})


def test_isolated_observer_cannot_rewrite_the_live_record_or_send_nonfinite_data_to_storage(monkeypatch):
    seen = []

    def broken(task, *args, **kwargs):
        seen.append(task)
        task["model"] = OPUS
        task["owned_paths"] = ()
        return {"reading": float("nan")}

    monkeypatch.setattr(job_routing, "shadow", broken)
    record = dict(model=SOL, owned_paths=["example.py"], options={"model": SOL})
    store.observe_job(record, {"kind": "hard_code"})
    assert len(seen) == 1 and "options" not in seen[0]
    assert record["job_shadow"]["reason"] == "shadow_unavailable"
    assert record["model"] == SOL and record["owned_paths"] == ["example.py"]
    json.dumps(record, allow_nan=False)


def test_an_account_ahead_of_its_line_is_taken_only_when_its_twin_is_too():
    """Defect class: a start waits on an account that is ahead of its line while the twin account has room.

    Account a has used 60% in a quarter of its week and idles now, so it has the larger deficit.
    """
    now = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
    start = now - timedelta(hours=42)

    def pool(account, used, deficit):
        return {"route": {"agent": "claude", "account": account}, "status": "cool", "target_model": "fixed_anchor",
                "used_pct": used, "window_started_at": start.isoformat(), "target_reason": "reset",
                "weekly_resets_at": (start + timedelta(hours=168)).isoformat(), "pace_deficit_pct_per_hour": deficit}

    def choose(used_b):
        return pool_pace.choose("claude", "a", {"generated_at": now.isoformat(), "pools": {
            "claude:a": pool("a", 60.0, 0.9), "claude:b": pool("b", used_b, 0.4)}}, lambda _label: None, now=now)

    record = choose(20.0)
    assert record["chosen"] == "b"
    assert record["candidates"]["a"]["starts_at"] and record["candidates"]["b"]["starts_at"] is None
    assert "ahead of its line until" in pool_pace.summary(record)
    assert choose(50.0)["chosen"] == "a"  # both are ahead: the pace decides as before

"""Job-kind routing: the approved table picks the model, pool pace picks among equals (#3103)."""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta

import pytest

from lu_machinery.dispatcher import cli, job_routing
from lu_machinery.review.model_catalog import ModelCatalogError, load_model_catalog, validate_job_routing

NOW = datetime(2026, 12, 20, 18, 42, tzinfo=UTC)
ROUTES = {"claude:a": ("claude", "a"), "claude:b": ("claude", "b"), "codex:a": ("codex", "sub"),
          "codex:b": ("codex", "b-sub"), "agy:gemini": ("agy", "a"), "agy:gemini:b": ("agy", "b")}


def pool(name, deficit, *, reset_hours=100.0, used=50.0, **row):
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


def choose(kind, snapshot, *, author_model=None, refusal=lambda agent, model, account: None):
    return job_routing.choose(kind, load_model_catalog(), snapshot, author_model=author_model, refusal=refusal,
                              default_account=lambda agent: {"claude": "a", "codex": "sub", "agy": "a"}[agent], now=NOW)


def test_model_on_the_pool_behind_pace_beats_an_equal_model_on_an_over_pace_pool():
    """Defect class: a red (unspent) pool's eligible model loses to an over-pace pool's model in the same row."""
    record = choose("everyday_code", budget(claude_b=pool("claude:b", 0.27)))
    assert (record["model"], record["account"]) == ("claude-opus-5-5", "b")
    record = choose("everyday_code", budget(codex_b=pool("codex:b", 0.27)))
    assert (record["model"], record["account"]) == ("gpt-6.2-sol", "b-sub")


def test_spend_down_pool_is_compared_by_its_measured_burn():
    """Defect class: a spend-down pool publishes no deficit, reads as 0 and beats every pool ahead of pace."""
    codex_a = pool("codex:a", -0.5, spend_down=True, credit_balance=10.0, pace_deficit_pct_per_hour=None)
    record = choose("everyday_code", budget(codex_a=codex_a, codex_b=pool("codex:b", -0.5)))
    assert record["model"] != "gpt-6.2-sol"


@pytest.mark.parametrize("model", ["claude-sonnet-5-5", "grok-4.7", "gemini-4-hydrogen"])
def test_a_row_holding_a_never_list_model_is_refused(model):
    """Defect class: a never-list model is selected because a row lists it."""
    catalog = copy.deepcopy(load_model_catalog())
    assert model in catalog["job_routing"]["never"]
    catalog["job_routing"]["jobs"]["everyday_code"]["tiers"][0].append(model)
    with pytest.raises(ModelCatalogError, match="never"):
        validate_job_routing(catalog)


def test_reviewer_of_the_authors_family_is_never_selected():
    """Defect class: a same-family reviewer is selected because its pool is furthest behind pace."""
    snapshot = budget(agy_gemini=pool("agy:gemini", 5.0))
    assert choose("ukrainian_review", snapshot, author_model="gpt-6.3-astra")["model"] == "gemini-4-neon"
    assert choose("ukrainian_review", snapshot, author_model="gemini-4-neon")["model"] == "claude-opus-5-5"
    with pytest.raises(job_routing.JobRoutingRefused, match="author"):
        choose("ukrainian_review", snapshot)


def test_pool_limited_model_stays_in_its_job_kinds_until_the_pool_is_back_on_pace():
    """Defect class: a pool-limited model is chosen outside its allowed job kinds, or never returns."""
    # Every other pool is further over pace, so only the limit keeps Astra out of hard code.
    over = {name.replace(":", "_"): pool(name, -5.0) for name in ROUTES if not name.startswith("codex")}
    assert choose("hard_code", budget(**over))["model"] != "gpt-6.3-astra"
    assert choose("ukrainian_writing", budget(**over))["model"] == "gpt-6.3-astra"
    # Per account: one Codex pool back on pace readmits the model there.
    back = choose("hard_code", budget(**over, codex_b=pool("codex:b", 0.1)))
    assert (back["model"], back["account"]) == ("gpt-6.3-astra", "b-sub")


def test_unmeasured_burn_keeps_the_pool_limit():
    """Defect class: a pool with no measured burn reads as on pace and lifts the limit."""
    unknown = {f"codex_{label}": pool(f"codex:{label}", 1.0, burn_pct_per_hour=None) for label in ("a", "b")}
    assert choose("hard_code", budget(**unknown))["model"] != "gpt-6.3-astra"


def test_fable_never_routes_even_at_reset_and_machinery_security_has_no_fallback():
    """Defect class: a retired trial row sends security or advice work to an unauthorized model."""
    catalog = load_model_catalog()
    assert not any("fable" in model for model in catalog["job_routing"]["routes"])
    near = budget(claude_a=pool("claude:a", 5.0, reset_hours=1))
    with pytest.raises(job_routing.JobRoutingRefused, match="no_eligible"):
        choose("machinery_security_code", near)
    near["pools"]["codex:b"] = pool("codex:b", 0.1)
    record = choose("machinery_security_code", near)
    assert (record["model"], record["effort"], record["account"]) == ("gpt-6.3-astra", "high", "b-sub")
    with pytest.raises(job_routing.JobRoutingRefused, match="no_eligible"):
        choose("machinery_security_code", near, refusal=lambda a, m, c: "paused" if a == "codex" else None)


def test_refused_candidates_are_recorded_and_no_survivor_refuses_the_dispatch():
    """Defect class: a hard gate is skipped for the pace favourite, or an empty row still dispatches."""
    snapshot = budget(claude_b=pool("claude:b", 5.0))
    record = choose("everyday_code", snapshot,
                    refusal=lambda agent, model, account: "paused" if agent == "claude" else None)
    assert record["model"] != "claude-opus-5-5"
    assert "paused" in str(record["candidates"]["claude-opus-5-5"])
    with pytest.raises(job_routing.JobRoutingRefused, match="paused"):
        choose("everyday_code", snapshot, refusal=lambda agent, model, account: "paused")


def test_model_whose_every_account_is_excluded_is_dropped_not_run_on_the_default():
    """Defect class: pool_pace keeps its default account when all are excluded, so an ineligible model still runs."""
    spent = {f"claude_{label}": pool(f"claude:{label}", 9.0, status="near_cap") for label in ("a", "b")}
    record = choose("everyday_code", budget(**spent))
    assert record["model"] != "claude-opus-5-5"
    assert record["candidates"]["claude-opus-5-5"]["excluded"] == "no_eligible_account"
    with pytest.raises(job_routing.JobRoutingRefused, match="no_capacity"):
        choose("kubedojo_writing", budget(**spent, agy_gemini=pool("agy:gemini", 1.0, status="near_cap"),
                                          agy_gemini_b=pool("agy:gemini:b", 1.0, status="near_cap")))


def test_imminent_reset_orders_accounts_but_never_beats_a_larger_deficit_of_another_provider():
    """Defect class: a pool in its last day outranks another provider that is further behind pace."""
    last_day = pool("claude:a", 0.1, reset_hours=3)
    record = choose("everyday_code", budget(claude_a=last_day, codex_b=pool("codex:b", 0.4)))
    assert (record["model"], record["account"]) == ("gpt-6.2-sol", "b-sub")
    # Within the provider the last-day account still goes first (the existing account choice).
    record = choose("everyday_code", budget(claude_a=last_day, claude_b=pool("claude:b", 0.4)))
    assert (record["model"], record["account"]) == ("claude-opus-5-5", "a")


def test_each_spend_down_account_is_ranked_by_its_own_measured_burn():
    """Defect class: spend-down reads as deficit 0, hiding that the account is far behind pace."""
    codex_a = pool("codex:a", 0.6, spend_down=True, credit_balance=10.0, pace_deficit_pct_per_hour=None)
    record = choose("everyday_code", budget(codex_a=codex_a, claude_b=pool("claude:b", 0.3)))
    assert record["model"] == "gpt-6.2-sol"
    assert record["candidates"]["gpt-6.2-sol"]["deficit_pct_per_hour"] == pytest.approx(0.6)


def test_without_a_current_snapshot_limited_models_are_out_and_the_row_order_decides():
    """Defect class: a stale or unreadable snapshot lifts Astra's pool limit."""
    stale = budget(claude_a=pool("claude:a", 5.0, reset_hours=1), codex_a=pool("codex:a", 5.0))
    stale["generated_at"] = (NOW - timedelta(hours=1)).isoformat()
    for snapshot in (None, stale, {"generated_at": NOW.isoformat(), "pools": "damaged"}):
        record = choose("hard_code", snapshot)
        assert (record["model"], record["reason"]) == ("claude-opus-5-5", "row_order_pace_unknown")
        with pytest.raises(job_routing.JobRoutingRefused, match="no_eligible"):
            choose("machinery_security_code", snapshot)
        assert choose("advice", snapshot)["tier"] == 2


def test_a_second_tier_waits_for_the_first_to_empty():
    """Defect class: a lower tier wins because its pool is further behind pace than an eligible first-tier model."""
    snapshot = budget(claude_a=pool("claude:a", 5.0), codex_b=pool("codex:b", 0.1))
    record = choose("advice", snapshot)
    assert (record["model"], record["account"], record["tier"]) == ("gpt-6.3-astra", "b-sub", 1)


SECURE = "lu_machinery/dispatcher/cli.py"


@pytest.mark.parametrize(("kind", "flags", "why"), [
    ("everyday_code", [], "needs --owned-path"),
    ("hard_code", [], "needs --owned-path"),
    ("bounded_code", ["--research-owned-path", "docs"], "needs --owned-path"),
    ("hard_code", ["--owned-path", f" {SECURE}  "], "security-sensitive"),
    ("mechanical", ["--owned-path", r"lu_machinery\dispatcher\cli.py"], "security-sensitive"),
    ("everyday_code", ["--owned-path", r" scripts\dispatcher\*.py "], "security-sensitive"),
    ("everyday_code", ["--owned-path", "docs", "--owned-path", " "], "unclassifiable"),
    ("everyday_code", ["--owned-path", "/docs"], "unclassifiable"),
    ("everyday_code", ["--owned-path", "../docs"], "unclassifiable"),
    ("everyday_code", ["--owned-path", SECURE], "security-sensitive"),
    ("everyday_code", ["--owned-path", "lu_machinery/**"], "security-sensitive"),
    ("everyday_code", ["--owned-path", f"docs/../{SECURE}"], "security-sensitive"),
    ("everyday_code", ["--owned-path", "docs/x.md", "--language-lane", "uk"], "ukrainian_writing"),
    ("everyday_code", ["--owned-path", "docs/x.md", "--agent", "claude"], "--agent"),
    ("fact_gathering", [], "read-only"),
    ("code_review", [], "reviewer resolver"),
    ("council", [], "one member"),
    ("poetry", [], "unknown job kind"),
])
def test_row_limits_refuse_before_any_model_is_chosen(monkeypatch, capsys, tmp_path, kind, flags, why):
    """Defect class: a row's own limit (security paths, empty scope, mode, Ukrainian) is skipped or fails open."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    monkeypatch.setattr(job_routing, "choose", lambda *_a, **_k: pytest.fail("chose a model"))
    mode = "read-only" if kind in {"code_review", "council"} else "workspace-write"
    assert cli.main(["dispatch", "--job-kind", kind, "--mode", mode, "--prompt", "x", *flags]) == 2
    error = capsys.readouterr().err
    assert "job_kind_invalid" in error and why in error


def current(**overrides):
    snapshot = budget(**overrides)
    now = datetime.now(UTC)
    for row in snapshot["pools"].values():
        row["weekly_resets_at"] = (now + (datetime.fromisoformat(row["weekly_resets_at"]) - NOW)).isoformat()
    return {**snapshot, "generated_at": now.isoformat()}


def selected(snapshot, agent, model, account, *flags):
    """Run only the last check: the resolved model and account of an explicit pin."""
    args = cli.build_parser().parse_args(["dispatch", "--agent", agent, "--model", model, *flags])
    job_routing.check_selected(args, agent, account, lambda: snapshot, repo_key="public")


@pytest.mark.parametrize("kind", ["security_code", "kubedojo_writing", "kubedojo_hard_writing"])
def test_machinery_security_scope_cannot_be_relabelled_for_an_opus_write(kind):
    args = cli.build_parser().parse_args(["dispatch", "--agent", "claude", "--model", "claude-opus-5-5",
                                         "--job-kind", kind, "--mode", "workspace-write",
                                         "--owned-path", "lu_machinery/dispatcher"])
    with pytest.raises(job_routing.JobRoutingRefused, match="security-sensitive"):
        job_routing.check_selected(args, "claude", "a", lambda: None, repo_key="machinery")
    if kind == "security_code":
        job_routing.check_selected(args, "claude", "a", lambda: None, repo_key="public")


def test_fixed_review_receipt_keeps_measured_and_capacity_excluded_pool_inputs():
    snapshot = budget(claude_a=pool("claude:a", 0.25), agy_gemini=pool("agy:gemini", 0.5, status="near_cap"))
    record = choose("ukrainian_review", snapshot, author_model="gpt-6.2-sol")
    chosen = record["candidates"]["claude-opus-5-5"]["accounts"]["a"]
    assert chosen["pools"]["claude:a"]["burn_pct_per_hour"] == 0.75
    assert chosen["deficit_pct_per_hour"] == 0.25
    excluded = record["candidates"]["gemini-4-neon"]["accounts"]["a"]
    assert excluded["pools"]["agy:gemini"]["status"] == "near_cap"
    assert excluded["excluded"] == "no_capacity"


@pytest.mark.parametrize("family", [None, "code", "routine_mechanical"])
def test_helper_only_candidate_cannot_displace_an_eligible_model_on_untyped_work(monkeypatch, tmp_path, family):
    """Defect class: ranking a helper before checking its task family makes final admission reject a routable job."""
    from lu_machinery.dispatcher import admission, git, providers

    monkeypatch.setattr(git, "resolve_repo", lambda _: (tmp_path, {}))
    monkeypatch.setattr(providers, "read_only_refusal", lambda _: None)
    monkeypatch.setattr(admission, "account_refusal", lambda *_: None)
    monkeypatch.setattr(admission, "default_account", lambda _: ("a", "builtin"))
    args = cli.build_parser().parse_args(["dispatch", "--job-kind", "mechanical", "--mode", "read-only",
                                         "--research-owned-path", "uv.lock"])
    args.research_task_family = family
    snapshot = current(claude_a=pool("claude:a", 0.9))
    choice = job_routing.route(args, {}, lambda: b"Inspect lockfile", lambda: snapshot)
    if family == "routine_mechanical":
        assert choice["model"] == "claude-haiku-5-5"
    else:
        assert choice["model"] == "gemini-helium"
        assert choice["candidates"]["claude-haiku-5-5"]["excluded"] == "no_eligible_account"


def test_exhausted_tiers_keep_every_exclusion_without_a_winner():
    """Defect class: the final refusal discards the first tier or invents a fallback."""
    with pytest.raises(job_routing.JobRoutingRefused, match="job_no_eligible_model") as refused:
        choose("advice", budget(), refusal=lambda *_: "paused")
    receipt = refused.value.job_choice
    assert {model: item["tier"] for model, item in receipt["candidates"].items()} == {
        "gpt-6.3-astra": 1, "claude-opus-5-5": 2, "gemini-4-neon": 2,
    }
    assert not {"agent", "model", "account", "account_choice"} & receipt.keys()


@pytest.mark.parametrize("flag", [None, "--dry-run", "--print-advisory-binding"])
def test_all_excluded_fixed_review_records_readings_only_on_a_real_attempt(monkeypatch, tmp_path, capsys, flag):
    """Defect class: no selected provider silently drops the refusal, or a preview writes a task."""
    from lu_machinery.dispatcher import admission, store, worker

    snapshot = current(agy_gemini=pool("agy:gemini", 0.5, status="near_cap", unrelated="omit"))
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setattr(cli, "_read_budget", lambda: snapshot)
    monkeypatch.setattr(admission, "default_account", lambda agent: ("a", "builtin"))
    monkeypatch.setattr(job_routing, "_gates", lambda *_: lambda *_: pytest.fail("ineligible account checked"))
    monkeypatch.setattr(worker, "start", lambda *a, **kw: pytest.fail("provider started"))
    task = "no-review-route"
    args = ["dispatch", "--job-kind", "ukrainian_review", "--review-profile", "ukrainian",
            "--review-author-model", "claude-opus-5-5", "--mode", "read-only", "--task-id", task, "--prompt", "test"]
    assert cli.main(args + ([flag] if flag else [])) == 2
    error = capsys.readouterr().err
    assert store.read(task, missing_ok=True) is None
    if flag:
        assert ("needs an explicit --model" if flag == "--print-advisory-binding" else "job_no_eligible_model") in error
        assert not list(store.list_tasks())
        return
    assert "job_no_eligible_model" in error and "no_capacity" in error and "author_family" in error
    [record] = store.list_tasks()
    assert (record["requested_task_id"], record["status"], record["never_started_reason"]) == (
        task, "failed", "route_eligibility")
    assert record["refusal_reason"] == "job_no_eligible_model"
    assert record["agent"] is record["model"] is record["pid"] is None
    choice = record["job_choice"]
    assert choice["job_kind"] == record["job_kind"] == "ukrainian_review"
    assert choice["budget_generated_at"] == snapshot["generated_at"]
    assert choice["candidates"]["claude-opus-5-5"]["excluded"] == "author_family"
    neon = choice["candidates"]["gemini-4-neon"]
    assert neon["excluded"] == "no_eligible_account"
    assert list(neon["accounts"]) == ["a"]
    account = neon["accounts"]["a"]
    assert account["excluded"] == "no_capacity"
    reading = account["pools"]["agy:gemini"]
    assert (reading["status"], reading["burn_pct_per_hour"]) == ("near_cap", 0.5)
    assert "unrelated" not in reading


@pytest.mark.parametrize(("agent", "model"), [
    ("claude", "sonnet"), ("claude", "claude-sonnet-5-5"), ("grok", "grok-4.7"), ("cursor", "grok-4.7-high"),
    ("agy", "gemini-4-hydrogen-medium"),
])
def test_explicit_pin_of_a_never_list_model_is_refused_through_every_alias(agent, model):
    """Defect class: an explicit --model, or an alias of it, launches a never-list model."""
    with pytest.raises(job_routing.JobRoutingRefused, match="never list"):
        selected(current(), agent, model, "a")


def test_only_a_read_only_review_on_a_catalogued_review_seat_passes_the_never_list():
    """Defect class: the reviewer exemption admits a never-list model for non-review or write work."""
    review = ("--mode", "read-only", "--pr", "7", "--review-author-model", "gpt-6.2-sol")
    selected(current(), "grok", "grok-4.7", None, *review)  # the resolver's native Grok seat
    for agent, model, flags in (
        ("grok", "grok-4.7", ("--mode", "read-only")),  # not typed as a review
        ("grok", "grok-4.7", ("--mode", "workspace-write", "--pr", "7")),
        ("cursor", "grok-4.7-high", review),  # Grok on a route with no review seat
        ("agy", "gemini-4-hydrogen-medium", review),  # no review seat at all
    ):
        with pytest.raises(job_routing.JobRoutingRefused, match="never list"):
            selected(current(), agent, model, None, *flags)


def test_explicit_pins_meet_the_pool_limit_on_the_final_account():
    """Defect class: a pin or a default account escapes Astra's limit."""
    near = current(codex_b=pool("codex:b", 0.1))
    selected(near, "codex", "gpt-6.3-astra", "b-sub")
    selected(near, "codex", "gpt-6.3-astra", "sub", "--job-kind", "council")
    for snapshot, agent, model, account, flags in (
        (near, "codex", "gpt-6.3-astra", "sub", ("--job-kind", "hard_code")),
        (None, "codex", "gpt-6.3-astra", "b-sub", ()),
        (near, "codex", "gpt-6.3-astra", None, ()),
    ):
        with pytest.raises(job_routing.JobRoutingRefused, match="model_not_routable"):
            selected(snapshot, agent, model, account, *flags)


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh"])
def test_helium_pins_cannot_escape_approved_rows(effort):
    model = f"gemini-helium-{effort}"
    for flags in ((), ("--job-kind", "kubedojo_writing")):
        with pytest.raises(job_routing.JobRoutingRefused, match="only for the job kinds"):
            selected(None, "agy", model, "a", *flags)
    selected(None, "agy", model, "a", "--job-kind", "fact_gathering")


def test_pins_cannot_override_security_or_independence():
    with pytest.raises(job_routing.JobRoutingRefused, match="only for"):
        selected(None, "claude", "opus", "a", "--job-kind", "machinery_security_code")
    with pytest.raises(job_routing.JobRoutingRefused, match="high effort"):
        selected(None, "codex", "gpt-6.3-astra", "sub", "--job-kind", "machinery_security_code", "--effort", "medium")
    with pytest.raises(job_routing.JobRoutingRefused, match="author's family"):
        selected(None, "claude", "opus", "a", "--job-kind", "kubedojo_review", "--review-author-model", "claude-opus-5-5")


@pytest.mark.parametrize("flags", [("--risk", "high"), ("--review-profile", "infra"), ()])
def test_execution_cannot_switch_to_an_excluded_default(flags, monkeypatch):
    from lu_machinery.dispatcher import admission

    snapshot = current(codex_a=pool("codex:a", 0.0, status="near_cap"), codex_b=pool("codex:b", 5.0))
    monkeypatch.setattr(admission, "default_account", lambda agent: ({"codex": "sub", "claude": "a", "agy": "a"}[agent], "builtin"))
    monkeypatch.setattr(job_routing, "_gates", lambda *_: lambda *_: None)
    args = cli.build_parser().parse_args(["dispatch", "--job-kind", "everyday_code", "--mode", "workspace-write",
                                         "--owned-path", "docs/*.md", *flags])
    choice = job_routing.route(args, {}, lambda: b"test", lambda: snapshot)
    account = cli.choose_account(args, args.agent, routed=choice["account_choice"])
    assert account["chosen"] == choice["account"]
    job_routing.check_selected(args, args.agent, account["chosen"], lambda: snapshot, repo_key="public", choice=choice)
    if flags:
        assert choice["candidates"]["gpt-6.2-sol"]["excluded"] == "no_eligible_account"
        assert args.agent != "codex"
    else:
        assert (args.agent, args.codex_account) == ("codex", "b-sub")
        with pytest.raises(job_routing.JobRoutingRefused, match="eligible job choice"):
            job_routing.check_selected(args, args.agent, "sub", lambda: snapshot, repo_key="public", choice=choice)


def test_missing_job_and_incomplete_pin_are_usage_errors(capsys):
    for flags in (["--agent", "claude"], ["--model", "x"], []):
        with pytest.raises(SystemExit) as usage:
            cli.main(["dispatch", "--prompt", "x", *flags])
        assert usage.value.code == 2 and "needs --job-kind" in capsys.readouterr().err

"""Grok 5 in the fleet (#3980): one line opens it; no fast variant and no Ukrainian work ever reach it."""

from __future__ import annotations

import json
import os
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery import cto_safe_mode
from lu_machinery.agent_runtime import runner
from lu_machinery.agent_runtime.adapters.cursor import CursorAdapter
from lu_machinery.api import runtime_router, subscriptions
from lu_machinery.config_layer import load_config
from lu_machinery.config_layer.agent_defaults import grok_allowed_models
from lu_machinery.dispatcher import admission, checks, cli, job_routing, store, write_boundary
from lu_machinery.dispatcher.providers import cursor, grok
from lu_machinery.dispatcher.types import Invocation, TaskSpec
from lu_machinery.orchestration import dispatch_admission as adm
from lu_machinery.review import model_catalog as mc
from lu_machinery.review.role_resolution import resolve_role
from tests.dispatcher.conftest import run_git
from tests.dispatcher.test_providers_c import NATIVE_GROK_BANNER, _cursor_cli
from tests.helpers.product_tree import configured_roots as configured_roots

GROK5 = "xai-grok5"
NOW = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
pytestmark = pytest.mark.usefixtures("hermetic_monitor")


def admit(agent: str, model: str, mode: str = "workspace-write", **options) -> None:
    checks.check_model_admission(agent, model, mode, options, b"brief")


def observe(selector: str, reported: str) -> None:
    path = Path(os.environ["LU_CONFIG_DIR"]) / "model_catalog.yaml"
    path.write_text(json.dumps({"models": {GROK5: {"observed_name": {"selector": selector, "reported": reported}}}}))
    path.chmod(0o600)


def test_without_its_observed_name_no_path_starts_it_and_the_council_has_three_members():
    """Defect class: a model nobody has seen is started under a guessed name, or holds a vote it cannot give."""
    for mode in ("read-only", "workspace-write"):
        with pytest.raises(ValueError, match="not open yet"):
            admit("grok", GROK5, mode)
    for seat in ("grok", "grok-build"):
        with pytest.raises(ValueError, match="not open yet"):
            runner.invoke(seat, "work")
    rows = resolve_role("designated_authorities", purpose="inspect").candidates
    assert {row.family for row in rows if not row.exclusion_reasons} == {"openai", "anthropic", "google"}
    assert choose("hard_code")["candidates"][GROK5] == {"excluded": "model_not_open"}
    assert subscriptions.is_watch_only("Grok bot") and "Grok bot" not in subscriptions.shown_pool_ids()
    assert runtime_router._closed_agent({"allowed_models": sorted(grok_allowed_models())})


@pytest.mark.usefixtures("grok5_open")
def test_the_one_line_opens_every_path_under_the_observed_name(tmp_path):
    """Defect class: after the name is entered, one reader still refuses it, starts another id or does not know its report."""
    for model in (GROK5, "made-up-selector"):
        for mode in ("read-only", "workspace-write"):
            admit("grok", model, mode)
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("work\n")
    env = {"PATH": str(_cursor_cli(tmp_path / "native", NATIVE_GROK_BANNER, "grok"))}
    for mode in ("read-only", "workspace-write"):
        argv = grok.build(TaskSpec("t", "grok", GROK5, None, mode, tmp_path, prompt, tmp_path / "final"), env).argv
        assert (argv[argv.index("-m") + 1], argv[argv.index("--effort") + 1]) == ("made-up-selector", "medium")
        assert argv.count("--no-subagents") == 1  # the CLI's own helper may run on a fast model
    assert mc.canonical_model_id("made-up-report") == GROK5
    assert mc.runtime_model_matches_requested("made-up-selector", "made-up-report")
    rows = resolve_role("designated_authorities", purpose="inspect").candidates
    assert {row.family for row in rows if not row.exclusion_reasons} == {"openai", "anthropic", "google", "xai"}
    assert next(row for row in rows if row.family == "xai").argv[-4:] == ("--model", "made-up-selector", "--effort", "high")
    assert not subscriptions.is_watch_only("Grok bot") and "Grok bot" in subscriptions.shown_pool_ids()
    assert not runtime_router._closed_agent({"allowed_models": sorted(grok_allowed_models())})


@pytest.mark.usefixtures("grok5_open")
def test_it_runs_only_through_dispatch_and_reviews_nothing_of_record():
    """Defect class: a second launch path skips the language lock, or a second reading becomes the review of record."""
    for seat, model in (("grok", GROK5), ("grok", None), ("grok-build", GROK5), ("grok-build", None), ("cursor", GROK5)):
        with pytest.raises(ValueError, match="GROK_DISPATCH_ONLY"):
            runner.invoke(seat, "work", model=model)
    with pytest.raises(ValueError, match="holds no review"):
        admit("grok", GROK5, "read-only", review_profile="code", risk="low", pr="12", branch="claude/x")
    admit("grok", GROK5, "read-only", research_role="advisory", pinned_head="a" * 40)  # the second reading


@pytest.mark.usefixtures("grok5_open")
@pytest.mark.parametrize(("agent", "model"), [
    ("grok", "made-up-selector-fast"), ("grok", "made-up-selector[fast=true]"), ("grok", "MADE-UP-FAST-SELECTOR"),
    ("grok", "grok-4.7-build-fast"), ("cursor", "composer-2.5-fast"), ("cursor", "grok-4.7-high-fast"),
    ("opencode", "xai/grok-4.7-fast"),
])
def test_every_fast_variant_is_refused_by_name(agent, model):
    """Defect class: a fast variant passes as its standard model, because identity lookup drops what makes it fast."""
    with pytest.raises(ValueError, match="FAST_MODEL_REFUSED"):
        admit(agent, model)
    with pytest.raises(ValueError, match="FAST_MODEL_REFUSED"):
        runner._refuse_retired_launch_model(agent, model, None)


def test_a_fast_name_of_another_provider_is_not_this_locks_business():
    assert mc.fast_variant_refusal("claude", "claude-opus-5-6") is None
    assert mc.fast_variant_refusal("agy", "some-fast-model") is None


@pytest.mark.parametrize(("selector", "reported"), [("made-up-fast", "made-up"), ("made-up", "made-up-fast")])
def test_no_configuration_can_lead_to_a_fast_variant(tmp_path, selector, reported):
    """Defect class: the observed name or a default is itself a fast variant, so every start is one."""
    raw = load_config("model_catalog.yaml").data
    raw["models"][GROK5]["observed_name"] = {"selector": selector, "reported": reported}
    with pytest.raises(mc.ModelCatalogError, match="must not name a fast variant"):
        mc.validate_catalog(raw)
    for agent in ("grok", "cursor"):
        defaults = load_config("agent_defaults.yaml").data
        defaults["agents"][agent]["default_model"] = "made-up-fast"
        path = tmp_path / "agent_defaults.yaml"
        path.write_text(json.dumps(defaults, default=str))
        with pytest.raises(ValueError, match="FAST_MODEL_REFUSED"):
            load_config(path.name, base_path=path)


def test_a_run_that_reports_a_fast_model_fails_whatever_it_replied_or_merged():
    """Defect class: a fast model did part of the run, and its reply or its merged pull request makes the task done."""
    def stream(usage):
        frames = [{"type": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}},
                  {"type": "result", "subtype": "success", "result": "Done.", "stop_reason": "end_turn",
                   "stopReason": "end_turn", "modelUsage": {name: {"modelCalls": 1} for name in usage}}]
        return "".join(json.dumps(frame) + "\n" for frame in frames)

    assert grok.parse(stream(["made-up-report"]), "", 0, None).error is None
    for usage in (["made-up-fast"], ["made-up-report", "made-up-fast"]):
        parsed = grok.parse(stream(usage), "", 0, None)
        # Settlement lets merged work answer a provider failure only when the run was not marked incomplete.
        assert "fast_model_reported" in (parsed.error or "") and parsed.incomplete


@pytest.mark.parametrize("report", ["Grok 4.7 256K High Fast", "composer-2.5-fast", "Composer 2.5 Fast"])
def test_a_cursor_run_that_reports_a_fast_model_fails_on_both_paths(report):
    """Defect class: Cursor answers with a fast variant of its own choice, and the run is recorded as a success."""
    def stream(*models):
        frames = [{"type": "system", "subtype": "init", "model": name} for name in models]
        frames += [{"role": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}},
                   {"type": "result", "subtype": "success", "result": "Done."}]
        return "".join(json.dumps(frame) + "\n" for frame in frames)

    def older(stdout, stderr=""):
        return CursorAdapter().parse_response(stdout=stdout, stderr=stderr, returncode=0, output_file=None)

    assert cursor.parse(stream("Composer 2.5"), "", 0, None).error is None and older(stream("Composer 2.5")).ok
    for models in ((report,), ("Composer 2.5", report)):  # the second: the model changed during the run
        parsed = cursor.parse(stream(*models), "", 0, None)
        assert "fast_model_reported" in (parsed.error or "") and parsed.incomplete
        result = older(stream(*models))
        assert not result.ok and "fast_model_reported" in (result.stderr_excerpt or "")
    assert not older(stream("Composer 2.5"), json.dumps({"type": "system", "model": report})).ok


@pytest.mark.parametrize("model", ["auto", "Default", "cursor:auto"])
def test_the_older_runner_lets_cursor_choose_no_model(model):
    """Defect class: an admitted write lets Cursor pick the model, and it picks a fast one."""
    with pytest.raises(ValueError, match="cursor_auto_outside_coding_task"):
        runner.invoke("cursor", "work", mode="workspace-write", model=model, tool_config={"cursor_auto_admitted": True})


@pytest.mark.usefixtures("grok5_open")
@pytest.mark.parametrize("options", [
    {"review_profile": "ukrainian"}, {"language_lane": "uk"}, {"research_task_family": "ukrainian-authoring"},
    {"research_track": "l2-uk-en"}, {"owned_path": ["curriculum/l2-uk-en/a1/x.md"]}, {"owned_path": ["wiki/x.md"]},
    {"owned_path": ["scripts"]}, {"owned_path": ["."]}, {"repo": "machinery", "owned_path": ["docs/слово.md"]},
    {"read_path": ["site/src/lib/lexicon/a.ts"]}, {"owned_path": ["site/src/data/a1/lessons"]}, {"owned_path": ["site/src"]},
    {"owned_path": ["site/src/content/docs/a1/lesson.mdx"]}, {"owned_path": ["scripts/**"]}, {"owned_path": ["**/*.json"]},
    {"read_path": [" ./site/page-versions/a1"]}, {"sparse_include": ["curriculum/"]}, {"sparse_include": ["site/src/data"]},
    {"repo": "kube-dojo", "owned_path": ["src/content/docs/uk/k8s/intro.md"]}, {"repo": "kube-dojo", "owned_path": ["src/content"]},
    {"repo": "kube-dojo/kube-dojo.github.io", "owned_path": ["src/**"]}, {"repo": "machinery", "owned_path": ["docs/page.uk.md"]},
    {"page": "bio/oleksa-dovbush"}, {"research_task_family": "ukrainian_review"}, {"research_task_family": "Ukrainian_Writing"},
])
def test_no_ukrainian_task_reaches_it_in_any_mode(options):
    """Defect class: only review-typed runs are checked, so Ukrainian writing or advice starts on it."""
    for mode in ("read-only", "workspace-write"):
        with pytest.raises(ValueError, match="GROK_UKRAINIAN_REFUSED"):
            admit("grok", GROK5, mode, **options)


@pytest.mark.usefixtures("grok5_open")
@pytest.mark.parametrize(("repo", "refused"), [(None, True), ("public", True), ("kube-dojo", True), ("machinery", False)])
def test_a_writer_that_names_no_path_is_refused_where_lessons_are(repo, refused):
    """Defect class: an order without owned paths passes, and the run may write every lesson."""
    options = {"repo": repo, "mode": "workspace-write", "owned_path": []}
    if refused:
        with pytest.raises(ValueError, match="GROK_UKRAINIAN_REFUSED"):
            checks.check_grok_language(GROK5, options)
    else:
        checks.check_grok_language(GROK5, options)


@pytest.mark.usefixtures("grok5_open")
def test_the_language_lock_leaves_code_english_lessons_and_other_models_alone():
    admit("grok", GROK5, repo="machinery", owned_path=["docs", "lu_machinery/api", "tests/**", "data"])
    admit("grok", GROK5, owned_path=["site/src/components/Card.tsx", "scripts/audit/*.py"])
    admit("grok", GROK5, repo="kube-dojo", owned_path=["src/content/docs/k8s/intro.md"])
    checks.check_grok_language("gemini-4-neon", {"owned_path": ["curriculum/l2-uk-en/a1/x.md"]})
    with pytest.raises(ValueError, match="GROK_UKRAINIAN_REFUSED"):
        checks.check_grok_language(GROK5, {}, kind="ukrainian_writing")


@pytest.mark.usefixtures("grok5_open")
def test_a_path_granted_during_a_run_is_judged_too(tmp_path, monkeypatch):
    """Defect class: a run starts on code, and a later grant hands it the lessons."""
    monkeypatch.setattr(store, "_grant_worktree", lambda _record: tmp_path)
    record = {"model": GROK5, "repo": "public", "placement": {"server": "peer"}}  # a peer's checkout is not sparse
    assert store._grant_paths_validated(record, ["scripts/audit/x.py"])[1] == ["scripts/audit/x.py"]
    with pytest.raises(ValueError, match="GROK_UKRAINIAN_REFUSED"):
        store._grant_paths_validated(record, ["site/src/data/a1/lessons"])
    assert store._grant_paths_validated({**record, "model": "gpt-6.2-sol"}, ["site/src/data/a1/lessons"])[1]


@pytest.mark.usefixtures("grok5_open")
def test_no_run_starts_on_a_change_with_ukrainian_content(tmp_path, monkeypatch):
    """Defect class: the order names only a commit, a branch or a tree, and the change behind it holds lessons."""
    from lu_machinery.review import record_cf_verdict

    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init", "-q")

    def commit(name: str) -> str:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)
        run_git(repo, "add", "-A")
        run_git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "x")
        return run_git(repo, "rev-parse", "HEAD").strip()

    base = commit("README.md")
    monkeypatch.setattr(record_cf_verdict, "default_branch_review_base", lambda _repo, _head: (base, base))
    code = commit("site/src/pages/[...slug].astro")  # a file, not a glob that reaches the lesson pages beside it
    write = {"mode": "workspace-write", "owned_path": ["scripts/audit"]}
    for options in ({"mode": "read-only"}, write):
        checks.check_grok_start(GROK5, repo, code, options)
    for options in ({"mode": "read-only"}, write):  # a borrowed tree can stand on a landed lesson, which no diff shows
        with pytest.raises(ValueError, match="grok_borrowed_tree_refused"):
            checks.check_grok_start(GROK5, repo, code, {**options, "cwd": str(repo)})
    for name in ("site/src/data/a1/lessons/lesson-01/lesson.ts", "curriculum/l2-uk-en/a1/x.md"):
        run_git(repo, "checkout", "-q", "--detach", code)
        lesson = commit(name)
        for options in ({"mode": "read-only"}, write):
            with pytest.raises(ValueError, match="GROK_UKRAINIAN_REFUSED"):
                checks.check_grok_start(GROK5, repo, lesson, options)
            with pytest.raises(ValueError, match=r"GROK_UKRAINIAN_REFUSED.*A Grok run gave this order"):
                checks.check_grok_order(GROK5, repo, lesson, options)  # whatever model it orders for that commit
            checks.check_grok_order("claude-opus-5-6", repo, lesson, options)
        # Landed: the branch adds nothing to main any more, and the order still names the lesson's commit.
        monkeypatch.setattr(record_cf_verdict, "default_branch_review_base", lambda _repo, head: (head, head))
        with pytest.raises(ValueError, match="GROK_UKRAINIAN_REFUSED"):
            checks.check_grok_start(GROK5, repo, lesson, {"mode": "read-only", "pinned_head": lesson})
        with pytest.raises(ValueError, match="GROK_UKRAINIAN_REFUSED"):
            checks.check_grok_start(GROK5, repo, lesson, {"mode": "read-only", "base": lesson})
        checks.check_grok_start(GROK5, repo, lesson, {**write, "base": "origin/main"})  # where all new code starts
        checks.check_grok_start(GROK5, repo, code, {"mode": "read-only", "pinned_head": code})
        monkeypatch.setattr(record_cf_verdict, "default_branch_review_base", lambda _repo, _head: (base, base))


@pytest.mark.parametrize(("task", "kind", "effort"), [
    ({"mode": "workspace-write"}, None, "medium"), ({"mode": "workspace-write"}, "hard_code", "medium"),
    *(({"mode": "workspace-write", "stream": "epic:1", "repo": repo}, None, "low") for repo in ("kube-dojo", None)),
    ({"mode": "workspace-write", "owned_path": ["lu_machinery/dispatcher/checks.py"]}, None, "medium"),
    ({"mode": "workspace-write"}, "advice", "medium"), ({"mode": "workspace-write", "research_task_family": "advice"}, None, "medium"),
    ({"mode": "read-only", "research_role": "advisory"}, None, "high"), ({"mode": "read-only"}, "council", "high"),
    ({"mode": "read-only", "research_role": "council"}, None, "high"),
    ({"mode": "read-only", "pr": "12", "research_role": "review"}, None, "high"), ({"mode": "read-only"}, None, "medium"),
])
def test_an_omitted_effort_follows_the_kind_of_job(task, kind, effort):
    assert job_routing.grok_effort(GROK5, kind, task) == effort


@pytest.mark.parametrize(("task", "kind", "given"), [
    ({"mode": "workspace-write"}, None, "high"), ({"mode": "workspace-write"}, "advice", "high"),
    ({"mode": "workspace-write"}, "hard_code", "low"), ({"mode": "read-only"}, "advice", "low"),
    ({"mode": "read-only"}, "council", "medium"), ({"mode": "read-only", "research_role": "advisory"}, "fact_gathering", "low"),
    ({"mode": "read-only"}, "code_review", "medium"), ({"mode": "read-only", "research_role": "consult"}, None, "low"),
    ({"mode": "read-only", "research_role": "advisory", "research_task_family": "fact_gathering"}, None, "low"),
    ({"mode": "read-only", "advisory_role": "design", "research_task_family": "fact_gathering"}, None, "low"),
])
def test_a_job_with_one_effort_refuses_another(task, kind, given):
    """Defect class: a label of the caller buys high for code, or a vote is cast at low."""
    with pytest.raises(ValueError, match="grok_effort_refused"):
        job_routing.grok_effort(GROK5, kind, {**task, "effort": given})


def test_other_reading_keeps_the_effort_it_was_given():
    for given in ("low", "medium", "high"):
        assert job_routing.grok_effort(GROK5, "fact_gathering", {"mode": "read-only", "effort": given}) == given


@pytest.mark.usefixtures("grok5_open")
def test_prepared_work_does_not_take_a_job_that_no_sweep_can_start():
    """Defect class: a job waits for spare allowance of a pool that the sweep cannot name, until its deadline."""
    with pytest.raises(ValueError, match="invalid_worklist_route"):
        checks.check_worklist_job("grok", GROK5, "read-only", "fact_gathering", [])


def grok_pool(used: float, **row) -> dict:
    return {"route": {"agent": "grok", "account": "bot"}, "status": "cool", "used_pct": used, "used_pct_exact": used,
            "weekly_resets_at": (NOW + timedelta(hours=66)).isoformat(), "target_reason": "reset",
            "window_started_at": (NOW - timedelta(hours=102)).isoformat(), "spend_allowed": True,
            "required_burn_pct_per_hour": 1.0, "burn_pct_per_hour": 0.2, "pace_deficit_pct_per_hour": 0.8,
            "owner_reserve_pct": 15, **row}


def choose(kind: str, **pools) -> dict:
    budget = {"generated_at": NOW.isoformat(), "pools": {name.replace("_", ":"): row for name, row in pools.items()}}
    return job_routing.choose(kind, job_routing.load_table(), mc.load_model_catalog(), budget, now=NOW)


@pytest.mark.usefixtures("grok5_open")
def test_the_router_offers_it_from_its_own_pool_until_the_bots_share(monkeypatch):
    """Defect class: a one-account agent borrows another agent's default account and is never offered, or takes all."""
    def unreadable(_agent):
        raise ValueError("another agent's account file")

    monkeypatch.setattr(admission, "default_account", unreadable)
    for kind in ("hard_code", "everyday_code", "security_code", "advice", "fact_gathering"):
        assert (choose(kind, grok=grok_pool(30.0))["model"], choose(kind, grok=grok_pool(30.0))["pool"]) == (GROK5, "grok")
    assert choose("hard_code", grok=grok_pool(85.0))["model"] is None
    for kind in ("machinery_security_code", "ukrainian_writing", "ukrainian_review", "code_review"):
        assert GROK5 not in choose(kind, grok=grok_pool(30.0))["candidates"]


@pytest.mark.parametrize("mode", ["workspace-write", "read-only"])
@pytest.mark.parametrize(("used", "reset_h", "held"), [(84.9, 66, False), (85.0, 66, True), (97.0, 66, True), (97.0, -1, False)])
def test_fleet_runs_stop_at_the_bots_share_of_the_week(mode, used, reset_h, held):
    """Defect class: fleet runs use the last of the shared pool and the bot stops."""
    row = grok_pool(used, weekly_resets_at=(NOW + timedelta(hours=reset_h)).isoformat())
    budget = {"generated_at": NOW.isoformat(), "pools": {"grok": row}}
    scan = SimpleNamespace(meter_recently_rate_limited=False, live_on_meter=0, last_meter_launch_age_s=None)
    limits = adm.load_thresholds()
    check = (adm._worker_meter_check("grok+cursor", budget, None, NOW, limits, scan, False, agent="grok")
             if mode == "workspace-write"
             else adm._read_only_meter_check("grok+cursor", budget, None, NOW, limits, scan, agent="grok"))
    assert (check is not None and check.defer == adm.MeterDefer.OWNER_RESERVE) is held
    if held:
        assert "kept for the bot" in check.clause()


@pytest.mark.parametrize("grok_row", [None, {}, {"used_pct_exact": None}, {"used_pct_exact": "x", "weekly_resets_at": 3}])
def test_an_unreadable_grok_meter_and_another_pools_level_hold_nobody_else(monkeypatch, grok_row):
    """Defect class: the new reserve, or a missing Grok reading, changes how another pool is judged."""
    full = {"used_pct_exact": 99.0, "weekly_resets_at": (NOW + timedelta(hours=5)).isoformat(), "owner_reserve_pct": 15}
    others = ("claude:a", "claude:b", "codex:a", "codex:b", "agy:gemini", "agy:gemini:b", "agy:claude_gpt")
    budget = {"generated_at": NOW.isoformat(), "pools": {**{name: full for name in others}, "grok": grok_row}}
    # Also if somebody gives another pool such a number: its admission stays as it was.
    models = {"subscription_pools": {name: {"owner_reserve_pct": 15} for name in (*others, "grok")}}
    monkeypatch.setattr(subscriptions, "read_pace_config", lambda: models)
    for meter in (*others, "grok+cursor"):
        assert not adm._owner_reserve_reached(meter, budget, NOW), meter
    assert not adm._owner_reserve_reached("grok+cursor", None, NOW)


def test_only_the_grok_pool_has_a_reserve():
    pools = subscriptions.read_pace_config()["subscription_pools"]
    assert {name: row["owner_reserve_pct"] for name, row in pools.items() if row.get("owner_reserve_pct")} == {"grok": 15}


def test_the_monitor_serves_the_route_of_every_paced_pool_whole():
    """One half route in the served budget and the dispatcher ranks no Claude, Codex or AGY account any more."""
    from lu_machinery.api import state_router, subscriptions
    from lu_machinery.dispatcher import pool_pace

    config = subscriptions.pace_config_or_none()
    routes = {pool: row["route"] for key in ("subscription_pools", "credit_pools") for pool, row in config[key].items()}
    served = {pool: {"route": state_router._public_route(route)} for pool, route in routes.items()}
    assert {pool: row["route"] for pool, row in served.items()} == routes
    assert set(pool_pace._routes("claude", {"pools": served}) or {}) >= {"a", "b"}


def test_the_command_line_checks_the_commit_it_starts_from(sandbox, grok5_open):
    """Defect class: the check exists, and dispatch asks it for one kind of start only."""
    base = run_git(sandbox.repo, "rev-parse", "HEAD").strip()
    lesson = sandbox.repo / "curriculum/a1/x.md"
    lesson.parent.mkdir(parents=True)
    lesson.write_text("x")
    run_git(sandbox.repo, "add", "-A")
    run_git(sandbox.repo, "commit", "-qm", "a lesson")
    head = run_git(sandbox.repo, "rev-parse", "HEAD").strip()
    run_git(sandbox.repo, "reset", "-q", "--hard", base)
    order = ("dispatch", "--agent", "grok", "--model", GROK5, "--mode", "read-only", "--dry-run", "--prompt", "Read it")
    assert "--page bio/x" in sandbox.cli(*order[:-1], "Page: bio/x\n", expected=2).stderr
    assert "GROK_UKRAINIAN_REFUSED" in sandbox.cli(*order, "--pinned-head", head, expected=2).stderr
    tree = sandbox.repo / ".worktrees/dispatch/grok/borrowed"
    run_git(sandbox.repo, "worktree", "add", "-q", "-b", "grok/borrowed", str(tree), base)
    for mode in (("--mode", "read-only"), ("--mode", "workspace-write", "--owned-path", "scripts/audit")):
        assert "grok_borrowed_tree_refused" in sandbox.cli(*order, *mode, "--cwd", str(tree), expected=2).stderr


@pytest.mark.parametrize("model", [GROK5, "claude-opus-5-6"])
def test_a_grok_run_orders_no_ukrainian_work_from_any_model(sandbox, grok5_open, model):
    """Defect class: a Grok coordinator hands a lesson to another model and so decides about Ukrainian work itself."""
    record = {"schema_version": 2, "task_id": "turn-kd", "agent": "any", "model": model, "mode": "workspace-write",
              "status": "running", "run_nonce": "a" * 32, "pid": os.getpid()}
    sandbox.tasks.mkdir(parents=True, exist_ok=True)
    (sandbox.tasks / "turn-kd.json").write_text(json.dumps(record))
    sandbox.env["LEARN_UKRAINIAN_DISPATCH_TASK_ID"] = "turn-kd"
    order = ("dispatch", "--agent", "claude", "--model", "claude-opus-5-6", "--mode", "workspace-write", "--dry-run", "--prompt", "Go",
             "--owned-path")
    assert "GROK" not in sandbox.cli(*order, "scripts/audit").stderr
    refused = model == GROK5
    answer = sandbox.cli(*order, "curriculum/l2-uk-en/a1", expected=2 if refused else 0).stderr
    assert ("GROK_UKRAINIAN_REFUSED" in answer and "A Grok run gave this order" in answer) is refused


TRIAL = {"ukrainian_trial": "AC-05 first page", "mode": "read-only", "task_id": "trial-1"}


@pytest.mark.parametrize(("agent", "change", "from_cto", "rule"), [
    ("grok", {"ukrainian_trial": " "}, True, "non-empty reason"),
    ("codex", {}, True, "only for --agent grok"),
    ("grok", {"mode": "workspace-write"}, True, "is read-only"),
    ("grok", {"task_id": None}, True, "needs a --task-id"),
    ("grok", {"pr": 7}, True, "never a review"),
    ("grok", {"review_profile": "ukrainian"}, True, "never a review"),
    *(("grok", {name: value}, True, "never a review") for name, value in (
        ("risk", "low"), ("review_mode", "cross_family"), ("branch", "claude/x"), ("language_lane", "uk"), ("review_id", "r1"),
        ("subject_seat", ["claude"]), ("subject_family", ["anthropic"]), ("trial_role", "review"), ("research_role", "review"))),
    ("grok", {}, False, "only from the CTO seat"),
])
def test_the_ukrainian_trial_is_one_read_only_task_of_the_cto_and_no_review(agent, change, from_cto, rule):
    """Defect class: the door of the trial also lets in writing, a review of record, another seat or an unnamed task."""
    checks.check_ukrainian_trial("grok", TRIAL, from_cto=True)
    checks.check_ukrainian_trial(agent, {}, from_cto=False)  # a task without the flag is none of its business
    with pytest.raises(ValueError, match=f"ukrainian_trial_refused.*{rule}"):
        checks.check_ukrainian_trial(agent, {**TRIAL, **change}, from_cto=from_cto)


@pytest.mark.usefixtures("grok5_open")
def test_only_the_trial_passes_the_language_lock_and_the_fast_lock_holds_in_it():
    """Defect class: the door opens the lock for writing too, or the trial may run a fast variant."""
    ukrainian = {"read_path": ["curriculum/l2-uk-en/a1/x.md"]}
    def admission_of(model: str, options: dict) -> None:
        checks.check_model_admission("grok", model, options["mode"], options, b"brief")

    admission_of(GROK5, {**ukrainian, **TRIAL})
    checks.check_grok_language(GROK5, {**ukrainian, **TRIAL}, kind="ukrainian_review")
    for options in ({**ukrainian, "mode": "read-only"}, {**ukrainian, **TRIAL, "mode": "workspace-write"}):
        with pytest.raises(ValueError, match="GROK_UKRAINIAN_REFUSED"):
            admission_of(GROK5, options)
    with pytest.raises(ValueError, match="FAST_MODEL_REFUSED"):
        admission_of("made-up-fast", TRIAL)


@pytest.mark.parametrize(("initiator", "marker", "cto"), [
    ("claude-cto", None, True), ("claude-cto", "", False), ("claude-cto", "some-task", False), ("claude-infra", None, False),
])
def test_only_the_cto_seat_outside_any_task_counts_as_the_cto(monkeypatch, initiator, marker, cto):
    """Defect class: a dispatched worker names the CTO as initiator and opens the door itself."""
    for name in cto_safe_mode._WORKER_MARKERS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SESSION_SEAT", "cto")  # the environment alone is not enough
    if marker is not None:
        monkeypatch.setenv(sorted(cto_safe_mode._WORKER_MARKERS)[0], marker)
    assert cli._from_cto_seat(SimpleNamespace(initiator=initiator)) is cto


def test_the_trial_stays_on_this_server(sandbox, grok5_open, monkeypatch, capsys):
    """Defect class: another server gets the trial without its flag, so it reads Ukrainian there without the Sources server."""
    from lu_machinery.dispatcher import host_admission
    from tests.dispatcher.conftest import in_process_repo

    in_process_repo(sandbox, monkeypatch)
    monkeypatch.setattr(cli, "_from_cto_seat", lambda _args: True)
    eligible = []

    def plan(_server, **given):
        eligible.append(given["eligible"])
        raise ValueError("planned")

    monkeypatch.setattr(host_admission, "plan_placement", plan)
    order = ["dispatch", "--agent", "grok", "--model", GROK5, "--mode", "read-only", "--task-id", "trial-1", "--initiator", "claude-cto",
             "--prompt", "Read x.", "--dry-run"]
    for extra in ([], ["--ukrainian-trial", "AC-05"]):
        assert cli.main([*order, *extra]) == 2
        assert "planned" in capsys.readouterr().err
    assert eligible == [True, False]


@pytest.mark.usefixtures("grok5_open")
def test_dispatch_itself_refuses_the_trial_to_another_seat(capsys):
    """Defect class: the check of the trial exists, but the dispatch command never asks it."""
    assert cli.main(["dispatch", "--agent", "grok", "--model", GROK5, "--mode", "read-only", "--task-id", "trial-1",
                     "--initiator", "claude-infra", "--ukrainian-trial", "AC-05", "--prompt", "Read x.", "--dry-run"]) == 2
    assert "ukrainian_trial_refused" in capsys.readouterr().err


def test_the_dispatcher_projects_the_sources_server_only_for_the_trial(tmp_path):
    """Defect class: the trial reads Ukrainian without its dictionaries, or every Grok run gets the server."""
    def argv(**options) -> list[str]:
        spec = TaskSpec("trial-1", "grok", GROK5, "high", "read-only", tmp_path, tmp_path / "p", tmp_path / "f", options=options)
        return write_boundary.launcher(spec, Invocation(["/bin/true"], None, {"HOME": str(tmp_path)}, None), tmp_path / "task.json")

    trial, normal = argv(ukrainian_trial="AC-05"), argv()
    assert trial[trial.index("--sources-mcp") + 1] == "grok" and "--sources-mcp" not in normal
    (server,) = tomllib.loads(write_boundary.grok_sources_mcp_config())["mcp_servers"].values()
    assert [server["command"], *server["args"]] == write_boundary.sources_command()

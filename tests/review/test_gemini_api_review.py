"""Neon as a reviewer on the Gemini API credit (#3162): when it is offered, and what its verdict must prove."""

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from lu_machinery.agent_runtime import agy_accounts
from lu_machinery.api import subscriptions
from lu_machinery.dispatcher import gemini_api_relay
from lu_machinery.orchestration import integration_sweep
from lu_machinery.review import contract_canary, record_cf_verdict, reviewer_resolver
from lu_machinery.review.model_catalog import ModelCatalogError, load_model_catalog, validate_catalog
from lu_machinery.review.reviewer_resolver import (
    REVIEW_CANDIDATES,
    REVIEW_LADDERS,
    ResolverInputs,
    evaluate_candidate,
    resolve_reviewer,
)
from lu_machinery.review.role_resolution import resolve_role
from tests.claude_route_accounts import HOST_ACCOUNT

HEAD = "a" * 40
API_A, API_B = "gemini-4-neon-high-api-a", "gemini-4-neon-high-api-b"
AGY = {"gemini-4-neon-high", "gemini-4-neon-high-b"}
FRESH = {"freshness": "fresh", "age_s": 60.0, "stale": False}
WEEK = timedelta(days=7)
FIVE_HOURS_OUT = {"status": "ok", "used_pct": 100.0, "used_pct_exact": 100.0, "reset_passed": False}


def _iso(moment):
    return moment.isoformat().replace("+00:00", "Z")


def _pool(used, elapsed=50.0, *, plan=None, modelled=True, reading="fresh", session=None, reset_known=True):
    """Monitor's own verdict on an AGY pool with ``used`` percent spent after ``elapsed`` percent of its week.

    ``plan`` changes fields of a drain plan bound to this week. A host with one AGY account has no pace ``model`` for it
    (``modelled``), so its row names no start of the week.
    """
    now = datetime.now(UTC)
    reset = _iso(now + WEEK * (1 - elapsed / 100.0)) if reset_known else None
    weekly = {"status": "ok", "used_pct": used, "used_pct_exact": used, "window_minutes": 10080, "resets_at": reset}
    row = {"reading": {"status": reading, "read_at": _iso(now)}, "weekly": weekly, "session": session or {},
           "pace": subscriptions._computed_pace(weekly, now, now)}
    plans = {} if plan is None else {"agy:gemini:b": {
        "window_resets_at": reset, "deadline": None, "after": None, "conserve": False, "cto_reserve_pct": None, **plan}}
    model = {"reset_model": "rolling", "window_hours": 168, "route": {"agent": "agy", "account": "b"}} if modelled else None
    verdict = subscriptions.pool_status(row, pool="agy:gemini:b", plans=plans, now=now, model=model)
    return {**verdict, "used_pct": used if reading == "fresh" else None}


def _in(**delta):
    return _iso(datetime.now(UTC) + timedelta(**delta))


def _week_over(row):
    """The row as it was read, after its week has ended."""
    return {**row, "weekly_resets_at": _in(hours=-1), "window_started_at": _in(hours=-1, days=-7)}


# Every state of one AGY account: its pool row (``m``: the host has a pace model) and whether the account counts as spent.
STATES = {
    "no row": (lambda m: None, False),
    "no reading": (lambda m: subscriptions.pool_status({}) | {"used_pct": None}, False),
    "old reading, used up": (lambda m: _pool(100.0, modelled=m, reading="stale"), False),
    "used up, week over": (lambda m: _week_over(_pool(100.0, modelled=m)), False),
    "ahead, week over": (lambda m: _week_over(_pool(62.0, modelled=m)), False),
    "new week, unused": (lambda m: _pool(0.0, modelled=m, reset_known=False), False),
    "new week, first use": (lambda m: _pool(0.4, 0.2, modelled=m), False),
    "behind its line": (lambda m: _pool(10.0, modelled=m), False),
    "within a point of its line": (lambda m: _pool(50.8, modelled=m), False),
    "ahead of its line": (lambda m: _pool(62.0, modelled=m), False),
    "last day, 6% left": (lambda m: _pool(94.0, 90.0, modelled=m), False),
    "last day, 4% left, ahead": (lambda m: _pool(96.0, 90.0, modelled=m), False),
    "last day, 1.04% left": (lambda m: _pool(98.96, 99.0, modelled=m), False),
    "last day, 0.8% left": (lambda m: _pool(99.2, 99.5, modelled=m), True),
    "used up": (lambda m: _pool(100.0, modelled=m), True),
    "used up, reset unknown": (lambda m: _pool(100.0, modelled=m, reset_known=False), True),
    "five hours used up, week behind": (lambda m: _pool(10.0, modelled=m, session=FIVE_HOURS_OUT), False),
    "five hours used up, week ahead": (lambda m: _pool(62.0, modelled=m, session=FIVE_HOURS_OUT), False),
    "deadline, behind its line": (lambda m: _pool(77.0, 57.0, modelled=m, plan={"deadline": _in(hours=12)}), False),
    "deadline, ahead of its line": (lambda m: _pool(77.0, 57.0, modelled=m, plan={"deadline": _in(days=2)}), False),
    "deadline passed, room left": (lambda m: _pool(77.0, 57.0, modelled=m, plan={"deadline": _in(hours=-1)}), False),
    "plan of another week, ahead": (
        lambda m: _pool(62.0, modelled=m, plan={"conserve": True, "window_resets_at": _in(days=9)}), False),
    "plan of another week, behind": (
        lambda m: _pool(10.0, modelled=m, plan={"conserve": True, "window_resets_at": _in(days=9)}), False),
    "held": (lambda m: _pool(10.0, modelled=m, plan={"conserve": True}), True),
    "held, old reading": (lambda m: _pool(10.0, modelled=m, plan={"conserve": True}, reading="stale"), True),
    "held, week over": (lambda m: _week_over(_pool(10.0, modelled=m, plan={"conserve": True})), False),
}


def _meter(used, status="cool", pool=None):
    """One AGY account as Monitor serves it: its lane row, and apart from it the pool's verdict (``_snapshot``)."""
    return {"status": status, "status_source": "weekly_pace", "remaining_pct": 100.0 - used, **FRESH, "codexbar": {
        "weekly_used_pct": used, "weekly_remaining_pct": 100.0 - used, "weekly_pace_delta_pct": used - 50.0,
        "weekly_resets_at": "2999-01-01T00:00:00Z", **FRESH}, "pool": _pool(used) if pool is None else pool}


ROOM = _meter(10.0)
USED_UP = _meter(100.0, "near_cap")
AHEAD = _meter(62.0, "hot")
HELD = _meter(10.0, pool=_pool(10.0, plan={"conserve": True}))
STILL_COOL = _meter(62.0)  # ahead of its line, but the lane's own status does not say so
# Neon goes first among equal seats, so that the choice shows its route.
OTHERS_BUSY = {"gpt-6.2-sol": 9, "claude-opus-5-6": 9}


@pytest.fixture(autouse=True)
def both_accounts_usable(monkeypatch):
    monkeypatch.setattr(reviewer_resolver, "_agy_account_usable", lambda candidate: True)
    monkeypatch.setattr(agy_accounts, "configured_agy_accounts", lambda *_: ("a", "b"))
    monkeypatch.setattr(agy_accounts, "agy_account_env", lambda label, environ: dict(environ))


def _credit(usd):
    return {"kind": "prepaid_credits", "estimated_remaining_usd": usd}


def _snapshot(a, b, *, credit=(90.0, 90.0), **extra):
    lane_a, lane_b = ({key: value for key, value in row.items() if key != "pool"} for row in (a, b))
    return {
        "generated_at": _iso(datetime.now(UTC)),
        "diagnostics": {"stale": False},
        "agents": {"agy": lane_a, "gemini": lane_a, "opencode": {"status": "unhealthy"}, "google": {"status": "unhealthy"}},
        "agy_accounts": {"agy:gemini:b": {**lane_b, "agy_account": "b"}},
        "pools": {pool: row["pool"] for pool, row in (("agy:gemini", a), ("agy:gemini:b", b)) if "pool" in row},
        "gemini_api_credit": dict(zip("ab", map(_credit, credit), strict=True)),
        **extra,
    }


def _inputs(snapshot, **changes):
    return ResolverInputs(**{
        "author_model": "claude-opus-5-6", "review_profile": "code", "domain": "code", "risk": "critical",
        "routing_snapshot": snapshot, "claude_account": HOST_ACCOUNT, **changes,
    })


def _resolve(snapshot, **changes):
    return resolve_reviewer(_inputs(snapshot, **changes), recent_review_counts=OTHERS_BUSY)


def _sign_in(monkeypatch, *labels):
    def env(label, environ):
        if label not in labels:
            raise agy_accounts.AgyAccountRefused("agy_account_login_missing")
        return dict(environ)

    monkeypatch.setattr(agy_accounts, "agy_account_env", env)


def _offered(resolution):
    return [row.name for row in resolution.trace if row.route == "opencode"]


@pytest.mark.parametrize("host", ["one account", "two accounts, a", "two accounts, b", "a signed out"])
@pytest.mark.parametrize("state", STATES)
def test_every_state_of_an_account_opens_the_paid_route_only_when_it_is_spent(monkeypatch, host, state):
    """Defect class: one state of an account is read wrongly, so paid credit is spent although it may have room, or a
    spent account never opens the route. The other account of the host is used up; the lane rows always show room."""
    build, spent = STATES[state]
    row = {key: value for key, value in ROOM.items() if key != "pool"}
    if (pool := build(host != "one account")) is not None:
        row["pool"] = pool
    snapshot = _snapshot(row, USED_UP) if host in ("one account", "two accounts, a") else _snapshot(USED_UP, row)
    if host == "one account":
        monkeypatch.setattr(agy_accounts, "configured_agy_accounts", lambda *_: ("a",))
        _sign_in(monkeypatch, "a")
        del snapshot["agy_accounts"], snapshot["pools"]["agy:gemini:b"]
    elif host == "a signed out":
        _sign_in(monkeypatch, "b")
    assert _offered(_resolve(snapshot)) == ([API_A, API_B] if spent else [])


def test_no_signed_in_account_does_not_open_the_paid_route(monkeypatch):
    """Defect class: a lost sign-in, which somebody must repair, is read as a used-up subscription and billed."""
    _sign_in(monkeypatch)
    assert not _offered(_resolve(_snapshot(USED_UP, USED_UP)))


@pytest.mark.parametrize(("a", "b"), [
    (USED_UP, USED_UP), (HELD, HELD), (HELD, USED_UP),
])
@pytest.mark.parametrize("profile", ["code", "infra", "ukrainian"])
def test_neon_reviews_on_the_api_credit_once_both_agy_pools_are_spent(a, b, profile):
    """Defect class: both subscription pools are used up or held, and Neon's review still goes to them or to nobody;
    or the choice does not say which route and account pay."""
    resolution = _resolve(_snapshot(a, b), review_profile=profile,
                          risk="high" if profile == "ukrainian" else "critical")  # Ukrainian has no critical tier
    assert resolution.selected.name == API_A, [(row.name, row.status, row.reason) for row in resolution.trace]
    assert "--agent opencode --provider gemini-a --model gemini-4-neon-high" in resolution.selected.invocation
    assert "bills the Gemini API credit of gemini-a" in resolution.substitution_note
    assert not {row.name for row in resolution.trace if row.name in AGY and row.status != "excluded"}


@pytest.mark.parametrize(("a", "b"), [
    (ROOM, ROOM), (ROOM, USED_UP), (USED_UP, ROOM), (ROOM, AHEAD), (AHEAD, AHEAD), (USED_UP, AHEAD),
    (STILL_COOL, STILL_COOL), ({}, USED_UP), (USED_UP, {}),
    ({"status": "unhealthy"}, {"status": "unhealthy"}),
    # Monitor calls a merely rate-limited lane hot, and keeps a dollar estimate after a failed probe.
    (USED_UP, {**ROOM, "status": "hot", "runtime": {"headroom_blocked": True}}),
    (USED_UP, {"status": "near_cap", "status_source": "ledger_burn", "remaining_pct": 0.0,
               "pool": {"status": "unknown", "pace_reason": "no_reading", "stale": False, "used_pct": None}}),
])
def test_the_api_credit_is_not_offered_while_a_pool_may_have_room(a, b):
    """Defect class: paid credit is spent although one subscription pool has room, also when it is only ahead of its
    even line, reads unknown or expired, or is only unhealthy or rate-limited for the moment."""
    resolution = _resolve(_snapshot(a, b))
    assert not [row.name for row in resolution.trace if row.route == "opencode"]


@pytest.mark.parametrize("profile", ["code", "ukrainian"])
@pytest.mark.parametrize(("default", "a", "b"), [("b", ROOM, USED_UP), ("a", USED_UP, ROOM)])
def test_an_account_the_default_does_not_name_still_counts(monkeypatch, default, a, b, profile):
    """Defect class: only the account an unpinned seat would draw by default is read, so credit is spent although
    the other account of this host has room."""
    monkeypatch.setattr(agy_accounts, "resolve_dispatch_agy_account", lambda explicit=None, **_: (explicit or default, ""))
    monkeypatch.setattr(reviewer_resolver, "bind_agy_review_account", lambda candidate, snapshot: candidate)
    resolution = _resolve(_snapshot(a, b), review_profile=profile, risk="high")
    assert not [row.name for row in resolution.trace if row.route == "opencode"]


def test_an_account_this_host_is_not_signed_in_to_does_not_count(monkeypatch):
    """Defect class: an account no review can run on here keeps the credit closed for good."""
    _sign_in(monkeypatch, "a")
    assert _resolve(_snapshot(USED_UP, ROOM)).selected.name == API_A


def test_a_review_pair_names_the_paying_account():
    """Defect class: a pair of reviewers includes the paid seat, but its record does not say which account pays."""
    commits = (("1" * 40, "google"), ("2" * 40, "anthropic"), ("3" * 40, "openai"))
    resolution = _resolve(_snapshot(USED_UP, USED_UP), author_commits=commits, exact_head="3" * 40, risk="high",
                          author_model=None, author_families=frozenset({"google", "anthropic", "openai"}),
                          review_profile="infra", domain="infra")
    assert API_A in {seat.name for seat in resolution.quorum}, resolution.fail_closed_reason
    assert "bills the Gemini API credit of gemini-a" in resolution.substitution_note


@pytest.mark.parametrize("old", [{"diagnostics": {"stale": True}}, {"generated_at": "2026-12-01T00:00:00Z"}])
@pytest.mark.parametrize("meter", [USED_UP, HELD])
def test_an_old_snapshot_offers_no_api_credit(old, meter):
    """Defect class: a snapshot that Monitor itself calls stale, or a saved one, decides that paid credit is spent,
    also by a plan's hold that may have ended since."""
    resolution = _resolve({**_snapshot(meter, meter), **old})
    assert not [row.name for row in resolution.trace if row.route == "opencode"]


@pytest.mark.parametrize("meter", [ROOM, USED_UP])
def test_no_caller_can_name_a_paid_seat(meter):
    """Defect class: a pin, or a ladder that contains the seat, spends paid credit past the automatic choice."""
    pinned = _resolve(_snapshot(meter, meter), pinned_candidate=API_A, pressure_override_reason="test")
    assert pinned.selected is None and "only the automatic choice" in pinned.fail_closed_reason
    ladder = ((REVIEW_CANDIDATES[API_A], REVIEW_CANDIDATES["gemini-4-neon-high"]),)
    own = resolve_reviewer(_inputs(_snapshot(meter, meter)), ladder=ladder, recent_review_counts=OTHERS_BUSY)
    assert {row.name for row in own.trace} == {"gemini-4-neon-high"}


def test_only_the_automatic_choice_offers_the_api_credit():
    """Defect class: a caller with its own ladder, which hands on a seat and a model but no account, gets a seat
    whose account it then drops."""
    spent = _inputs(_snapshot(USED_UP, USED_UP))
    own = resolve_reviewer(spent, ladder=REVIEW_LADDERS["critical"], recent_review_counts=OTHERS_BUSY)
    assert not [row.name for row in own.trace if row.route == "opencode"]
    assert not {seat.name for ladder in REVIEW_LADDERS.values() for rung in ladder for seat in rung} & {API_A, API_B}


@pytest.mark.parametrize(("credit", "chosen"), [
    ((4.99, 90.0), API_B), ((None, 13.0), API_B), ((5.0, 12.99), None), ((4.99, None), None), ((None, None), None),
])
def test_an_account_without_known_credit_is_not_offered(credit, chosen):
    """Defect class: a review is offered on an account whose credit is used up or unknown, where the same key bills
    the paid balance; or Neon is lost although its nearly spent subscription seat can still run."""
    nearly = _meter(99.2, "hot")
    resolution = _resolve(_snapshot(nearly, nearly, credit=credit))
    if chosen:
        assert resolution.selected.name == chosen
    else:
        assert resolution.selected.name in AGY
        assert "opencode_endpoint_" in next(row.reason for row in resolution.trace if row.name == API_A)


def test_the_other_lanes_that_share_a_name_do_not_decide_the_seats_health():
    """Defect class: DeepSeek's ``opencode`` lane or the ``google`` family row marks the API seat down (or up)."""
    result = evaluate_candidate(REVIEW_CANDIDATES[API_A], _inputs(_snapshot(ROOM, ROOM)))
    assert (result.status, result.health) == ("eligible", None), result.reason
    role = resolve_role("legacy_reviewers", purpose="inspect", health={"opencode": "unhealthy", "google": "unhealthy"})
    assert {row.route_name: row.health for row in role.candidates if row.transport == "opencode"} == {
        "api_a": "unknown", "api_b": "unknown"}


def test_the_route_keeps_every_other_gate(monkeypatch):
    """Defect classes: the new route lets Neon review its own family's work, the code that runs this very seat, or a
    private repository's change, which its dispatch refuses."""
    seat, spent = REVIEW_CANDIDATES[API_A], _snapshot(USED_UP, USED_UP)
    own = evaluate_candidate(seat, _inputs(spent, author_model="gemini-4-neon-high"))
    assert own.status == "excluded" and "same family" in own.reason
    for path in ("lu_machinery/dispatcher/providers/opencode.py", "lu_machinery/dispatcher/gemini_api_relay.py"):
        assert API_A not in _eligible(_inputs(spent, owned_paths=(path,)))
        assert "gemini-4-neon-high" in _eligible(_inputs(_snapshot(ROOM, ROOM), owned_paths=(path,)))
    from lu_machinery.dispatcher import agy_sandbox

    monkeypatch.setattr(agy_sandbox, "private_repository", lambda slug: slug == "fixture/private")
    for structural in (False, True):
        hidden = evaluate_candidate(seat, _inputs(spent, repository="fixture/private", structural=structural))
        assert hidden.status == "excluded" and "private repository" in hidden.reason
    assert evaluate_candidate(seat, _inputs(spent, repository="fixture/public")).status == "eligible"


def _eligible(inputs):
    return {row.name for row in resolve_reviewer(inputs, recent_review_counts=OTHERS_BUSY).trace
            if row.status in ("eligible", "selected")}


@pytest.mark.parametrize("change", [
    {"participant": "deepseek"}, {"adapter_transport": "acp"}, {"sealed_executable": "elsewhere.py"},
    {"invocation": "x dispatch --agent opencode --provider openrouter --model gemini-4-neon-high"},
    {"invocation": "x dispatch --agent opencode --model gemini-4-neon-high"},
    {"transport": "agy"}, {"route": "cursor"},
])
def test_a_seat_with_another_identity_is_no_gemini_api_reviewer(change):
    """Defect class: a Gemini review is admitted on a harness, endpoint or account no proof exists for."""
    seat = replace(REVIEW_CANDIDATES[API_A], **change)
    assert evaluate_candidate(seat, _inputs(_snapshot(ROOM, ROOM))).status == "excluded"


def test_the_catalog_refuses_gemini_reviews_on_any_third_route():
    """Defect class: a catalog edit gives Gemini a review seat on a route without the model proof."""
    from copy import deepcopy

    from lu_machinery.review.role_resolution import expanded_legacy_view

    catalog = deepcopy(expanded_legacy_view(load_model_catalog()))
    validate_catalog(deepcopy(catalog))
    catalog["review_candidates"][API_A]["route"] = "cursor"
    with pytest.raises(ModelCatalogError, match=r"requires the native AGY route .* or the Gemini API route"):
        validate_catalog(catalog)


def test_the_api_route_is_no_council_seat_and_needs_no_paid_canary():
    """Defect classes: the council's role resolution offers the paid review route, or every release must buy a
    canary run on it."""
    council = resolve_role("designated_authorities", purpose="inspect")
    assert "opencode" not in {row.transport for row in council.candidates}
    assert contract_canary.required_routes() == ("agy", "claude", "codex")


EVIDENCE = {"model": "gemini-4-neon", "requests": 2, "refused": 0, "answered": 2, "attested": 2,
            "statuses": {"200": 2}, "model_versions": ["gemini-4-neon"]}


def _task(**changes):
    boundary = {"status": "ran", "canary_passed": True, "gemini_api": EVIDENCE}
    return {"agent": "opencode", "provider": "gemini-a", "model": "gemini-4-neon-high", "review_profile": "code",
            "write_boundary": boundary, **changes}


def _boundary(**changes):
    return {"write_boundary": {**_task()["write_boundary"], **changes}}


def test_the_recorder_accepts_the_attested_run_as_its_own_seat():
    """Defect class: a review on account a's credit is qualified by account b's seat, or not at all."""
    assert gemini_api_relay.refusal(EVIDENCE) is None
    assert record_cf_verdict.reviewer_identity(_task()) == ("gemini-4-neon-high", "google")
    for provider, names in {"gemini-a": [API_A], "gemini-b": [API_B], "deepseek": [], None: []}.items():
        seats = record_cf_verdict._review_candidates(_task(provider=provider), "gemini-4-neon-high")
        assert [seat.name for seat in seats] == names


@pytest.mark.parametrize("changes", [
    {"write_boundary": None}, _boundary(gemini_api=None), _boundary(status="refused"), _boundary(canary_passed=False),
    _boundary(gemini_api={**EVIDENCE, "attested": 1}),
    _boundary(gemini_api={**EVIDENCE, "model_versions": ["gemini-4-hydrogen"]}),
    {"provider": "openrouter"}, {"provider": ["gemini-a"]}, {"provider": None},
])
def test_a_verdict_without_the_relays_model_proof_is_refused(changes):
    """Defect class: a verdict is recorded for Neon although nothing outside the run shows which model answered."""
    with pytest.raises(record_cf_verdict.RecordError, match="unattested"):
        record_cf_verdict.reviewer_identity(_task(**changes))


@pytest.mark.parametrize("agent", ["opencode", "codex"])
def test_the_recorder_reads_the_captured_sources_calls_of_an_api_review(tmp_path, agent):
    """Defect class: a Ukrainian verdict on the API route cannot be checked against its Sources results, or an agent
    without a captured trace borrows the trust given to one."""
    nonce, logs = "a" * 32, tmp_path / "logs"
    logs.mkdir()
    capture = json.dumps({"tool": "verify_word", "arguments": {"word": "щодня"},
                          "result": {"content": [{"type": "text", "text": "щодня adv"}]}}).encode() + b"\n"
    (logs / f"review.{nonce}.sources.jsonl").write_bytes(capture)
    sources = {"completed": 1, "capture_sha256": hashlib.sha256(capture).hexdigest()}
    task = _task(agent=agent, run_nonce=nonce, **_boundary(sources=sources))
    if agent == "opencode":
        events = record_cf_verdict._retained_relay_sources(task, "review", tmp_path)
        assert [(event["tool"], event["arguments"]) for event in events] == [("verify_word", {"word": "щодня"})]
    else:
        with pytest.raises(record_cf_verdict.RecordError, match="unverified retained Sources capture"):
            record_cf_verdict._retained_relay_sources(task, "review", tmp_path)


def _verdict(index, *, route=None, coverage=None, author="claude-opus-5-6"):
    body = record_cf_verdict.build_comment(
        sha=HEAD, task_id=f"review-{index}", started="2026-12-25T09:00:00.000000Z", verdict="APPROVED",
        model="gemini-4-neon-high", family="google", reply="VERDICT: APPROVED", review_profile="ukrainian",
        sources_mcp_call_count=3, author_models=[author], route=route,
        denominator=coverage and ("card-a", "card-b"), coverage=coverage)
    return {"url": f"https://github.com/org/repo/pull/77#issuecomment-{index}", "body": body, "user": {"login": "fleet"},
            "author_association": "MEMBER", "created_at": "2026-12-25T10:00:00Z", "updated_at": "2026-12-25T10:00:00Z"}


@pytest.mark.parametrize(("routes", "harness"), [
    ((None,), "agy"), (("opencode",), "opencode"), (("opencode", None), "agy,opencode"),
])
def test_a_ukrainian_receipt_names_the_route_each_google_review_ran_on(routes, harness):
    """Defect class: with two Google routes the receipt of an approved Ukrainian change is refused, also for a
    verdict recorded before there were two, or it names a harness no review ran on."""
    items = [("card-a",), ("card-b",)] if len(routes) > 1 else [None]
    comments = [_verdict(index, route=route, coverage=coverage, author="gpt-6.2-sol")
                for index, (route, coverage) in enumerate(zip(routes, items, strict=True))]
    result = integration_sweep.contributing_ukrainian_chunks(comments, HEAD, "fleet")
    assert result["refused"] is None
    assert [(seat["family"], seat["harness"]) for seat in result["seats"]] == [("google", harness)]


def test_a_verdicts_route_cannot_be_changed_or_borrowed():
    """Defect class: a verdict's readable text and its marker name different routes, or another family's verdict
    claims the Gemini route."""
    body = _verdict(0, route="opencode")["body"]
    assert integration_sweep.parse_marker(body)["route"] == "opencode"
    for changed in (body.replace("Reviewer route: opencode\n", ""), body.replace(" route=opencode -->", " -->"),
                    body.replace("gemini-4-neon-high", "gpt-6.2-sol").replace("google", "openai")):
        assert integration_sweep.parse_marker(changed) is None


@pytest.mark.parametrize(("task", "family", "route"), [
    ({"agent": "opencode"}, "google", "opencode"), ({"agent": "agy"}, "google", None),
    ({"agent": "opencode"}, "deepseek", None),
])
def test_only_a_neon_review_on_the_api_credit_names_its_route(task, family, route):
    """Defect class: a published verdict hides that the API credit paid for it, or an older verdict of another
    OpenCode model no longer matches what was published."""
    assert record_cf_verdict._named_route(task, family) == route

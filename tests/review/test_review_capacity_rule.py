"""#10016: approved review allowance rule and operational snapshot boundary."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from lu_machinery.fleet import credit_lane
from lu_machinery.review import closeout_cli
from lu_machinery.review.capacity import review_capacity, review_capacity_action
from lu_machinery.review.reviewer_resolver import ResolverInputs, resolve_reviewer
from tests.claude_route_accounts import HOST_ACCOUNT
from tests.helpers import current_sol

CURRENT_SOL = current_sol()


def snapshot(*, remaining=54, short=96, stale=False, **lane):
    """Isolate the native Claude meter with its separate AGY alternative unavailable."""
    return {
        "diagnostics": {"stale": stale, "records_loaded": 5},
        "agents": {
            "agy": {"status": "unhealthy"},
            "claude": {
                "status": "hot",
                "status_source": "weekly_pace",
                "remaining_pct": remaining,
                "codexbar": {
                    "weekly_remaining_pct": remaining,
                    "primary_remaining_pct": short,
                    "weekly_pace_delta_pct": 9,
                    "will_last_to_reset": False,
                },
                **lane,
            },
        },
    }


def inputs(data):
    return ResolverInputs(author_model=CURRENT_SOL, risk="critical", language_lane=True, routing_snapshot=data, claude_account=HOST_ACCOUNT)


def test_c6b_pace_only_selects_opus_without_attesting_missing_health():
    result = resolve_reviewer(inputs(snapshot()))
    assert result.selected.concrete_model == "claude-opus-5-5"
    # Known allowance does not manufacture verified route health.
    assert result.selected.health != "healthy"
    assert result.selected.capacity.pressure == 9


@pytest.mark.parametrize("key", ["claude", "claude-opus-5-5", "anthropic"])
@pytest.mark.parametrize("status", ["hot", " HOT ", "near_cap"])
@pytest.mark.parametrize("remaining", [54, 1])
def test_capacity_uses_the_same_supported_aliases_as_health(key, status, remaining):
    data = snapshot(remaining=remaining, status=status)
    record = data["agents"].pop("claude")
    data["agents"][key] = record
    result = resolve_reviewer(inputs(data))
    opus = next(item for item in result.trace if item.name == "claude-opus-5-5")
    assert opus.capacity.remaining_pct == remaining
    assert opus.capacity.near_cap is (remaining == 1)
    if remaining == 1:
        assert result.selected is None
    else:
        assert result.selected.name == "claude-opus-5-5"
        assert result.selected.health is None
        assert result.selected.capacity.pressure == 9


def test_model_health_alias_cannot_hide_canonical_seat_exhaustion():
    data = snapshot(remaining=1)
    data["agents"]["claude-opus-5-5"] = {"status": "cool", "health": {"healthy": True}}
    result = resolve_reviewer(inputs(data))
    assert result.selected is None
    opus = next(item for item in result.trace if item.name == "claude-opus-5-5")
    assert opus.capacity.remaining_pct == 1 and opus.capacity.near_cap


@pytest.mark.parametrize("weekly,short", [(1, 96), (54, 1), (0, 96), (54, 0)])
def test_tightest_allowance_at_or_below_reserve_excludes(weekly, short):
    result = resolve_reviewer(inputs(snapshot(remaining=weekly, short=short)))
    assert result.selected is None
    opus = next(item for item in result.trace if item.name == "claude-opus-5-5")
    assert opus.health == "near_cap"
    if min(weekly, short) == 0:
        assert opus.reason == opus.capacity.hard_reason == "Review allowance exhausted (0% remaining)"
    else:
        assert "near cap" in opus.reason


def test_credit_policy_threshold_does_not_set_the_claude_near_cap(monkeypatch):
    """Defect class (#2216): the Codex credit-period trigger hid a Claude account with allowance left.

    The claude lane's near cap is the one subscription value (1% remaining), whatever
    ``near_cap_remaining_pct`` says; 54% remaining stays eligible under a 55% trigger.
    """
    policy = replace(credit_lane.load_policy(), near_cap_remaining_pct=55)
    monkeypatch.setattr(credit_lane, "load_policy", lambda: policy)
    selected = resolve_reviewer(inputs(snapshot())).selected
    assert selected is not None and selected.concrete_model == "claude-opus-5-5"
    assert not selected.capacity.near_cap


def test_capacity_reads_one_fresh_policy_per_call(monkeypatch):
    policy = credit_lane.load_policy()
    policies = iter([
        replace(policy, near_cap_remaining_pct=10, credit_max_age_s=30),
        replace(policy, near_cap_remaining_pct=20, credit_max_age_s=60),
    ])
    reads = []

    def load_policy():
        value = next(policies)
        reads.append(value)
        return value

    monkeypatch.setattr(credit_lane, "load_policy", load_policy)
    record = {"remaining_pct": 15, "codexbar": {"freshness": "fresh", "age_s": 45}}
    first = review_capacity(record, {"stale": False}, lane="codex")
    second = review_capacity(record, {"stale": False}, lane="codex")
    assert len(reads) == 2
    assert first.freshness == credit_lane.STALE and not first.near_cap
    assert second.freshness == credit_lane.FRESH and second.near_cap


@pytest.mark.parametrize("data", [snapshot(stale=True, remaining=0), {"agents": {"claude": {"status": "near_cap"}}}])
def test_stale_or_missing_allowance_is_advisory_and_recorded(data):
    result = resolve_reviewer(inputs(data))
    assert result.selected.concrete_model == "claude-opus-5-5"
    assert result.selected.health is None
    capacity = review_capacity(data["agents"]["claude"], data.get("diagnostics"), lane="claude")
    assert capacity.freshness in {credit_lane.STALE, credit_lane.UNKNOWN}
    assert capacity.fallback_reason
    assert not capacity.near_cap


def test_stale_zero_allowance_does_not_exclude_the_grok_reviewer():
    """A stale routing snapshot cannot turn a zero allowance into a hard exclusion."""
    data = snapshot(stale=True, status="unhealthy")
    data["agents"]["grok"] = {"remaining_pct": 0.0, "freshness": "fresh", "age_s": 30}
    request = replace(inputs(data), language_lane=False)

    selected = resolve_reviewer(request).selected

    assert selected.name == "grok-4.7-native"
    assert selected.capacity.remaining_pct == 0
    assert selected.capacity.freshness == credit_lane.STALE
    assert selected.capacity.hard_reason is None


def test_pool_verdict_closure_excludes_the_grok_reviewer_without_a_lane_pool_pace():
    """Defect class: the resolver reads a drain-plan closure only from the lane record, so Monitor's
    budget-config fallback (lane record without ``pool_pace``, closure only in ``pools``) lets a
    conserved Grok pool's seat be selected (#2439).
    """
    data = snapshot(status="unhealthy")
    data["agents"]["grok"] = {"remaining_pct": 50.0, "freshness": "fresh", "age_s": 30}
    assert resolve_reviewer(replace(inputs(data), language_lane=False)).selected.name == "grok-4.7-native"

    data["pools"] = {"grok": {"pool": "grok", "conserve": True, "status": "near_cap", "target_reason": "plan"}}
    result = resolve_reviewer(replace(inputs(data), language_lane=False))

    assert result.selected is None or result.selected.name != "grok-4.7-native"
    [grok] = [row for row in result.trace if row.name == "grok-4.7-native"]
    assert grok.status == "excluded" and "conserve" in (grok.reason or "")


def test_pace_pressure_does_not_rank_reviewers():
    data = snapshot()
    data["agents"]["codex"] = {"status": "cool", "remaining_pct": 40}
    request = ResolverInputs(author_model="grok-4.7", risk="critical", routing_snapshot=data, claude_account=HOST_ACCOUNT)
    baseline = resolve_reviewer(request).selected
    data["agents"]["claude"]["codexbar"]["weekly_pace_delta_pct"] = 90
    assert resolve_reviewer(request).selected.name == baseline.name
    assert resolve_reviewer(request).selected.selection_score == baseline.selection_score
    assert resolve_reviewer(inputs(data)).selected.concrete_model == "claude-opus-5-5"


def test_10016_usage_snapshot_does_not_rank_reviewers():
    data = snapshot(remaining=80, status="cool", health={"healthy": True})
    data["agents"]["claude"]["codexbar"]["weekly_pace_delta_pct"] = 1
    result = resolve_reviewer(ResolverInputs(author_model="grok-4.7", risk="critical", routing_snapshot=data, claude_account=HOST_ACCOUNT))

    # REVIEW-ROTATION-GROK-1127: tied recent counts break by catalog order (Sol before Opus),
    # never by usage pace; both remain eligible with identical workload/inflight/failure prefixes.
    assert result.selected.concrete_model == CURRENT_SOL
    assert result.selected.capacity.remaining_pct is None
    assert result.selected.capacity.freshness == credit_lane.UNKNOWN
    opus = next(item for item in result.trace if item.name == "claude-opus-5-5")
    assert opus.status == "eligible"
    assert opus.health == "healthy"
    assert result.selected.selection_score[:-2] == opus.selection_score[:-2]


@pytest.mark.parametrize(
    "lane,reason",
    [
        ({"runtime": {"headroom_blocked": True}}, "runtime headroom blocked"),
        ({"scheduler": {"capacity_exhausted": True, "active_reserved_input_bytes": 900}}, "concurrency"),
        ({"scheduler": {"circuit_open": True}}, "circuit"),
        ({"health": {"healthy": False}}, "unhealthy"),
    ],
)
def test_sole_reviewer_distinguishes_usage_forecasts_from_operational_failures(lane, reason):
    data = snapshot(**lane)
    assert (resolve_reviewer(inputs(data)).selected is None) is bool(reason)
    blocked, cause = review_capacity_action("claude", data["agents"]["claude"], data["diagnostics"], "claude-opus-5-5")
    assert blocked is bool(reason)
    assert reason in cause


def test_active_reservation_still_excludes_sole_bucket():
    assert resolve_reviewer(inputs(snapshot()), excluded_quota_buckets=frozenset({"claude"})).selected is None


def run_cli(tmp_path, capsys, *extra):
    result = closeout_cli.main(
        [
            "--state-file",
            str(tmp_path / "state.json"),
            "resolve-reviewer",
            "--author-model",
            CURRENT_SOL,
            "--risk",
            "critical",
            "--owned-path",
            "ordinary.py",
            "--language-lane",
            *extra,
        ]
    )
    return result, json.loads(capsys.readouterr().out)


def test_same_snapshot_bytes_live_and_file_select_identically(tmp_path, capsys, monkeypatch):
    raw = json.dumps(snapshot()).encode()
    reads = []

    def read(**kwargs):
        reads.append(kwargs)
        return json.loads(raw)

    monkeypatch.setattr(credit_lane, "read_routing_budget", read)
    live_code, live = run_cli(tmp_path, capsys)
    path = tmp_path / "snapshot.json"
    path.write_bytes(raw)
    file_code, explicit = run_cli(tmp_path, capsys, "--routing-snapshot-file", str(path))
    assert live_code == file_code == 0
    assert live["selected"] == explicit["selected"]
    assert live["trace"] == explicit["trace"]
    assert reads == [{"timeout": 8.0}]
    assert live["routing_snapshot"] == {"source": "live", "freshness": "fresh", "fallback_reason": None}
    assert explicit["routing_snapshot"]["source"] == "file"


def test_differing_file_wins_without_live_read(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(
        credit_lane, "read_routing_budget", lambda **_: pytest.fail("explicit file must bypass live read")
    )
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(snapshot(remaining=0)))
    code, result = run_cli(tmp_path, capsys, "--routing-snapshot-file", str(path))
    assert code == 1 and result["selected"] is None
    assert result["routing_snapshot"]["source"] == "file"


@pytest.mark.parametrize(
    "data,freshness,reason",
    [
        (None, "unknown", "live routing snapshot unavailable"),
        (snapshot(stale=True), "stale", "routing-budget snapshot is stale"),
    ],
)
def test_live_fallback_receipt(tmp_path, capsys, monkeypatch, data, freshness, reason):
    monkeypatch.setattr(credit_lane, "read_routing_budget", lambda **_: data)
    code, result = run_cli(tmp_path, capsys)
    assert code == 0
    assert result["routing_snapshot"] == {"source": "live", "freshness": freshness, "fallback_reason": reason}
    assert result["selected"]["health"] is None


def test_unreadable_policy_keeps_retained_reserve(monkeypatch):
    monkeypatch.setattr(credit_lane, "load_policy", lambda: (_ for _ in ()).throw(ValueError("unreadable")))
    assert review_capacity({"remaining_pct": 10}, {"stale": False}, lane="codex").near_cap
    assert not review_capacity({"remaining_pct": 11}, {"stale": False}, lane="codex").near_cap


@pytest.mark.parametrize("remaining,expected_blocked", [(1, True), (2, False)])
def test_unreadable_policy_dispatch_keeps_retained_reserve(monkeypatch, remaining, expected_blocked):
    monkeypatch.setattr(credit_lane, "load_policy", lambda: (_ for _ in ()).throw(ValueError("unreadable")))
    data = snapshot(remaining=remaining)
    blocked, reason = review_capacity_action(
        "claude", data["agents"]["claude"], data["diagnostics"], "claude-opus-5-5"
    )
    assert blocked is expected_blocked
    assert reason == ("near_cap (1% remaining)" if expected_blocked else "")


def test_legacy_normalization_keeps_writer_policy_but_review_ignores_hot():
    from lu_machinery.review.reviewer_resolver import normalize_routing_snapshot

    data = {"claude": "hot", "codex": "healthy"}
    assert normalize_routing_snapshot(data) == {"claude": "near_cap", "codex": "healthy"}
    result = resolve_reviewer(ResolverInputs(author_model="grok-4.7", risk="critical", routing_snapshot=data, claude_account=HOST_ACCOUNT))
    assert result.selected.concrete_model == CURRENT_SOL
    assert next(item for item in result.trace if item.concrete_model == "claude-opus-5-5").status == "eligible"


def test_need_login_lane_is_excluded_without_failing_snapshot_resolution():
    """Defect class (#1893): a producer-emitted need_login status on one lane raises in
    normalize_routing_snapshot and fails whole-snapshot reviewer resolution instead of
    excluding only that lane."""
    from lu_machinery.review.reviewer_resolver import normalize_routing_snapshot

    # Every status the routing endpoint can place in agents.<route>.status has a defined disposition.
    expected_dispositions = {
        "cool": "healthy",
        "pre_launch": "healthy",
        "warm": "degraded",
        "hot": "near_cap",
        "near_cap": "near_cap",
        "unknown": None,
        "unavailable": None,
        "need_login": "unhealthy",
    }
    for status, expected in expected_dispositions.items():
        normalized = normalize_routing_snapshot({"agents": {"cursor": {"status": status}}})
        if expected is None:
            assert normalized == {}
        else:
            assert normalized == {"cursor": expected}

    # Out-of-vocabulary statuses (including non-lane sub-object statuses) still fail closed.
    for invalid in ("stale", "ok", "fresh", "not-a-health-status"):
        with pytest.raises(ValueError, match="unsupported health status"):
            normalize_routing_snapshot({"agents": {"cursor": {"status": invalid}}})

    # Producer-shaped snapshot with Cursor NEED_LOGIN and healthy=True must still resolve other lanes.
    data = {
        "diagnostics": {"stale": False, "records_loaded": 5},
        "agents": {
            "claude": {"status": "cool", "health": {"healthy": True}},
            "codex": {"status": "cool", "health": {"healthy": True}},
            "agy": {"status": "cool", "health": {"healthy": True}},
            "grok": {
                "status": "need_login",
                "login_state": "NEED_LOGIN",
                "probe_state": "NEED_LOGIN",
                "health": {"healthy": True},
            },
        },
    }
    assert normalize_routing_snapshot(data)["grok"] == "unhealthy"
    assert normalize_routing_snapshot({"cursor": "need_login"}) == {"cursor": "unhealthy"}

    result = resolve_reviewer(
        ResolverInputs(
            author_model="gemini-4-neon-high",
            review_profile="infra",
            domain="infra",
            risk="high",
            routing_snapshot=data,
            claude_account=HOST_ACCOUNT,
        ),
        recent_review_counts={},
    )
    assert result.fail_closed_reason is None
    assert result.selected is not None
    assert result.selected.route != "grok"
    grok_trace = next(item for item in result.trace if item.route == "grok")
    assert grok_trace.status == "excluded"
    assert grok_trace.health == "unhealthy"
    assert grok_trace.reason == "NEED_LOGIN"

    # Even a status-only need_login record (without login_state/probe_state) excludes only Grok.
    minimal = {
        "diagnostics": {"stale": False, "records_loaded": 5},
        "agents": {
            "claude": {"status": "cool", "health": {"healthy": True}},
            "codex": {"status": "cool", "health": {"healthy": True}},
            "grok": {"status": "need_login", "health": {"healthy": True}},
        },
    }
    minimal_result = resolve_reviewer(
        ResolverInputs(
            author_model="gemini-4-neon-high",
            review_profile="infra",
            domain="infra",
            risk="high",
            routing_snapshot=minimal,
            claude_account=HOST_ACCOUNT,
        ),
        recent_review_counts={},
    )
    assert minimal_result.fail_closed_reason is None
    assert minimal_result.selected is not None
    assert minimal_result.selected.route != "grok"
    minimal_grok = next(item for item in minimal_result.trace if item.route == "grok")
    assert minimal_grok.status == "excluded"
    assert minimal_grok.health == "unhealthy"


@pytest.mark.parametrize(
    "record,reason",
    [
        ({"eligible": False}, "ineligible"),
        ({"login_state": "NEED_LOGIN"}, "NEED_LOGIN"),
        ({"probe_state": "NEED_LOGIN"}, "NEED_LOGIN"),
        ({"status": "unhealthy"}, "unhealthy"),
        ({"circuit_open": True}, "circuit"),
        ({"runtime": {"circuit_open": True}}, "circuit"),
    ],
)
def test_existing_admission_hard_blocks(record, reason):
    blocked, cause = review_capacity_action("claude", record, None, "claude-opus-5-5")
    assert blocked and reason in cause


def test_sole_pace_only_reviewer_cannot_exceed_durable_reservation_limits(tmp_path):
    from lu_machinery.fleet_comms.routing_reservations import (
        RoutingReservationLedger,
        RoutingReservationRequest,
        RoutingReservationUnavailable,
        RoutingSelection,
    )

    reads = []

    def select(_context):
        data = snapshot()
        reads.append(data)
        result = resolve_reviewer(inputs(data))
        selected = result.selected
        assert selected.concrete_model == "claude-opus-5-5"
        return RoutingSelection(
            candidate=selected.name,
            route=selected.route,
            model=selected.concrete_model,
            family=selected.family,
            quota_bucket=selected.quota_bucket,
            credential_bucket=selected.credential_bucket,
            quota_limit=selected.quota_limit,
            credential_limit=selected.credential_limit,
            policy_version=result.policy_version,
            quota_snapshot=data,
        )

    selected = select(None)
    reads.clear()
    limit = min(selected.quota_limit, selected.credential_limit)
    assert limit > 0
    with RoutingReservationLedger(root=tmp_path / "fleet") as ledger:
        for index in range(limit + 1):
            request = RoutingReservationRequest(
                authority_key=f"head-{index}",
                idempotency_key=f"request-{index}",
                initiator="codex",
                author_model=CURRENT_SOL,
                author_family="openai",
                requested_role="formal-review",
                requested_profile="code",
                requested_risk="critical",
                route_mode="auto",
                estimated_input_bytes=100,
            )
            if index < limit:
                assert ledger.reserve_selection(request, select).reservation_id
            else:
                with pytest.raises(RoutingReservationUnavailable, match=r"(credential|quota)_bucket_exhausted"):
                    ledger.reserve_selection(request, select)
    assert len(reads) == limit + 1


# --- #10619: resolve-reviewer judges claude seats on the account a claude dispatch runs as ---


def _account_row(left):
    window = {"left_pct": left, "resets_at": None, "pace": None, "pace_delta_pct": None, "leftover_pct": None}
    return {
        "session5h": dict(window, left_pct=100.0),
        "weekly": window,
        "updated": None,
        "age_s": 60.0,
        "stale": False,
        "status": "ok",
        "reason": None,
    }


def _report_host_root(tmp_path, monkeypatch) -> None:
    """System ancestors owned by host root show as the overflow uid inside the worker test namespace.

    The binding walk admits an ancestor only when its uid is 0 or the caller. ``test_slots`` joins an
    unprivileged user namespace, where host root is 65534, so the same fixture CI accepts is refused.
    The shared ancestry stand-in already clears group-write bits; this reports that uid as host root.
    """
    import os

    ancestors = {(path.stat().st_dev, path.stat().st_ino) for path in tmp_path.parents}
    current = os.fstat

    def host_root(fd):
        info = current(fd)
        if info.st_uid == 65534 and (info.st_dev, info.st_ino) in ancestors:
            fields = list(info)
            fields[4] = 0  # st_uid follows st_mode, st_ino, st_dev, st_nlink
            return os.stat_result(fields)
        return info

    monkeypatch.setattr(os, "fstat", host_root)


def _default_account(tmp_path, monkeypatch, label: str | None, *, bound: bool = True) -> None:
    """The default-account file naming ``label``; account b is bound like a real login (#10733: closeout binds it)."""
    if label is None:
        monkeypatch.setenv("LU_CLAUDE_DEFAULT_ACCOUNT_FILE", "")
        return
    if label == "b":
        from tests.helpers.claude_account_fixtures import bind_claude_account_b as _bind_claude_account_b

        _bind_claude_account_b(tmp_path, monkeypatch, bound=bound)
        if bound:
            _report_host_root(tmp_path, monkeypatch)
    path = tmp_path / "claude-default-account"
    path.write_bytes(f"{label}\n".encode())
    path.chmod(0o600)
    monkeypatch.setenv("LU_CLAUDE_DEFAULT_ACCOUNT_FILE", str(path))


@pytest.mark.parametrize(
    ("label", "code", "selected", "account"),
    [
        (
            "b",
            0,
            "claude-opus-5-5",
            {
                "label": "b",
                "source": "default-file",
                "meter": "claude_accounts.claude:b",
                "state": "ok",
                "reason": None,
            },
        ),
        (None, 1, None, None),
    ],
)
def test_resolve_reviewer_reads_the_default_claude_account(
    tmp_path, capsys, monkeypatch, label, code, selected, account
):
    """Account a's lane row is at 1% remaining; account b, which the default-account file names, has 89%."""
    _default_account(tmp_path, monkeypatch, label)
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(snapshot(remaining=1) | {"claude_accounts": {"claude:b": _account_row(89.0)}}))

    result_code, result = run_cli(tmp_path, capsys, "--routing-snapshot-file", str(path))

    assert result_code == code
    assert (result["selected"] or {}).get("name") == selected
    # The default account reads the lane row, and its output is unchanged: no claude_account key.
    assert result.get("claude_account") == account
    assert result["routing_snapshot"]["source"] == "file"


@pytest.mark.parametrize(("label", "selected"), [("b", "claude-opus-5-5"), (None, None)])
def test_resolve_reviewer_headroom_stop_reads_the_default_claude_account(
    tmp_path, capsys, monkeypatch, label, selected
):
    """At an 80% cap, a's 84% weekly use no longer excludes claude reviewers that run as b (11% used)."""
    import io

    _default_account(tmp_path, monkeypatch, label)
    policy = tmp_path / "pause.json"
    policy.write_text(json.dumps({"headroom": [{"lane": "claude", "pattern": "claude-*", "max_weekly_used_pct": 80}]}))
    monkeypatch.setenv("LU_MODEL_PAUSE_FILE", str(policy))
    live = {
        "agents": {
            "claude": {"status": "hot", "codexbar": {"stale": False, "freshness": "fresh", "weekly_used_pct": 84}}
        },
        "claude_accounts": {"claude:b": _account_row(89.0)},
    }
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: io.StringIO(json.dumps(live)))
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(snapshot() | {"claude_accounts": {"claude:b": _account_row(89.0)}}))

    _code, result = run_cli(tmp_path, capsys, "--routing-snapshot-file", str(path))

    assert (result["selected"] or {}).get("name") == selected
    if selected is None:
        opus = next(item for item in result["trace"] if item["name"] == "claude-opus-5-5")
        assert "MODEL_HEADROOM" in opus["reason"]


def _claude_author_cli(tmp_path, capsys, data, *, risk="critical", profile="code"):
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(data))
    code = closeout_cli.main(
        [
            "--state-file",
            str(tmp_path / "state.json"),
            "resolve-reviewer",
            "--author-model",
            "claude-opus-5-5",
            "--risk",
            risk,
            "--review-profile",
            profile,
            "--owned-path",
            "ordinary.py",
            "--language-lane",
            "--routing-snapshot-file",
            str(path),
        ]
    )
    return code, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("risk", ["critical", "high", "medium", "low"])
def test_stale_routing_withdrawal_reports_retry_instead_of_silent_exclusion(tmp_path, capsys, monkeypatch, risk):
    from lu_machinery.api import state_router

    now = datetime(2026, 12, 14, 15, 40, tzinfo=UTC)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr("lu_machinery.review.reviewer_resolver.datetime", FixedClock)
    monkeypatch.setattr(state_router, "ROUTING_BUDGET_TTL_S", 37)
    monkeypatch.setattr("lu_machinery.review.reviewer_resolver._agy_account_usable", lambda _: True)
    row = {"status": "unknown", "health": {"healthy": True}, "eligible": False, "remaining_pct": 80}
    data = {
        "diagnostics": {"stale": True, "data_age_s": 901, "stale_threshold_s": 900},
        "agents": {"codex": row, "agy": row, "gemini": row, "grok": {"status": "unhealthy"}},
        "codex_accounts": {"codex:a": row, "codex:b": row},
        "agy_accounts": {"agy:gemini:b": row},
    }
    code, result = _claude_author_cli(tmp_path, capsys, data, risk=risk, profile="infra")
    assert code == 1 and result["selected"] is None
    assert result["reason_code"] == "REVIEW_ROUTING_STALE"
    detail = result["fail_closed_reason"]
    assert "retryable=true" in detail and "data_age_s=901" in detail and "stale_threshold_s=900" in detail
    attempt = datetime.fromisoformat(detail.split("next_refresh_attempt_at=")[1].split()[0])
    assert attempt == now + timedelta(seconds=37)
    sol = [seat for seat in result["trace"] if seat["concrete_model"] == CURRENT_SOL]
    assert len(sol) == 2
    for seat in sol:
        assert seat["name"] in detail and "stale" in seat["reason"]
    assert "claude-opus-5-5" not in detail
    assert json.loads((tmp_path / "state.json").read_text())["resolved_reviewer"] == result


@pytest.mark.parametrize("stale", [False, True])
def test_stale_probe_without_allowance_is_retryable_but_fresh_route_denial_is_not(stale):
    data = snapshot(eligible=False, freshness="stale_last_good" if stale else "fresh", age_s=5)
    data["agents"]["claude"].pop("remaining_pct")
    data["agents"]["claude"].pop("codexbar")
    result = resolve_reviewer(inputs(data), recent_review_counts={})
    assert result.selected is None
    assert result.reason_code == ("REVIEW_ROUTING_STALE" if stale else None)


@pytest.mark.parametrize("block", [{"login_state": "NEED_LOGIN"}, {"health": {"healthy": False}},
                                   {"runtime": {"headroom_blocked": True}}, {"scheduler": {"capacity_exhausted": True}}])
def test_stale_snapshot_does_not_make_an_operational_block_retryable(block):
    result = resolve_reviewer(inputs(snapshot(stale=True, eligible=False, **block)), recent_review_counts={})
    assert result.selected is None and result.reason_code is None


def test_unrelated_stale_seat_does_not_mask_a_same_family_pin():
    request = replace(inputs(snapshot(stale=True, eligible=False)), pinned_candidate="openai_frontier",
                      pressure_override_reason="exercise the family gate")
    result = resolve_reviewer(request, recent_review_counts={})
    assert result.selected is None and result.reason_code is None
    assert "failed a hard eligibility gate" in result.fail_closed_reason


def test_unresolved_default_account_removes_only_claude_seats(tmp_path, capsys, monkeypatch):
    """A broken default-account file must not block a reviewer that never runs as a claude account."""
    _default_account(tmp_path, monkeypatch, "c")
    data = snapshot()
    data["agents"]["codex"] = {"status": "cool", "remaining_pct": 40}

    code, result = _claude_author_cli(tmp_path, capsys, data)

    assert code == 0
    assert result["selected"]["concrete_model"] == CURRENT_SOL
    assert result["claude_account_unresolved"] == "claude_account_default_file_invalid"
    assert result["fail_closed_reason"] is None
    # The default-account output keys are untouched: no claude_account block.
    assert "claude_account" not in result


def test_unbound_default_account_removes_only_claude_seats(tmp_path, capsys, monkeypatch):
    """#10733: the default file names b, but b has no binding: claude seats are removed before selection."""
    _default_account(tmp_path, monkeypatch, "b", bound=False)
    data = snapshot(remaining=90) | {"claude_accounts": {"claude:b": _account_row(89.0)}}
    data["agents"]["codex"] = {"status": "cool", "remaining_pct": 40}

    code, result = _claude_author_cli(tmp_path, capsys, data)

    assert code == 0
    assert result["selected"]["concrete_model"] == CURRENT_SOL
    assert result["claude_account_unresolved"] == "claude_account_binding_missing"
    assert "claude_account" not in result


def test_claude_seat_capacity_uses_target_account(tmp_path, capsys, monkeypatch):
    """Defect class: a Claude seat rejected on the default account's quota while the target account has capacity.

    Account a is the dispatch default and near cap. --claude-account b judges the seat on account b,
    which has capacity, and the receipt names that account. Omitting the option keeps the rejection.
    """
    from tests.helpers.claude_account_fixtures import bind_claude_account_b

    bind_claude_account_b(tmp_path, monkeypatch)
    _report_host_root(tmp_path, monkeypatch)
    _default_account(tmp_path, monkeypatch, "a")
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(snapshot(remaining=1) | {"claude_accounts": {"claude:b": _account_row(51.0)}}))
    snapshot_args = ("--routing-snapshot-file", str(path))

    rejected_code, rejected = run_cli(tmp_path, capsys, *snapshot_args)
    opus = next(item for item in rejected["trace"] if item["name"] == "claude-opus-5-5")
    accepted_code, accepted = run_cli(tmp_path, capsys, *snapshot_args, "--claude-account", "b")

    assert rejected_code == 1 and rejected["selected"] is None
    assert "claude_account" not in rejected
    assert opus["capacity"]["near_cap"] is True and opus["capacity"]["remaining_pct"] == 1
    assert "near cap" in opus["reason"]
    assert accepted_code == 0
    assert accepted["selected"]["name"] == "claude-opus-5-5"
    assert accepted["selected"]["capacity"]["near_cap"] is False
    assert accepted["selected"]["capacity"]["remaining_pct"] == 51.0
    assert accepted["claude_account"] == {
        "label": "b",
        "source": "explicit",
        "meter": "claude_accounts.claude:b",
        "state": "ok",
        "reason": None,
    }


def test_resolve_reviewer_fails_closed_on_an_unreadable_default_account(tmp_path, capsys, monkeypatch):
    _default_account(tmp_path, monkeypatch, "c")
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(snapshot()))

    code, result = run_cli(tmp_path, capsys, "--routing-snapshot-file", str(path))

    assert code == 1 and result["selected"] is None
    # Only claude seats are eligible for a gpt-6.1-sol author, and they cannot be judged.
    assert result["fail_closed_reason"] == "claude account unresolved: claude_account_default_file_invalid"
    assert result["claude_account_unresolved"] == "claude_account_default_file_invalid"
    opus = next(item for item in result["trace"] if item["name"] == "claude-opus-5-5")
    assert opus["status"] == "excluded" and "claude account unresolved" in opus["reason"]


from tests.helpers.product_tree import configured_roots  # noqa: F401

# The xAI seat's capacity cases hold once its one catalog switch is on (#2133).
pytestmark = pytest.mark.usefixtures("configured_roots", "grok_review_on")


@pytest.mark.parametrize("second", [["--author-model", CURRENT_SOL], [f"--author-model={CURRENT_SOL}"]])
def test_repeated_author_cannot_erase_the_first_family_before_resolution(tmp_path, capsys, monkeypatch, second):
    state = tmp_path / "state.json"
    monkeypatch.setattr(closeout_cli, "_cmd_resolve_reviewer", lambda *_: pytest.fail("entered resolver"))
    with pytest.raises(SystemExit) as exc:
        closeout_cli.main([
            "--state-file", str(state), "resolve-reviewer", "--author-model", "gemini-4-neon-high", *second,
        ])
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert "--author-model only once" in output.err
    assert not output.out and not state.exists()


@pytest.mark.parametrize("case", ["absent", "null", "malformed", "unknown", "stale"])
def test_unusable_default_account_cannot_inherit_fresh_lane_headroom(tmp_path, capsys, monkeypatch, case):
    from lu_machinery.agent_runtime import model_pause
    from tests.helpers.claude_account_fixtures import account_row

    monkeypatch.setattr(model_pause, "routing_budget_used_pct", model_pause.routing_budget_used_pct.__wrapped__)
    _default_account(tmp_path, monkeypatch, None)
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"headroom": [{"lane": "claude", "pattern": "claude-*", "max_weekly_used_pct": 80}]}))
    monkeypatch.setenv("LU_MODEL_PAUSE_FILE", str(policy))
    data = snapshot()
    data["agents"]["claude"]["codexbar"].update(weekly_used_pct=46, freshness="fresh", stale=False)
    data["claude_accounts"] = {"claude:b": account_row(90)}
    if case != "absent":
        data["claude_accounts"]["claude:a"] = {
            "null": None, "malformed": account_row(101), "unknown": account_row(None, status="unknown"),
            "stale": account_row(66, status="stale"),
        }[case]
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(data))
    code, result = run_cli(tmp_path, capsys, "--claude-account", "a", "--routing-snapshot-file", str(path))
    if case == "absent":
        assert code == 0 and result["selected"]["name"] == "claude-opus-5-5"
    else:
        assert code == 1 and result["selected"] is None
        opus = next(item for item in result["trace"] if item["name"] == "claude-opus-5-5")
        assert "MODEL_HEADROOM_USAGE_UNKNOWN" in opus["reason"]


@pytest.mark.parametrize(
    ("case", "eligible"),
    [("omitted", True), ("measured_zero", False), ("bad_session", False), ("stale", False),
     ("missing_week", False), ("bad_week", False), ("wrong_account", False), ("no_account", False),
     ("conserve", False), ("reserve", False), ("weekly_cap", False), ("reset_passed", False)],
)
def test_bound_week_cannot_bypass_headroom_or_short_window_limits(tmp_path, capsys, monkeypatch, case, eligible):
    from lu_machinery.agent_runtime import model_pause
    from tests.helpers.claude_account_fixtures import account_row

    # Use the production reader on the injected view, bypassing the suite's AGY-only wrapper.
    monkeypatch.setattr(model_pause, "routing_budget_used_pct", model_pause.routing_budget_used_pct.__wrapped__)
    _default_account(tmp_path, monkeypatch, "b")
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"headroom": [{"lane": "claude", "pattern": "claude-*", "max_weekly_used_pct": 80}]}))
    monkeypatch.setenv("LU_MODEL_PAUSE_FILE", str(policy))
    row = account_row(66, session_left=None)
    data = snapshot(remaining=1)
    data["claude_accounts"] = {"claude:b": row}
    if case == "measured_zero":
        row["session5h"]["left_pct"] = 0
    elif case == "bad_session":
        row["session5h"]["left_pct"] = False
    elif case == "stale":
        row.update(stale=True, status="stale")
    elif case == "missing_week":
        del row["weekly"]
    elif case == "bad_week":
        row["weekly"]["left_pct"] = 101
    elif case == "wrong_account":
        data["claude_accounts"] = {"claude:a": row}
    elif case == "no_account":
        del data["claude_accounts"]
    elif case == "reset_passed":
        row["weekly"]["resets_at"] = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    elif case == "weekly_cap":
        row["weekly"]["left_pct"] = 20
    elif case in ("conserve", "reserve"):
        data["pools"] = {"claude:b": {
            "weekly_resets_at": row["weekly"]["resets_at"], "conserve": case == "conserve",
            "cto_reserve_pct": 70 if case == "reserve" else None,
        }}
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(data))
    code, result = run_cli(tmp_path, capsys, "--claude-account", "b", "--routing-snapshot-file", str(path))
    opus = next(item for item in result["trace"] if item["name"] == "claude-opus-5-5")
    if eligible:
        assert code == 0 and result["selected"]["name"] == opus["name"]
        assert result["selected"]["capacity"]["remaining_pct"] == 66
        assert result["claude_account"]["meter"] == "claude_accounts.claude:b"
    else:
        assert code == 1 and result["selected"] is None
        if case in ("bad_session", "stale", "reset_passed", "missing_week", "bad_week", "wrong_account", "no_account"):
            assert "MODEL_HEADROOM_USAGE_UNKNOWN" in opus["reason"]

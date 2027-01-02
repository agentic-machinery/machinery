"""Operator model pauses and plan-headroom stops for new dispatches."""

from __future__ import annotations

import contextlib
import json
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from lu_machinery.agent_runtime import model_pause as mp
from tests.claude_route_accounts import HOST_ACCOUNT, account, unresolved

NOW = datetime(2026, 10, 10, 12, 0, tzinfo=UTC)
POLICY = {
    "pauses": [{"pattern": "claude-opus-*", "until": "2026-10-12T07:00:00Z", "reason": "operator pause"}],
    "headroom": [{"lane": "claude", "pattern": "claude-*", "max_weekly_used_pct": 87}],
}


def test_paused_model_is_refused_until_the_reset() -> None:
    with pytest.raises(mp.ModelPausedRefused, match="MODEL_PAUSED"):
        mp.refuse_paused_models(["claude-opus-5-5"], policy=POLICY, now=NOW, used_pct=lambda _l: 10.0)


def test_pause_lifts_by_itself_after_until() -> None:
    later = datetime(2026, 10, 12, 7, 0, tzinfo=UTC) + timedelta(seconds=1)
    mp.refuse_paused_models(["claude-opus-5-5"], policy=POLICY, now=later, used_pct=lambda _l: 10.0)


def test_other_models_pass_while_headroom_remains() -> None:
    mp.refuse_paused_models(
        ["claude-sonnet-5-5", "gpt-6.1-sol", None], policy=POLICY, now=NOW, used_pct=lambda _l: 84.0
    )


def test_headroom_stop_refuses_matching_models_only() -> None:
    with pytest.raises(mp.ModelPausedRefused, match="MODEL_HEADROOM"):
        mp.refuse_paused_models(["claude-sonnet-5-5"], policy=POLICY, now=NOW, used_pct=lambda _l: 87.0)
    mp.refuse_paused_models(["gpt-6.1-sol"], policy=POLICY, now=NOW, used_pct=lambda _l: 99.0)
    agy = mp.policy_for_seat("agy", review=True)
    assert any(entry.get("lane") == mp.AGY_CLAUDE_WINDOW_LANE for entry in agy["headroom"])
    with pytest.raises(mp.ModelPausedRefused, match="MODEL_HEADROOM"):
        mp.refuse_paused_models(["claude-opus-5-5-high"], policy=agy, now=NOW, used_pct=lambda _lane: 100.0)
    mp.refuse_paused_models(["gemini-3.8-flash-high"], policy=agy, now=NOW, used_pct=lambda _lane: 100.0)
    mp.refuse_paused_models(["claude-opus-5-5"], policy=agy, now=NOW, used_pct=lambda _lane: 99.0)
    with pytest.raises(mp.ModelPausedRefused, match="MODEL_HEADROOM_USAGE_UNKNOWN"):
        mp.refuse_paused_models(["claude-sonnet-5-5-agy"], policy=agy, now=NOW, used_pct=lambda _lane: None)
    assert mp.policy_for_seat("agy", check_headroom=False)["headroom"] == []
    native = mp.policy_for_seat("claude", review=True)["headroom"]
    assert all(entry.get("lane") != mp.AGY_CLAUDE_WINDOW_LANE for entry in native)


def test_unreadable_usage_refuses_matching_models_only() -> None:
    with pytest.raises(mp.ModelPausedRefused, match="MODEL_HEADROOM_USAGE_UNKNOWN"):
        mp.refuse_paused_models(["claude-sonnet-5-5"], policy=POLICY, now=NOW, used_pct=lambda _l: None)
    mp.refuse_paused_models(["gpt-6.1-sol"], policy=POLICY, now=NOW, used_pct=lambda _l: None)


def test_headroom_refuses_when_usage_is_stale_under_an_active_cap(monkeypatch) -> None:
    """An active cap must not silently admit capped models when telemetry is stale."""
    _serve(monkeypatch, {
        "agents": {"claude": {"status": "hot", "codexbar": {
            "stale": True, "freshness": "stale_last_good", "weekly_used_pct": 91,
        }}},
    })
    with pytest.raises(mp.ModelPausedRefused, match="MODEL_HEADROOM_USAGE_UNKNOWN"):
        mp.refuse_paused_models(
            ["claude-sonnet-5-5"], policy=POLICY, now=NOW,
            used_pct=mp.account_used_pct(HOST_ACCOUNT),
        )


def test_missing_policy_file_means_no_pauses(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("LU_MODEL_PAUSE_FILE", str(tmp_path / "absent.json"))
    assert mp.load_policy() == {}
    mp.refuse_paused_models(["claude-opus-5-5"], used_pct=mp.account_used_pct(HOST_ACCOUNT))


@pytest.mark.parametrize("policy", ["pause", "roles"])
def test_dangling_new_policy_entry_beside_an_old_copy_reads_as_no_policy(tmp_path, monkeypatch, policy) -> None:
    """Defect class: a present but unreadable policy entry (a dangling link in the machinery directory)
    reads as no policy, so pauses and role bans that still sit in the old directory lift (#2405)."""
    monkeypatch.delenv("LU_MODEL_PAUSE_FILE", raising=False)
    monkeypatch.delenv("LU_MODEL_ROLES_FILE", raising=False)
    monkeypatch.setattr(mp.Path, "home", staticmethod(lambda: tmp_path))
    name, load, refused, code = {
        "pause": (mp.POLICY_FILE_NAME, mp.load_policy, mp.ModelPausedRefused, "MODEL_PAUSE_POLICY_UNREADABLE"),
        "roles": (mp.ROLE_POLICY_FILE_NAME, mp.load_role_policy, mp.ModelRoleRefused, "MODEL_ROLE_POLICY_INVALID"),
    }[policy]
    future = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    legacy = tmp_path / ".config" / "learn-ukrainian" / name
    legacy.parent.mkdir(parents=True)
    legacy.write_text(json.dumps({"pauses": [{"pattern": "claude-opus-*", "until": future}]}))
    current = tmp_path / ".config" / "machinery" / name
    current.parent.mkdir(parents=True)
    current.symlink_to(tmp_path / "gone.json")
    with pytest.raises(refused, match=code):
        load()


def test_policy_file_is_read(tmp_path, monkeypatch) -> None:
    path = tmp_path / "pause.json"
    future = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    path.write_text(json.dumps({"pauses": [{"pattern": "claude-opus-*", "until": future}]}))
    monkeypatch.setenv("LU_MODEL_PAUSE_FILE", str(path))
    with pytest.raises(mp.ModelPausedRefused):
        mp.refuse_paused_models(["claude-opus-5-5"], used_pct=mp.account_used_pct(HOST_ACCOUNT))


def test_admission_refuses_a_paused_seat_default(tmp_path, monkeypatch) -> None:
    from lu_machinery.agent_runtime import target_admission as ta

    path = tmp_path / "pause.json"
    future = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    path.write_text(json.dumps({"pauses": [{"pattern": "paused-model-*", "until": future}]}))
    monkeypatch.setenv("LU_MODEL_PAUSE_FILE", str(path))
    monkeypatch.setattr(ta, "_seat_default_model", lambda seat: "paused-model-1")
    with pytest.raises(mp.ModelPausedRefused):
        ta._refuse_paused([None, ta._seat_default_model("claude")], claude_account=HOST_ACCOUNT, review=True)


def test_reviewer_resolver_excludes_a_paused_candidate(tmp_path, monkeypatch) -> None:
    from lu_machinery.review import reviewer_resolver as rr

    candidate = next(iter(rr.REVIEW_CANDIDATES.values()))
    model = rr.candidate_dispatch_model(candidate)
    path = tmp_path / "pause.json"
    future = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    path.write_text(json.dumps({"pauses": [{"pattern": model, "until": future}]}))
    monkeypatch.setenv("LU_MODEL_PAUSE_FILE", str(path))
    reason = rr._hard_exclusion_reason(candidate, rr.ResolverInputs(author_model="gpt-6.1-sol", claude_account=HOST_ACCOUNT))
    assert reason and "MODEL_PAUSED" in reason


def finish_settings_alerts() -> None:
    for thread in threading.enumerate():
        if thread.name == "settings-alert":
            thread.join(10)


def _entry(pattern: str, **delta: int) -> dict[str, str]:
    return {"pattern": pattern, "until": (datetime.now(UTC) + timedelta(**(delta or {"days": 1}))).isoformat()}


@pytest.mark.parametrize("broken", [
    b"{", b"\xff", b"[]", b'{"pause": []}', b'{"pauses": {}}', b'{"pauses": [{"pattern": "claude-*"}]}',
    b'{"prefers": [{"pattern": "claude-*", "until": "2026-10-12"}]}', b'{"pauses": [{"until": "2026-10-12T07:00:00Z"}]}',
    b'{"headroom": [{"lane": "claude", "pattern": "claude-*"}]}', pytest.param(b"[" * 600 + b"]" * 600, id="too-deep"),
])
def test_malformed_policy_keeps_the_last_good_one_and_alerts_once(tmp_path, monkeypatch, capsys, broken) -> None:
    """Defect class: a typo in the pause file lifts every pause, or an entry without an expiry is silently skipped."""
    from lu_machinery.orchestration import dispatch_admission as settings

    alerts: list[str] = []
    monkeypatch.setattr(settings, "post_disk_alert", lambda body, _key: alerts.append(body))
    path = tmp_path / "pause.json"
    monkeypatch.setenv("LU_MODEL_PAUSE_FILE", str(path))
    path.write_bytes(broken)
    with pytest.raises(mp.ModelPausedRefused, match="MODEL_PAUSE_POLICY_INVALID"):  # nothing good to fall back on
        mp.load_policy()
    assert mp.main([]) == 2
    finish_settings_alerts()

    good = {"pauses": [_entry("claude-opus-*"), _entry("gpt-*", days=-1)]}
    path.write_text(json.dumps(good))
    assert mp.load_policy() == good
    alerts.clear()
    path.write_bytes(broken)
    for _ in range(2):
        with pytest.raises(mp.ModelPausedRefused, match="MODEL_PAUSED"):
            mp.refuse_paused_models(["claude-opus-5-5"], used_pct=lambda _lane: 0.0)
        finish_settings_alerts()
    assert len(alerts) == 1 and str(tmp_path) not in alerts[0] and "claude" not in alerts[0]
    capsys.readouterr()
    assert mp.main([]) == 0
    assert [entry["active"] for entry in json.loads(capsys.readouterr().out)["pauses"]] == [True, False]

    path.unlink()  # the operator lifts every pause: the kept policy must not come back
    assert mp.load_policy() == {}
    path.write_bytes(broken)
    with pytest.raises(mp.ModelPausedRefused, match="MODEL_PAUSE_POLICY_INVALID"):
        mp.load_policy()


def test_a_slow_reader_does_not_restore_an_older_policy(tmp_path, monkeypatch) -> None:
    """Defect class: a dispatch that read the policy before a pause was added stores it over the newer one."""
    path = tmp_path / "pause.json"
    monkeypatch.setenv("LU_MODEL_PAUSE_FILE", str(path))
    validate, paused = mp._validate_policy, {"pauses": [_entry("claude-opus-*")]}

    def edited_meanwhile(raw: bytes) -> dict:
        monkeypatch.setattr(mp, "_validate_policy", validate)
        path.write_text(json.dumps(paused))
        assert mp.load_policy() == paused
        return validate(raw)

    path.write_text('{"pauses": []}')
    monkeypatch.setattr(mp, "_validate_policy", edited_meanwhile)
    assert mp.load_policy() == {"pauses": []}
    path.write_text("{")
    assert mp.load_policy() == paused
    finish_settings_alerts()


def test_a_preference_reorders_equal_candidates_and_admits_none(tmp_path, monkeypatch) -> None:
    """Defect class: an operator preference makes an excluded reviewer eligible, or outlives its expiry."""
    from lu_machinery.review import reviewer_resolver as rr

    path = tmp_path / "pause.json"
    monkeypatch.setenv("LU_MODEL_PAUSE_FILE", str(path))
    inputs = rr.ResolverInputs(
        author_model="claude-opus-5-5", risk="high", claude_account=HOST_ACCOUNT, routing_snapshot={"agents": {}})

    def resolve(*prefers: dict[str, str]) -> tuple[str, bool, set[str]]:
        path.write_text(json.dumps({"prefers": list(prefers)}))
        result = rr.resolve_reviewer(inputs, recent_review_counts={"gemini-4-neon": 5})
        assert result.selected is not None
        admitted = {row.name for row in result.trace if row.status in {"eligible", "selected"}}
        return result.selected.name, "MODEL_PREFERRED" in (result.substitution_note or ""), admitted

    usual, noted, admitted = resolve()
    assert (usual, noted) == ("gemini-4-neon-high", False)
    assert resolve(_entry("gpt-6.3-astra*")) == ("openai_astra_reviewer", True, admitted)
    assert resolve(_entry("gpt-6.3-astra*", days=-1)) == (usual, False, admitted)
    assert resolve(_entry("claude-*")) == (usual, False, admitted)  # the author's own family stays excluded

    evaluate = rr._evaluate_candidate

    def expires_meanwhile(*args, **kwargs):
        path.write_text(json.dumps({"prefers": [_entry("gpt-6.3-astra*", days=-1)]}))
        return evaluate(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(rr, "_evaluate_candidate", expires_meanwhile)
        assert resolve(_entry("gpt-6.3-astra*")) == (usual, False, admitted)

    path.write_text(json.dumps({"prefers": [_entry("gpt-6.3-astra*")]}))  # a plan of two reviewers names it too
    families = ("anthropic", "openai", "google")
    pair = rr.resolve_reviewer(
        replace(inputs, author_families=frozenset(families), review_profile="infra",
                author_commits=tuple((str(index) * 40, family) for index, family in enumerate(families, 1))),
        recent_review_counts={"gemini-4-neon": 5})
    assert "openai_astra_reviewer" in {seat.name for seat in pair.quorum}
    assert "MODEL_PREFERRED: openai_astra_reviewer" in (pair.substitution_note or "")


def test_invalid_policy_shapes_are_inert() -> None:
    for policy in ({"pauses": 1}, {"headroom": 1}, {"pauses": [1, "x"]}, {"headroom": [None]}):
        mp.refuse_paused_models(["claude-opus-5-5"], policy=policy, now=NOW, used_pct=lambda _l: 99.0)


def test_malformed_usage_is_unreadable(monkeypatch) -> None:
    import io

    for payload in ("[1, 2]", '{"agents": {"claude": {"codexbar": [1]}}}', '{"agents": 3}'):
        monkeypatch.setattr(mp.urllib.request, "urlopen", lambda *a, _p=payload, **k: io.StringIO(_p))
        assert mp.routing_budget_used_pct("claude", account=HOST_ACCOUNT) is None


def test_messaging_admission_ignores_pauses(tmp_path, monkeypatch) -> None:
    from lu_machinery.agent_runtime import target_admission as ta

    called: list = []
    monkeypatch.setattr(ta, "_refuse_paused", lambda models: called.append(list(models)))
    with contextlib.suppress(Exception):  # other gates may refuse; the pause gate must not
        ta.resolve_and_admit(["claude"], mode="bridge")
    assert called == []


def test_every_dispatch_admission_caller_opts_in() -> None:
    import ast

    from lu_machinery.common.repo_root import machinery_path

    for name in ("cli", "worker"):
        tree = ast.parse(machinery_path(f"dispatcher/{name}.py").read_text())
        calls = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call) and ast.unparse(node.func) == "headroom.check_plan"
        ]
        assert calls, name
        assert all(len(call.args) == 3 and any(k.arg == "review" for k in call.keywords) for call in calls), name


def _agy_window_payload(weekly, five_hour=1.0, *, stale=False, freshness="fresh", status="hot", present=True):
    probe = {"stale": stale, "freshness": freshness, "weekly_used_pct": 22.0}

    def block(used):
        if used is None:
            return {"used_pct": None, "remaining_pct": None}
        return {"used_pct": used, "remaining_pct": max(0.0, 100.0 - used)}

    info = {"status": status, "codexbar": probe}
    if present:
        windows = {"five_hour": block(five_hour), "weekly": block(weekly)}
        info["claude_gpt_windows"] = windows
        probe["claude_gpt_windows"] = windows
    return {
        "diagnostics": {"stale": True},
        "agents": {
            "gemini": info,
            "claude": {"status": "hot", "codexbar": {"stale": False, "freshness": "fresh", "weekly_used_pct": 90}},
        },
    }


def _budget(monkeypatch, payload: dict) -> float | None:
    import io

    monkeypatch.setattr(mp.urllib.request, "urlopen", lambda *a, **k: io.StringIO(json.dumps(payload)))
    return mp.routing_budget_used_pct("claude", account=HOST_ACCOUNT)


def test_only_fresh_probe_readings_count(monkeypatch) -> None:
    fresh = {"stale": False, "freshness": "fresh", "weekly_used_pct": 91}
    ok = {"diagnostics": {"stale": False}, "agents": {"claude": {"status": "hot", "codexbar": fresh}}}
    assert _budget(monkeypatch, ok) == 91.0
    accounts = {"codex:a": {"status": "hot", "codexbar": fresh},
                "codex:b": {"status": "cool", "codexbar": {**fresh, "weekly_used_pct": 17}}}
    _serve(monkeypatch, {**ok, "codex_accounts": accounts})
    assert mp.routing_budget_used_pct("codex:a", account=HOST_ACCOUNT) == 91.0
    assert mp.routing_budget_used_pct("codex:b", account=HOST_ACCOUNT) == 17.0
    monkeypatch.setattr(mp, "load_policy", lambda: {"headroom": [
        {"lane": "codex:a", "pattern": "gpt-*", "max_weekly_used_pct": 87},
        {"lane": "codex:b", "pattern": "gpt-*", "max_weekly_used_pct": 87},
    ]})
    assert [entry["lane"] for entry in mp.policy_for_seat("codex", codex_account="b-sub")["headroom"]] == ["codex:b"]
    assert [entry["lane"] for entry in mp.policy_for_seat("codex", codex_account="sub")["headroom"]] == ["codex:a"]
    for bad in (
        {**ok, "agents": {"claude": {"status": "near_cap", "codexbar": {**fresh, "stale": True}}}},
        {**ok, "agents": {"claude": {"status": "near_cap", "codexbar": {**fresh, "freshness": "stale_last_good"}}}},
        {**ok, "agents": {"claude": {"status": "unknown", "codexbar": fresh}}},
    ):
        assert _budget(monkeypatch, bad) is None
    monkeypatch.setattr(
        mp, "routing_budget_used_pct", getattr(mp.routing_budget_used_pct, "__wrapped__", mp.routing_budget_used_pct),
    )

    def agy(payload) -> float | None:
        _serve(monkeypatch, payload)
        return mp.routing_budget_used_pct(mp.AGY_CLAUDE_WINDOW_LANE, account=HOST_ACCOUNT)

    assert agy(_agy_window_payload(100.0)) == 100.0
    assert agy(_agy_window_payload(10.0, five_hour=100.0)) == 100.0
    assert agy(_agy_window_payload(10.0, five_hour=1.0)) == 10.0
    assert agy(_agy_window_payload(10.0, stale=True)) is None
    assert agy(_agy_window_payload(10.0, freshness="stale_last_good")) is None
    assert agy(_agy_window_payload(10.0, status="unknown")) is None
    assert agy(_agy_window_payload(10.0, present=False)) is None
    assert agy(_agy_window_payload(None)) is None

    def unusable(weekly: dict) -> float | None:
        payload = _agy_window_payload(10.0)
        gemini = payload["agents"]["gemini"]
        gemini["claude_gpt_windows"]["weekly"] = weekly
        gemini["codexbar"]["claude_gpt_windows"]["weekly"] = weekly
        return agy(payload)

    plausible = {"remaining_pct": 90}
    for used in (float("nan"), float("inf"), True, None, 10**400):
        assert unusable({"used_pct": used, **plausible}) is None
    assert unusable({"used_pct": 10, "remaining_pct": 90, "freshness": None}) is None
    assert unusable({"used_pct": 10, "remaining_pct": 90, "freshness": False}) is None


def test_window_used_pct_requires_false_stale_and_finite_remaining() -> None:
    """Defect (#12367): a non-false stale flag or a non-finite remaining percent was read as usage."""
    for stale in (None, "false", "true", 0):
        assert mp._window_used_pct({"used_pct": 10, "remaining_pct": 90, "stale": stale}) is None
    for remaining in (float("nan"), float("inf"), "90", None):
        assert mp._window_used_pct({"used_pct": 10, "remaining_pct": remaining}) is None
    # Control: valid readings keep today's result.
    assert mp._window_used_pct({"used_pct": 10, "remaining_pct": 90, "stale": False}) == 10.0
    assert mp._window_used_pct({"used_pct": 10}) == 10.0
    assert mp._window_used_pct({"remaining_pct": 0, "stale": False}) == 100.0


def test_aggregate_snapshot_staleness_does_not_hide_a_fresh_lane(monkeypatch) -> None:
    fresh = {"stale": False, "freshness": "fresh", "weekly_used_pct": 91}
    payload = {"diagnostics": {"stale": True}, "agents": {"claude": {"status": "hot", "codexbar": fresh}}}
    assert _budget(monkeypatch, payload) == 91.0


def test_truncated_response_is_unavailable(monkeypatch) -> None:
    import http.client

    def boom(*_a, **_k):
        raise http.client.IncompleteRead(b"{")

    monkeypatch.setattr(mp, "_MONITOR_READY_WAIT_S", 0.0)
    monkeypatch.setattr(mp.urllib.request, "urlopen", boom)
    with pytest.raises(mp.MonitorUnavailable):
        mp.routing_budget_used_pct("claude", account=HOST_ACCOUNT)
    policy = {"headroom": [{"lane": "claude", "pattern": "claude-*", "max_weekly_used_pct": 90}]}
    reason = mp.refusal_reason("claude-opus-5-5", policy=policy, used_pct=mp.account_used_pct(HOST_ACCOUNT))
    assert reason and reason.startswith("MODEL_HEADROOM_MONITOR_UNAVAILABLE:")


def test_monitor_timeout_is_a_typed_transport_refusal(monkeypatch) -> None:
    """Defect (#12384): a Monitor timeout was reported as a missing plan usage reading."""
    import io

    policy = {"headroom": [{"lane": "claude", "pattern": "claude-*", "max_weekly_used_pct": 90}]}

    def reason() -> str | None:
        return mp.refusal_reason("claude-opus-5-5", policy=policy, used_pct=mp.account_used_pct(HOST_ACCOUNT))

    def slow(*_a, **_k):
        raise TimeoutError("timed out")

    monkeypatch.setattr(mp, "_MONITOR_READY_WAIT_S", 0.0)
    monkeypatch.setattr(mp.urllib.request, "urlopen", slow)
    assert reason() == (
        "MODEL_HEADROOM_MONITOR_UNAVAILABLE: claude-opus-5-5 usage was not read because the Monitor did not answer"
    )
    # Control: a Monitor that answers without a fresh reading is still unknown usage.
    monkeypatch.setattr(mp.urllib.request, "urlopen", lambda *_a, **_k: io.StringIO('{"agents": {}}'))
    assert reason() == "MODEL_HEADROOM_USAGE_UNKNOWN: claude-opus-5-5 has no fresh plan usage reading"


def test_native_claude_alias_is_paused_with_its_family() -> None:
    policy = {"pauses": [{"pattern": "claude-opus-*", "until": "2999-01-01T00:00:00Z"}]}
    for alias in ("opus", "Opus", "opus[1m]"):
        assert mp.refusal_reason(alias, policy=policy, now=NOW, used_pct=lambda _l: None)
    assert mp.refusal_reason("sonnet", policy=policy, now=NOW, used_pct=lambda _l: None) is None


def test_native_alias_matches_a_concrete_pause(monkeypatch) -> None:
    from lu_machinery.review import model_catalog

    catalog = {
        "models": {
            "claude-opus-5-4": {"family": "anthropic"},
            "claude-opus-5-5": {"family": "anthropic"},
            "claude-sonnet-5-5": {"family": "anthropic"},
        }
    }
    monkeypatch.setattr(model_catalog, "load_model_catalog", lambda *a, **k: catalog)
    policy = {"pauses": [{"pattern": "claude-opus-5-5", "until": "2999-01-01T00:00:00Z"}]}
    for alias in ("opus", "opus[1m]"):
        assert mp.refusal_reason(alias, policy=policy, now=NOW, used_pct=lambda _l: None)
    old = {"pauses": [{"pattern": "claude-opus-5-4", "until": "2999-01-01T00:00:00Z"}]}
    assert mp.refusal_reason("opus", policy=old, now=NOW, used_pct=lambda _l: None) is None


# --- #10619: the headroom stop reads the account a claude dispatch runs as -----------------


def _account(left: float | None, *, status: str = "ok") -> dict:
    window = {"left_pct": left, "resets_at": None, "pace": None, "pace_delta_pct": None, "leftover_pct": None}
    return {
        "session5h": dict(window, left_pct=100.0),
        "weekly": window,
        "updated": None,
        "age_s": 60.0,
        "stale": status == "stale",
        "status": status,
        "reason": None,
    }


def _accounts_payload(b_row: dict | None) -> dict:
    fresh = {"stale": False, "freshness": "fresh"}
    return {
        "agents": {
            "claude": {"status": "hot", "codexbar": {**fresh, "weekly_used_pct": 84}},
            "codex": {"status": "cool", "codexbar": {**fresh, "weekly_used_pct": 30}},
        },
        "claude_accounts": {} if b_row is None else {"claude:b": b_row},
    }


def _serve(monkeypatch, payload: dict) -> None:
    import io

    monkeypatch.setattr(mp.urllib.request, "urlopen", lambda *a, **k: io.StringIO(json.dumps(payload)))


@pytest.mark.parametrize(
    ("b_row", "expected"),
    [
        (_account(89.0), 11.0),
        (_account(15.0), 85.0),
        (_account(89.0, status="stale"), None),
        ({**_account(89.0), "stale": True}, None),
        (_account(None, status="unknown"), None),
        (_account(None), None),
        (_account(101.0), None),
        (None, None),
    ],
)
def test_selected_claude_account_reads_only_its_own_fresh_row(monkeypatch, b_row, expected) -> None:
    _serve(monkeypatch, _accounts_payload(b_row))
    assert mp.routing_budget_used_pct("claude", account=account("b")) == expected
    # Without its own row the default account uses the lane probe.
    for default in (HOST_ACCOUNT, account("a"), account("a", "default-file")):
        assert mp.routing_budget_used_pct("claude", account=default) == 84.0
    assert mp.routing_budget_used_pct("codex", account=account("b")) == 30.0
    # #10630: no account named, or one unresolved, never reads a claude meter.
    for unnamed in (None, unresolved("claude_account_default_file_invalid")):
        assert mp.routing_budget_used_pct("claude", account=unnamed) is None
        assert mp.routing_budget_used_pct("codex", account=unnamed) == 30.0
    # An account row wins over a stale lane, including for the default account.
    if b_row is not None:
        payload = _accounts_payload(None)
        payload["agents"]["claude"]["codexbar"].update(stale=True, freshness="stale_last_good")
        payload["claude_accounts"] = {"claude:a": b_row}
        _serve(monkeypatch, payload)
        assert mp.routing_budget_used_pct("claude", account=HOST_ACCOUNT) == expected


def _rate_limited_row() -> dict:
    window = {"left_pct": None, "resets_at": None, "pace": None, "pace_delta_pct": None, "leftover_pct": None}
    return {
        "session5h": dict(window),
        "weekly": dict(window),
        "updated": None,
        "age_s": None,
        "stale": False,
        "status": "unknown",
        "reason": "rate_limited",
    }


def test_default_account_unusable_row_cannot_borrow_the_fresh_lane_or_its_reset(monkeypatch) -> None:
    """A rate-limited account must not pass an active cap using a fresh host copy."""
    fresh = {"stale": False, "freshness": "fresh", "weekly_used_pct": 42.0}
    _serve(monkeypatch, {
        "agents": {"claude": {"status": "cool", "codexbar": fresh}},
        "claude_accounts": {"claude:a": _rate_limited_row()},
    })
    assert mp.routing_budget_used_pct("claude", account=HOST_ACCOUNT) is None
    assert mp.routing_budget_used_pct("claude", account=account("a")) is None
    assert mp.routing_budget_used_pct("claude", account=account("b")) is None
    policy = {"headroom": [{"lane": "claude", "pattern": "claude-*", "max_weekly_used_pct": 87}]}
    assert (
        mp.refusal_reason("claude-opus-5-5", policy=policy, now=NOW, used_pct=mp.account_used_pct(HOST_ACCOUNT))
        == "MODEL_HEADROOM_USAGE_UNKNOWN: claude-opus-5-5 has no fresh plan usage reading"
    )
    # A current lane window cannot revive the expired account observation.
    stale_row = _rate_limited_row()
    stale_row["stale"] = True
    stale_row["weekly"]["resets_at"] = "2020-01-01T00:00:00Z"
    current = {"stale": False, "freshness": "fresh", "weekly_used_pct": 42.0, "weekly_resets_at": "2027-01-01T00:00:00Z"}
    _serve(monkeypatch, {
        "agents": {"claude": {"status": "cool", "codexbar": current}},
        "claude_accounts": {"claude:a": stale_row},
    })
    assert mp.routing_budget_used_pct("claude", account=HOST_ACCOUNT) is None


def test_stale_lane_still_refuses_when_the_default_account_row_is_not_a_reading(monkeypatch) -> None:
    """An unknown row must not make a stale lane count as a fresh plan reading."""
    stale = {"stale": True, "freshness": "stale_last_good", "weekly_used_pct": 42.0}
    _serve(monkeypatch, {
        "agents": {"claude": {"status": "cool", "codexbar": stale}},
        "claude_accounts": {"claude:a": _rate_limited_row()},
    })
    assert mp.routing_budget_used_pct("claude", account=HOST_ACCOUNT) is None
    policy = {"headroom": [{"lane": "claude", "pattern": "claude-*", "max_weekly_used_pct": 87}]}
    assert mp.refusal_reason(
        "claude-opus-5-5", policy=policy, now=NOW, used_pct=mp.account_used_pct(HOST_ACCOUNT)
    ) == "MODEL_HEADROOM_USAGE_UNKNOWN: claude-opus-5-5 has no fresh plan usage reading"
    # A probe flagged fresh whose weekly window has already reset is the old window.
    expired = {"stale": False, "freshness": "fresh", "weekly_used_pct": 42.0, "weekly_resets_at": "2020-01-01T00:00:00Z"}
    _serve(monkeypatch, {
        "agents": {"claude": {"status": "cool", "codexbar": expired}},
        "claude_accounts": {"claude:a": _rate_limited_row()},
    })
    assert mp.routing_budget_used_pct("claude", account=HOST_ACCOUNT) is None
    assert mp.refusal_reason(
        "claude-opus-5-5", policy=policy, now=NOW, used_pct=mp.account_used_pct(HOST_ACCOUNT)
    ) == "MODEL_HEADROOM_USAGE_UNKNOWN: claude-opus-5-5 has no fresh plan usage reading"


def test_account_reader_holds_only_on_the_selected_accounts_meter(monkeypatch) -> None:
    policy = {"headroom": [{"lane": "claude", "pattern": "claude-*", "max_weekly_used_pct": 80}]}
    _serve(monkeypatch, _accounts_payload(_account(89.0)))
    reader = mp.account_used_pct(account("b"))
    assert mp.refusal_reason("claude-opus-5-5", policy=policy, now=NOW, used_pct=reader) is None
    for default in (HOST_ACCOUNT, account("a")):
        held = mp.refusal_reason("claude-opus-5-5", policy=policy, now=NOW, used_pct=mp.account_used_pct(default))
        assert held == "MODEL_HEADROOM: claude-opus-5-5 is held for plan headroom"
    # An unnamed or unresolved account has no meter, so an active cap refuses it.
    for unnamed in (None, unresolved("claude_account_binding_missing")):
        held = mp.refusal_reason("claude-opus-5-5", policy=policy, now=NOW, used_pct=mp.account_used_pct(unnamed))
        assert held == "MODEL_HEADROOM_USAGE_UNKNOWN: claude-opus-5-5 has no fresh plan usage reading"


def test_usage_readers_require_a_named_claude_account(monkeypatch) -> None:
    """#10630 row 1: there is no default account; a bare label or a missing account fails loudly."""
    _serve(monkeypatch, _accounts_payload(_account(89.0)))
    with pytest.raises(TypeError, match="missing 1 required keyword-only argument: 'account'"):
        mp.routing_budget_used_pct("claude")
    for bare in ("b", "a"):
        with pytest.raises(TypeError, match="named ClaudeAccount"):
            mp.routing_budget_used_pct("claude", account=bare)
        with pytest.raises(TypeError, match="named ClaudeAccount"):
            mp.account_used_pct(bare)
    with pytest.raises(TypeError, match="used_pct"):
        mp.refuse_paused_models(["claude-opus-5-5"], policy={"headroom": []}, now=NOW)


@pytest.mark.parametrize("case,expected", [
    ("ban", "MODEL_ROLE_BANNED"), ("other_role", None), ("expired", None), ("future", None),
    ("trial", "MODEL_ROLE_TRIAL_SHADOW_REQUIRED"), ("shadow", None),
    ("missing_role", "MODEL_ROLE_REQUIRED"), ("malformed", "MODEL_ROLE_POLICY_INVALID"),
    ("caller_failure", "MODEL_ROLE_POLICY_INVALID"), ("forged_source", "MODEL_ROLE_POLICY_INVALID"),
    ("wrong_model", "MODEL_ROLE_POLICY_INVALID"), ("alias", "MODEL_ROLE_BANNED"),
    ("unknown_model", "MODEL_ROLE_POLICY_INVALID"),
    ("review_flags_ban", "MODEL_ROLE_BANNED"),
    ("review_flags_trial", "MODEL_ROLE_TRIAL_SHADOW_REQUIRED"),
])
def test_role_policy_validation_and_expiry(tmp_path, monkeypatch, case, expected):
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    task = {"task_id": "role-run", "model": "claude-opus-5-6", "status": "timeout", "duration_s": 12,
            "started_at": "2026-10-09T12:00:00Z", "kill_reason": "hard_timeout",
            "error": "process deadline exceeded"}
    (tasks / "role-run.json").write_text(json.dumps(task))
    run = {"task_id": "role-run", "status": "timeout", "duration_s": 12, "timeout_source": "caller",
           "cause": "process deadline exceeded", "model_failure": False}
    entry = {"model": "claude-opus-5-6", "roles": ["review"], "reason": "Decision citing role-run",
             "start": "2026-10-10T00:00:00Z", "review_date": "2026-10-12T00:00:00Z", "decided_by": "cto",
             "evidence": {"window_start": "2026-10-09T00:00:00Z", "window_end": "2026-10-10T00:00:00Z",
                          "dispatch_records": [run]}}
    policy = {"bans": [entry], "trials": []}
    roles, model, shadow = {"review"}, "claude-opus-5-6", False
    if case == "other_role":
        roles = {"implementation"}
    elif case == "expired":
        entry["review_date"] = NOW.isoformat()
    elif case == "future":
        entry["start"] = "2026-10-11T00:00:00Z"
    elif case in {"trial", "shadow"}:
        policy = {"bans": [], "trials": [entry]}
        shadow = case == "shadow"
    elif case == "missing_role":
        roles = set()
    elif case == "malformed":
        entry["roles"] = "review"
    elif case == "caller_failure":
        run["model_failure"] = True
    elif case == "forged_source":
        run.update(timeout_source="provider", model_failure=True)
    elif case == "wrong_model":
        task["model"] = "gpt-6.1-sol"
        (tasks / "role-run.json").write_text(json.dumps(task))
    elif case == "alias":
        model = "opus[1m]"  # The alias runs the newest catalog Opus.
        entry["model"] = task["model"] = "claude-opus-5-6"
        (tasks / "role-run.json").write_text(json.dumps(task))
    elif case == "unknown_model":
        entry["model"] = "unknown-model"
    elif case == "review_flags_trial":
        policy = {"bans": [], "trials": [entry]}
    path = tmp_path / "model-roles.json"
    path.write_text(json.dumps(policy))
    monkeypatch.setenv("LU_MODEL_ROLES_FILE", str(path))
    reason = mp.role_refusal_reason(model, roles, now=NOW, shadow=shadow)
    assert (reason.split(":", 1)[0] if reason else None) == expected
    if case.startswith("review_flags_"):
        # A non-review research role must not hide review activity at either admission boundary.
        for field, value in [
            ("review_mode", "cross_family"), ("review_mode", "red_team"), ("type", "review"),
            ("pr", 42), ("review_attempt", {"review_id": "r1"}), ("require_review_verdict", True),
            ("review_profile", "code"), ("review_author_model", "gpt-6.1-sol"),
            ("risk", "critical"), ("review_risk", "critical"), ("language_lane", "ukrainian"),
            ("subject_seat", ["codex"]), ("subject_family", ["openai"]),
            ("review_subject_seats", ["codex"]), ("review_subject_families", ["openai"]),
        ]:
            inferred = mp.dispatch_roles({"research_role": "authoring", "mode": "read-only", field: value})
            reason = mp.role_refusal_reason(model, inferred, now=NOW)
            assert (reason.split(":", 1)[0] if reason else None) == expected, (field, value)
        assert mp.dispatch_roles({"research_role": "authoring", "mode": "read-only"}) == {"authoring"}


def test_reading_with_a_past_resets_at_is_not_used_as_headroom(monkeypatch) -> None:
    """#12467: a fresh-flagged reading from before its window reset is the old window's, so it reads unknown."""
    monkeypatch.setattr(
        mp, "routing_budget_used_pct", getattr(mp.routing_budget_used_pct, "__wrapped__", mp.routing_budget_used_pct),
    )
    now = datetime(2026, 11, 2, 7, 21, tzinfo=UTC)
    before, after = "2026-11-02T07:00:00Z", "2026-11-09T07:00:00Z"

    def probe(resets_at: object) -> dict:
        return {"stale": False, "freshness": "fresh", "weekly_used_pct": 99, "weekly_resets_at": resets_at}

    def read(lane: str, payload: dict, account=HOST_ACCOUNT) -> float | None:
        _serve(monkeypatch, payload)
        return mp.routing_budget_used_pct(lane, account=account, now=now)

    def lanes(resets_at: object) -> dict:
        return {"agents": {"claude": {"status": "hot", "codexbar": probe(resets_at)},
                           "codex": {"status": "hot", "codexbar": probe(resets_at)}}}

    # lane probe (the default account's fallback, and a non-claude lane), ISO string and epoch seconds
    epoch = int(datetime(2026, 11, 2, 7, 0, tzinfo=UTC).timestamp())
    for resets_at in (before, "2026-11-02T07:00:00", epoch, epoch * 1000):
        assert read("claude", lanes(resets_at)) is None
        assert read("codex", lanes(resets_at)) is None
    assert read("claude", lanes(after)) == 99.0
    assert read("codex", lanes(None)) == 99.0  # no resets_at is no evidence
    assert read("codex", lanes("soon")) == 99.0
    assert read("codex", lanes(10**400)) == 99.0  # overflowing numbers are unparseable, not an error

    # the account's own row
    for resets_at, expected in ((before, None), (after, 11.0)):
        row = _account(89.0)
        row["weekly"]["resets_at"] = resets_at
        assert read("claude", _accounts_payload(row), account("b")) == expected

    # AGY Claude windows: unset Unix-epoch sentinels (<= 1970-01-01T00:00:00Z) mean
    # no reset was reported, not a passed window; real past resets still fail closed.
    fresh = _agy_window_payload(10.0)
    windows = fresh["agents"]["gemini"]["claude_gpt_windows"]
    for sentinel in ("1970-01-01T00:00:00Z", "1969-12-31T23:59:59Z", 0, -1):
        for key in ("five_hour", "weekly"):
            windows[key]["resets_at"] = sentinel
        assert read(mp.AGY_CLAUDE_WINDOW_LANE, fresh) == 10.0
    for key in ("five_hour", "weekly"):
        windows[key]["resets_at"] = after
    assert read(mp.AGY_CLAUDE_WINDOW_LANE, fresh) == 10.0
    windows["five_hour"]["resets_at"] = before
    assert read(mp.AGY_CLAUDE_WINDOW_LANE, fresh) is None


def test_headroom_read_right_after_startup_returns_reading_or_typed_unknown(monkeypatch) -> None:
    """#12512 (cold-start read timeout): a read issued while the Monitor is still filling waits, bounded.

    First attempts time out as a restarting Monitor does; the read then gets a
    reading. A Monitor that never answers still raises the typed unavailable
    error within the bound, never an admit.
    """
    import io

    monkeypatch.setattr(mp, "_monitor_wait_spent_at", None)
    payload = {"agents": {}}
    attempts = {"n": 0}

    def cold_then_ready(*_a, **_k):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise TimeoutError("timed out")
        return io.StringIO(json.dumps(payload))

    monkeypatch.setattr(mp, "_MONITOR_RETRY_PAUSE_S", 0.0)
    monkeypatch.setattr(mp.urllib.request, "urlopen", cold_then_ready)
    assert mp.routing_budget_used_pct("codex", account=HOST_ACCOUNT) is None  # a reading, not unavailable
    assert attempts["n"] == 3

    attempts["n"] = -10**9  # never ready
    monkeypatch.setattr(mp, "_MONITOR_READY_WAIT_S", 0.05)
    monkeypatch.setattr(mp, "_MONITOR_RETRY_PAUSE_S", 0.01)
    with pytest.raises(mp.MonitorUnavailable):
        mp.routing_budget_used_pct("codex", account=HOST_ACCOUNT)
    # A second read in the same walk (another reviewer candidate) must not wait again.
    spent = attempts["n"]
    with pytest.raises(mp.MonitorUnavailable):
        mp.routing_budget_used_pct("codex", account=HOST_ACCOUNT)
    assert attempts["n"] == spent + 1


def test_headroom_read_waits_out_a_whole_measured_restart_window(monkeypatch) -> None:
    """Defect (readiness wait shorter than a restart): a read started at an API stop was refused.

    Measured restarts kept routing-budget silent for up to 68 s, past the old 30 s
    wait, so admission refused with MODEL_HEADROOM_MONITOR_UNAVAILABLE. Each attempt
    hangs on the held socket until its timeout; the Monitor answers 68 s after the stop.
    """
    import io
    import types

    clock = {"t": 0.0}

    def held_until_ready(_url, timeout):
        if clock["t"] + timeout < 68.0:
            clock["t"] += timeout
            raise TimeoutError("timed out")
        clock["t"] = max(clock["t"], 68.0)
        fresh = {"stale": False, "freshness": "fresh", "weekly_used_pct": 50}
        return io.StringIO(json.dumps({"agents": {"claude": {"status": "warm", "codexbar": fresh}}}))

    def sleep(seconds):
        clock["t"] += seconds

    monkeypatch.setattr(mp, "time", types.SimpleNamespace(monotonic=lambda: clock["t"], sleep=sleep))
    monkeypatch.setattr(mp, "_monitor_wait_spent_at", None)
    monkeypatch.setattr(mp.urllib.request, "urlopen", held_until_ready)
    policy = {"headroom": [{"lane": "claude", "pattern": "claude-*", "max_weekly_used_pct": 90}]}
    assert mp.refusal_reason("claude-opus-5-5", policy=policy, used_pct=mp.account_used_pct(HOST_ACCOUNT)) is None


def test_agy_claude_window_headroom_isolates_account_a_and_b_from_snapshot_view(monkeypatch) -> None:
    """Defect class (#2552 AC-02): AGY account b Claude headroom reads account a's window or hits live Monitor
    instead of evaluating ``agy_claude:b`` from the supplied snapshot view, in either direction."""
    monkeypatch.setattr(
        mp, "routing_budget_used_pct", getattr(mp.routing_budget_used_pct, "__wrapped__", mp.routing_budget_used_pct),
    )

    def boom(*_a, **_k):
        raise AssertionError("snapshot-backed headroom check must not perform a live HTTP request")

    monkeypatch.setattr(mp.urllib.request, "urlopen", boom)
    future = (datetime.now(UTC) + timedelta(days=3)).isoformat().replace("+00:00", "Z")

    def row(five_hour: float, weekly: float) -> dict:
        windows = {
            "five_hour": {"used_pct": five_hour, "remaining_pct": 100.0 - five_hour, "resets_at": future},
            "weekly": {"used_pct": weekly, "remaining_pct": 100.0 - weekly, "resets_at": future},
        }
        return {
            "status": "cool",
            "claude_gpt_windows": windows,
            "codexbar": {"stale": False, "freshness": "fresh", "claude_gpt_windows": windows},
        }

    # Account a exhausted (100% weekly), account b healthy (21% 5h, 10.5% weekly).
    view_a_exhausted = {
        "agents": {"gemini": row(0.0, 100.0)},
        "agy_accounts": {"agy:claude_gpt:b": row(21.0, 10.5)},
    }
    policy_b = mp.policy_for_seat("agy", review=True, agy_account="b")
    policy_a = mp.policy_for_seat("agy", review=True, agy_account="a")
    assert any(entry.get("lane") == mp.AGY_B_CLAUDE_WINDOW_LANE for entry in policy_b["headroom"])
    assert any(entry.get("lane") == mp.AGY_CLAUDE_WINDOW_LANE for entry in policy_a["headroom"])
    reader = mp.account_used_pct(HOST_ACCOUNT, view=view_a_exhausted)
    assert mp.refusal_reason("claude-opus-5-5-high", policy=policy_b, now=NOW, used_pct=reader) is None
    assert "MODEL_HEADROOM:" in (mp.refusal_reason("claude-opus-5-5-high", policy=policy_a, now=NOW, used_pct=reader) or "")

    # Reverse direction: account a healthy (10%), account b exhausted (100%) or missing.
    view_b_exhausted = {
        "agents": {"gemini": row(5.0, 10.0)},
        "agy_accounts": {"agy:claude_gpt:b": row(5.0, 100.0)},
    }
    reader_rev = mp.account_used_pct(HOST_ACCOUNT, view=view_b_exhausted)
    assert "MODEL_HEADROOM:" in (mp.refusal_reason("claude-opus-5-5-high", policy=policy_b, now=NOW, used_pct=reader_rev) or "")
    assert mp.refusal_reason("claude-opus-5-5-high", policy=policy_a, now=NOW, used_pct=reader_rev) is None

    view_b_missing = {"agents": {"gemini": row(5.0, 10.0)}, "agy_accounts": {}}
    reader_missing = mp.account_used_pct(HOST_ACCOUNT, view=view_b_missing)
    assert "MODEL_HEADROOM_USAGE_UNKNOWN:" in (
        mp.refusal_reason("claude-opus-5-5-high", policy=policy_b, now=NOW, used_pct=reader_missing) or ""
    )

    # Saved-snapshot expiry (F2): fetched_at older than credit_max_age_s fails closed
    # even when stored age_s=0.1, freshness="fresh", stale=False, and resets_at is in the future.
    expired_fetched = (datetime.now(UTC) - timedelta(minutes=20)).isoformat().replace("+00:00", "Z")
    expired_row = row(10.0, 10.5)
    expired_row["age_s"] = 0.1
    expired_row["fetched_at"] = expired_fetched
    expired_row["codexbar"]["age_s"] = 0.1
    expired_row["codexbar"]["fetched_at"] = expired_fetched
    view_b_expired = {
        "agents": {"gemini": row(0.0, 100.0)},
        "agy_accounts": {"agy:claude_gpt:b": expired_row},
    }
    reader_expired = mp.account_used_pct(HOST_ACCOUNT, view=view_b_expired)
    assert "MODEL_HEADROOM_USAGE_UNKNOWN:" in (
        mp.refusal_reason("claude-opus-5-5-high", policy=policy_b, now=NOW, used_pct=reader_expired) or ""
    )

    # Unavailable AGY Claude windows on both accounts (F5, e.g. Monitor cache miss saved to file):
    # must fail closed as MODEL_HEADROOM_USAGE_UNKNOWN directly from view without any live Monitor read.
    unavailable_row = {"status": "unknown", "freshness": "unavailable", "stale": True, "codexbar": {"freshness": "unavailable", "stale": True}}
    view_both_unavailable = {
        "agents": {"gemini": unavailable_row},
        "agy_accounts": {"agy:claude_gpt:b": unavailable_row},
    }
    reader_unavail = mp.account_used_pct(HOST_ACCOUNT, view=view_both_unavailable)
    assert "MODEL_HEADROOM_USAGE_UNKNOWN:" in (
        mp.refusal_reason("claude-opus-5-5-high", policy=policy_a, now=NOW, used_pct=reader_unavail) or ""
    )
    assert "MODEL_HEADROOM_USAGE_UNKNOWN:" in (
        mp.refusal_reason("claude-opus-5-5-high", policy=policy_b, now=NOW, used_pct=reader_unavail) or ""
    )


def test_account_used_pct_with_view_compatible_with_two_arg_routing_budget_monkeypatch(monkeypatch) -> None:
    """Defect class (PR #2554 F1): downstream consumer fixtures monkeypatch ``routing_budget_used_pct``
    with a 2-arg ``(lane, *, account, now=None)`` signature that does not accept ``view=``; passing
    ``view`` to ``account_used_pct`` must not raise ``TypeError`` on either minimal stubs or AGY snapshots."""
    calls: list[str] = []

    def legacy_consumer_stub(lane: str, *, account, now=None):
        calls.append(lane)
        if lane == mp.AGY_CLAUDE_WINDOW_LANE:
            return 0.0
        return 10.0

    monkeypatch.setattr(mp, "routing_budget_used_pct", legacy_consumer_stub)
    policy_a = mp.policy_for_seat("agy", review=True, agy_account="a")
    policy_b = mp.policy_for_seat("agy", review=True, agy_account="b")

    # Minimal synthetic routing snapshot (no claude_gpt_windows): delegates to legacy 2-arg stub without TypeError.
    minimal_snapshot = {"agents": {"gemini": {"status": "cool"}, "codex": {"status": "cool"}}}
    reader_min = mp.account_used_pct(HOST_ACCOUNT, view=minimal_snapshot)
    assert mp.refusal_reason("claude-opus-5-5-high", policy=policy_a, now=NOW, used_pct=reader_min) is None
    assert calls == [mp.AGY_CLAUDE_WINDOW_LANE]

    # AGY-window-bearing snapshot: reads account a/b directly from view without raising TypeError.
    future = (datetime.now(UTC) + timedelta(days=3)).isoformat().replace("+00:00", "Z")
    fresh_fetched = (datetime.now(UTC) - timedelta(seconds=10)).isoformat().replace("+00:00", "Z")

    def agy_row(used: float) -> dict:
        windows = {
            "five_hour": {"used_pct": used, "remaining_pct": 100.0 - used, "resets_at": future},
            "weekly": {"used_pct": used, "remaining_pct": 100.0 - used, "resets_at": future},
        }
        return {
            "status": "cool",
            "claude_gpt_windows": windows,
            "codexbar": {"stale": False, "freshness": "fresh", "age_s": 10.0, "fetched_at": fresh_fetched, "claude_gpt_windows": windows},
        }

    agy_snapshot = {
        "agents": {"gemini": agy_row(100.0)},
        "agy_accounts": {"agy:claude_gpt:b": agy_row(10.5)},
    }
    reader_agy = mp.account_used_pct(HOST_ACCOUNT, view=agy_snapshot)
    assert mp.refusal_reason("claude-opus-5-5-high", policy=policy_b, now=NOW, used_pct=reader_agy) is None
    assert "MODEL_HEADROOM:" in (mp.refusal_reason("claude-opus-5-5-high", policy=policy_a, now=NOW, used_pct=reader_agy) or "")


def test_transient_not_probed_revalidation_does_not_refuse_claude_start(monkeypatch) -> None:
    """Defect class (#3170): a warm routing-budget read after a routine login/credential rewrite
    temporarily returns ``status='unknown', reason_code='not_probed'`` while Monitor revalidates
    in the background, refusing a valid Claude start with MODEL_HEADROOM_USAGE_UNKNOWN."""
    import io
    import types

    policy = {"headroom": [{"lane": "claude", "pattern": "claude-*", "max_weekly_used_pct": 87}]}
    clock = {"t": 0.0}

    def fake_sleep(seconds: float) -> None:
        clock["t"] += seconds

    monkeypatch.setattr(mp, "time", types.SimpleNamespace(monotonic=lambda: clock["t"], sleep=fake_sleep))
    monkeypatch.setattr(mp, "_monitor_wait_spent_at", None)

    def _unknown_row(reason_code: str) -> dict:
        window = {"left_pct": None, "resets_at": None, "pace": None, "pace_delta_pct": None, "leftover_pct": None}
        return {
            "session5h": dict(window),
            "weekly": dict(window),
            "updated": None,
            "age_s": None,
            "stale": False,
            "status": "unknown",
            "reason_code": reason_code,
        }

    # 1. Transient not_probed -> revalidated ok: start is admitted.
    responses = iter([
        _accounts_payload(_unknown_row("not_probed")),
        _accounts_payload(_account(80.0)),
    ])
    calls = {"n": 0}

    def serve_seq(*_a, **_k):
        calls["n"] += 1
        return io.StringIO(json.dumps(next(responses)))

    monkeypatch.setattr(mp.urllib.request, "urlopen", serve_seq)
    assert (
        mp.refusal_reason("claude-sonnet-5-6", policy=policy, now=NOW, used_pct=mp.account_used_pct(account("b")))
        is None
    )
    assert calls["n"] == 2

    # 2. Persistent not_probed (genuinely unprobed): still refuses after bounded wait (AC-04).
    clock["t"] = 0.0
    calls["n"] = 0
    monkeypatch.setattr(
        mp.urllib.request,
        "urlopen",
        lambda *_a, **_k: (calls.__setitem__("n", calls["n"] + 1), io.StringIO(json.dumps(_accounts_payload(_unknown_row("not_probed")))))[1],
    )
    reason = mp.refusal_reason("claude-sonnet-5-6", policy=policy, now=NOW, used_pct=mp.account_used_pct(account("b")))
    assert reason == "MODEL_HEADROOM_USAGE_UNKNOWN: claude-sonnet-5-6 has no fresh plan usage reading"
    assert calls["n"] >= 2

    # 3. Revalidation settles to a real refusal code: stops immediately and refuses (AC-04).
    clock["t"] = 0.0
    calls["n"] = 0
    refused_seq = iter([
        _accounts_payload(_unknown_row("not_probed")),
        _accounts_payload(_unknown_row("claude_account_unverified")),
    ])
    monkeypatch.setattr(
        mp.urllib.request,
        "urlopen",
        lambda *_a, **_k: (calls.__setitem__("n", calls["n"] + 1), io.StringIO(json.dumps(next(refused_seq))))[1],
    )
    reason = mp.refusal_reason("claude-sonnet-5-6", policy=policy, now=NOW, used_pct=mp.account_used_pct(account("b")))
    assert reason == "MODEL_HEADROOM_USAGE_UNKNOWN: claude-sonnet-5-6 has no fresh plan usage reading"
    assert calls["n"] == 2

    # 4. Stale/expired reading: never retries and still refuses (AC-04).
    clock["t"] = 0.0
    calls["n"] = 0
    monkeypatch.setattr(
        mp.urllib.request,
        "urlopen",
        lambda *_a, **_k: (calls.__setitem__("n", calls["n"] + 1), io.StringIO(json.dumps(_accounts_payload(_account(80.0, status="stale")))))[1],
    )
    reason = mp.refusal_reason("claude-sonnet-5-6", policy=policy, now=NOW, used_pct=mp.account_used_pct(account("b")))
    assert reason == "MODEL_HEADROOM_USAGE_UNKNOWN: claude-sonnet-5-6 has no fresh plan usage reading"
    assert calls["n"] == 1

"""Tests for handoff_ready — the machine-checked readiness predicate (#3138).

All git/gh/API calls are monkeypatched so the predicate logic is exercised with
no network, no repo state, and no gh auth.
"""

from __future__ import annotations

import lu_machinery.orchestration.handoff_ready as hr


def _all_ok(monkeypatch):
    monkeypatch.setattr(hr, "check_tree_clean", lambda: (hr.OK, "clean"))
    monkeypatch.setattr(hr, "check_no_inflight", lambda: (hr.OK, "0 in flight"))
    monkeypatch.setattr(hr, "check_branch_pushed", lambda b: (hr.OK, "pushed"))
    monkeypatch.setattr(hr, "check_pr_checks", lambda pr: (hr.OK, "green"))


def test_ready_when_all_ok(monkeypatch):
    _all_ok(monkeypatch)
    rep = hr.evaluate("br", 5)
    assert rep["ready"] is True


def test_red_blocks_ready(monkeypatch):
    _all_ok(monkeypatch)
    monkeypatch.setattr(hr, "check_tree_clean", lambda: (hr.RED, "3 uncommitted"))
    assert hr.evaluate("br", 5)["ready"] is False


def test_unknown_blocks_ready(monkeypatch):
    """Anti-fabrication: a check you could not run ⇒ NOT ready (#M-4)."""
    _all_ok(monkeypatch)
    monkeypatch.setattr(hr, "check_pr_checks", lambda pr: (hr.UNKNOWN, "gh unavailable"))
    assert hr.evaluate("br", 5)["ready"] is False


def test_branch_pushed_logic(monkeypatch):
    state = {"remote": ""}

    def fake_git(*args):
        if args[0] == "rev-parse":
            return 0, "abc123def"
        if args[0] == "ls-remote":
            return 0, state["remote"]
        return 1, ""

    monkeypatch.setattr(hr, "_git", fake_git)

    state["remote"] = "abc123def\trefs/heads/br"
    assert hr.check_branch_pushed("br")[0] == hr.OK  # local == origin

    state["remote"] = "0000000ff\trefs/heads/br"
    assert hr.check_branch_pushed("br")[0] == hr.RED  # unpushed commits

    state["remote"] = ""
    assert hr.check_branch_pushed("br")[0] == hr.RED  # not pushed at all


def test_no_inflight_logic(monkeypatch):
    import json

    class _Resp:
        def __init__(self, payload):
            self._p = payload.encode()

        def read(self):
            return self._p

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(
        hr.urllib.request, "urlopen", lambda *a, **k: _Resp(json.dumps({"total": 0, "tasks": []}))
    )
    assert hr.check_no_inflight()[0] == hr.OK

    monkeypatch.setattr(
        hr.urllib.request,
        "urlopen",
        lambda *a, **k: _Resp(json.dumps({"total": 2, "tasks": [{"task_id": "t1"}, {"task_id": "t2"}]})),
    )
    assert hr.check_no_inflight()[0] == hr.RED


def test_empty_rollup_is_unknown(monkeypatch):
    # a PR with zero status checks must NOT report green/ready (anti-fabrication)
    monkeypatch.setattr(
        hr, "_gh_json", lambda *a: (0, {"statusCheckRollup": [], "state": "OPEN", "mergeStateStatus": "UNKNOWN"})
    )
    assert hr.check_pr_checks(5)[0] == hr.UNKNOWN


def test_merge_state_blocked_is_red(monkeypatch):
    # all checks green but mergeStateStatus BLOCKED/DIRTY/BEHIND ⇒ not mergeable ⇒ RED
    for state in ("BLOCKED", "DIRTY", "BEHIND"):
        monkeypatch.setattr(
            hr,
            "_gh_json",
            lambda *a, _s=state: (0, {"statusCheckRollup": [{"conclusion": "SUCCESS", "name": "ci"}], "state": "OPEN", "mergeStateStatus": _s}),
        )
        assert hr.check_pr_checks(5)[0] == hr.RED, state


def test_superseded_cancelled_check_is_ok(monkeypatch):
    rollup = [
        {"name": "Ruff", "conclusion": "CANCELLED", "workflowName": "CI", "startedAt": "2026-09-19T02:49:59Z"},
        {"name": "Ruff", "conclusion": "SUCCESS", "workflowName": "CI", "startedAt": "2026-09-19T02:50:11Z"},
    ]
    monkeypatch.setattr(
        hr,
        "_gh_json",
        lambda *a: (0, {"statusCheckRollup": rollup, "state": "OPEN", "mergeStateStatus": "CLEAN"}),
    )
    status, detail = hr.check_pr_checks(8264)
    assert status == hr.OK
    assert "CANCELLED" not in detail


def test_cancelled_without_workflow_identity_stays_red(monkeypatch):
    rollup = [
        {"name": "Ruff", "conclusion": "CANCELLED", "startedAt": "2026-09-19T02:49:59Z"},
        {"name": "Ruff", "conclusion": "SUCCESS", "startedAt": "2026-09-19T02:50:11Z"},
    ]
    monkeypatch.setattr(
        hr,
        "_gh_json",
        lambda *a: (0, {"statusCheckRollup": rollup, "state": "OPEN", "mergeStateStatus": "CLEAN"}),
    )
    assert hr.check_pr_checks(8264)[0] == hr.RED


def test_merge_state_clean_is_ok(monkeypatch):
    monkeypatch.setattr(
        hr,
        "_gh_json",
        lambda *a: (0, {"statusCheckRollup": [{"conclusion": "SUCCESS", "name": "ci"}], "state": "OPEN", "mergeStateStatus": "CLEAN"}),
    )
    assert hr.check_pr_checks(5)[0] == hr.OK


def test_api_down_is_unknown(monkeypatch):
    def boom(*a, **k):
        raise OSError("connection refused")

    monkeypatch.setattr(hr.urllib.request, "urlopen", boom)
    assert hr.check_no_inflight()[0] == hr.UNKNOWN


def test_peer_reported_context_tokens_and_unknown_flow_into_coordinator_handoff(tmp_path, monkeypatch):
    """Defect class: peer-reported context tokens (including explicit unknown, stale/future timestamps,
    or window-exceeding counts) bypass coordinator_handoff validation or trigger false handoffs."""
    import json

    import pytest

    from lu_machinery.dispatcher import store
    from lu_machinery.orchestration import coordinator_handoff as ch

    tasks = tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    turn_id, nonce, now = "turn-placed-ctx", "a" * 32, 1_700_000_000.0
    record = {
        "schema_version": 2,
        "task_id": turn_id,
        "run_nonce": nonce,
        "agent": "claude",
        "model": "claude-opus-5-5",
        "status": "running",
        "mode": "workspace-write",
        "orchestrator": {"stream": "epic:11254"},
        "placement": {"server": "review-peer", "reason": "--server"},
    }
    (tasks / f"{turn_id}.json").write_text(json.dumps(record), encoding="utf-8")

    # Explicit unknown produces continue + context="unknown" and writes no request artifact.
    unknown_occ = ch.reported_occupancy(None, reason="transcript_unavailable", now=now)
    unknown_dec = ch.check(turn_id, nonce, now=now, occupancy=unknown_occ)
    assert (unknown_dec["action"], unknown_dec["context"], unknown_dec["reason"]) == (
        "continue", "unknown", "transcript_unavailable",
    )
    assert not ch.request_path(turn_id, nonce).exists()

    # Stale sample, future sample, and tokens > window fail closed to unknown.
    stale = ch.reported_occupancy(250_000, observed_at=now - 301.0, now=now)
    assert (stale.tokens, stale.reason) == (None, "stale_sample")
    future = ch.reported_occupancy(250_000, observed_at=now + 61.0, now=now)
    assert (future.tokens, future.reason) == (None, "undated_sample")
    overflow = ch.reported_occupancy(600_000, window_tokens=500_000, observed_at=now - 5.0, now=now)
    assert (overflow.tokens, overflow.reason) == (None, "ambiguous_sample")

    # Malformed values raise typed ValueError.
    for bad in (0, -10, True, "200000"):
        with pytest.raises(ValueError, match="coordinator_context_tokens_invalid"):
            ch.reported_occupancy(bad, now=now)
    with pytest.raises(ValueError, match="coordinator_context_reason_invalid"):
        ch.reported_occupancy(None, reason="Bad Reason!", now=now)

    # Below boundary (native_claude token safety net is 380K) does not publish a handoff request.
    below = ch.check(turn_id, nonce, now=now, occupancy=ch.reported_occupancy(379_999, observed_at=now - 10.0, now=now))
    assert (below["action"], below["context"], below["context_tokens"]) == ("continue", "below_boundary", 379_999)
    assert not ch.request_path(turn_id, nonce).exists()

    # At/above boundary publishes exactly once and repeats idempotently without modifying the task record.
    before_bytes = store.record_path(turn_id).read_bytes()
    crossed = ch.check(turn_id, nonce, now=now, occupancy=ch.reported_occupancy(380_000, observed_at=now - 5.0, now=now))
    assert (crossed["action"], crossed["duplicate"], crossed["request"]["context_tokens"]) == ("handoff", False, 380_000)
    again = ch.check(turn_id, nonce, now=now, occupancy=ch.reported_occupancy(395_000, observed_at=now - 1.0, now=now))
    assert (again["action"], again["duplicate"], again["request"]) == ("handoff", True, crossed["request"])
    assert store.record_path(turn_id).read_bytes() == before_bytes

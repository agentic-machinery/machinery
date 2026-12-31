"""Review rotation must stay bounded even when some publications never join."""

import json
import signal
import sys
from datetime import UTC, datetime

from lu_machinery.review import reviewer_resolver


def test_unmatched_publications_do_not_force_decoding_unrelated_review_rows(tmp_path, monkeypatch):
    """Skip old UTC publications and substring matches without dropping in-window offset timestamps."""
    stats = tmp_path / "model-stats"
    stats.mkdir()
    now = datetime(2026, 1, 9, 0, 30, tzinfo=UTC)
    publication = {
        "schema": "review-publication.v1",
        "repository": "example/project",
        "head": "a" * 40,
        "pr": 1,
        "verdict": "APPROVED",
        "published_at": "2026-01-01T22:00:00-03:00",  # Jan 2 in UTC, inside the window
    }
    ids = [f"review-{i}" for i in range(500)]
    with (stats / "publications.jsonl").open("w", encoding="utf-8") as publications:
        for tid in ids:
            print(json.dumps(dict(publication, task_id=tid)), file=publications)
            print(json.dumps(dict(publication, task_id=tid + "-old", published_at="2026-01-01T22:00:00Z")), file=publications)
    row = {
        "schema": "model-stats-row.v1",
        "harness": "codex",
        "model": "model-a",
        "effort": "high",
        "role": "review",
        "class": "code/high",
        "status": "done",
        "repo": "project",
        "repository": publication["repository"],
        "tokens": {"fresh_input": 10, "cached_input": 0, "output": 5},
        "pr": 1,
        "pinned_head": publication["head"],
    }
    with (stats / "rows.jsonl").open("w", encoding="utf-8") as rows:
        # Nested keys and permitted JSON whitespace must not hide a matching top-level ID.
        print(json.dumps({"extra": {"task_id": "other"}, **row, "task_id": ids[0]}, separators=(",", "  :  ")), file=rows)
        for tid in ids:
            print(json.dumps(dict(row, task_id=tid + "-unpublished", sample=ids[0])), file=rows)

    reads = 0
    decode = reviewer_resolver._load_ledger_line

    def counted_read(line):
        nonlocal reads
        reads += 1
        return decode(line)

    monkeypatch.setattr(reviewer_resolver, "_load_ledger_line", counted_read)
    assert reviewer_resolver.read_recent_review_counts(tmp_path, window_days=7, now=now) == {"model-a": 1}
    assert reads == len(ids) + 1  # in-window publications and the single matching review


def test_resolve_reviewer_stops_on_stalled_routing_before_the_ledger_scan(tmp_path, monkeypatch, capsys):
    """The CLI must arm its deadline before routing, even if the snapshot never arrives."""
    from lu_machinery.fleet import credit_lane
    from lu_machinery.review import closeout_cli

    state = tmp_path / "state.json"
    monkeypatch.delenv("LU_PLACED_WORKTREE", raising=False)
    monkeypatch.setattr(sys, "argv", [
        "closeout_cli", "--state-file", str(state), "resolve-reviewer", "--author-model", "codex",
        "--owned-path", "example.py",
    ])
    original_handler = signal.getsignal(signal.SIGALRM)

    def stalled_routing(*, timeout):
        assert signal.getsignal(signal.SIGALRM) is not original_handler
        assert 0 < signal.getitimer(signal.ITIMER_REAL)[0] <= 30
        signal.raise_signal(signal.SIGALRM)

    monkeypatch.setattr(credit_lane, "read_routing_budget", stalled_routing)
    assert closeout_cli.main() == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert "timed out" in error and "retry" in error.lower()
    assert not state.exists()
    assert signal.getsignal(signal.SIGALRM) is original_handler


def test_standalone_placed_worker_keeps_relay_deadline_for_a_slow_authority_reply(tmp_path, monkeypatch):
    """The local selection alarm must not discard a valid reply still within the transport budget."""
    from lu_machinery.fleet_comms import peer_relay
    from lu_machinery.review import closeout_cli

    state = tmp_path / "state.json"
    state.write_text(json.dumps({
        "target": {
            "mode": "pr", "base_sha": "a" * 40, "head_sha": "b" * 40, "changed_paths": ["example.py"],
            "non_test_loc": 1, "clean_tree": True, "description": "example PR", "base_ref_name": "main",
        },
        "target_args": {"mode": "pr", "pr": 17},
    }), encoding="utf-8")
    monkeypatch.setenv("LU_PLACED_WORKTREE", str(tmp_path))
    monkeypatch.setattr(sys, "argv", [
        "closeout_cli", "--state-file", str(state), "resolve-reviewer", "--author-model", "codex",
        "--repository", "example/project",
    ])
    reply = {"selected": {"name": "authority-seat"}}
    original_handler = signal.getsignal(signal.SIGALRM)

    def slow_reply(verb, fields):
        # Deliver the local expiry event during the relay call without a wall-clock delay.
        if signal.getsignal(signal.SIGALRM) is not original_handler:
            signal.raise_signal(signal.SIGALRM)
        return 0, json.dumps(reply)

    monkeypatch.setattr(peer_relay, "review_call", slow_reply)
    assert closeout_cli.main() == 0
    assert json.loads(state.read_text(encoding="utf-8"))["resolved_reviewer"] == reply


def test_safety_refused_family_switches_to_another_family_and_refuses_in_one_line_when_none_free(monkeypatch):
    """Defect class (#3170 AC-02): after a provider safety filter refuses a PR, the resolver asks the same family
    again instead of switching families or refusing in one line when no other qualified family is free."""
    from lu_machinery.fleet.claude_account_lane import resolve_route_account

    account = resolve_route_account(None, strict=False)
    healthy = {
        "agents": {
            "codex": {"status": "healthy", "remaining_pct": 80, "health": {"formal_review_healthy": True}},
            "agy": {"status": "healthy", "remaining_pct": 80, "health": {"formal_review_healthy": True}},
            "gemini": {"status": "healthy", "remaining_pct": 80, "health": {"formal_review_healthy": True}},
            "claude": {"status": "healthy", "remaining_pct": 80, "health": {"formal_review_healthy": True}},
        }
    }
    monkeypatch.setattr(reviewer_resolver, "_agy_account_usable", lambda _candidate: True)
    # Anthropic authored the PR and OpenAI hit its safety filter -> Google is picked immediately.
    inputs = reviewer_resolver.ResolverInputs(
        author_model="claude-opus-5-6",
        review_profile="infra",
        risk="high",
        routing_snapshot=healthy,
        safety_refused_families=frozenset({"openai"}),
        claude_account=account,
        structural=True,
    )
    resolved = reviewer_resolver.resolve_reviewer(inputs, recent_review_counts={})
    assert resolved.selected is not None
    assert resolved.selected.family == "google"
    openai_rows = [row for row in resolved.trace if row.family == "openai"]
    assert openai_rows and all(
        row.status == "excluded" and "provider safety filter" in (row.reason or "") for row in openai_rows
    )

    # When Google is also unavailable, no other qualified family is free -> one-line refusal, never retries OpenAI.
    no_google = {
        "codex": "healthy",
        "agy": "unhealthy",
        "gemini": "unhealthy",
        "agy:gemini:b": "unhealthy",
        "claude": "healthy",
    }
    exhausted = reviewer_resolver.resolve_reviewer(
        reviewer_resolver.ResolverInputs(
            author_model="claude-opus-5-6",
            review_profile="infra",
            risk="high",
            routing_snapshot=no_google,
            safety_refused_families=frozenset({"openai"}),
            claude_account=account,
            structural=True,
        ),
        recent_review_counts={},
    )
    assert exhausted.selected is None
    assert exhausted.reason_code == reviewer_resolver.PROVIDER_SAFETY_REFUSAL_NO_ALTERNATE
    assert exhausted.fail_closed_reason is not None
    assert "\n" not in exhausted.fail_closed_reason
    assert "openai" in exhausted.fail_closed_reason


def test_packaged_review_selection_by_profile_risk_and_author(tmp_path, monkeypatch):
    """Catch seat or account drift, including a Google author getting Sol on code, or a critical language approval."""
    from itertools import product

    from lu_machinery.review.model_catalog import load_model_catalog
    from tests.claude_route_accounts import HOST_ACCOUNT

    monkeypatch.setenv("LU_CONFIG_DIR", str(tmp_path))
    defaults = load_model_catalog()["formal_cf_defaults"]
    # Structural outcomes at 82e309cc, in author order Codex, Claude, AGY.
    opus = defaults["claude"]["model_id"]
    for profile, risk in product(("code", "infra", "ukrainian"), ("low", "medium", "high", "critical")):
        expected = (opus, "openai_frontier", opus)
        if profile == "ukrainian":
            expected = (None, None, None) if risk == "critical" else (opus, "openai_frontier", "openai_frontier")
        for author, name in zip(("codex", "claude", "agy"), expected, strict=True):
            result = reviewer_resolver.resolve_reviewer(reviewer_resolver.ResolverInputs(
                author_model=defaults[author]["model_id"], risk=risk, review_profile=profile,
                claude_account=HOST_ACCOUNT, structural=True,
            ), recent_review_counts={})
            assert result.resolved_risk == risk
            assert (result.selected.name if result.selected else None) == name, (profile, risk, author)

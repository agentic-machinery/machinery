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

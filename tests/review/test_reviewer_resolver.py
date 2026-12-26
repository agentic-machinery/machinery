"""Review rotation must stay bounded even when some publications never join."""

import json
import os
import subprocess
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


def test_resolve_reviewer_stops_on_stalled_routing_before_the_ledger_scan(tmp_path):
    """A FIFO with no writer blocks opening the routing snapshot until the CLI deadline."""
    snapshot = tmp_path / "routing.json"
    os.mkfifo(snapshot)
    state = tmp_path / "state.json"
    result = subprocess.run(
        [
            sys.executable, "-m", "lu_machinery.review.closeout_cli", "--state-file", str(state),
            "resolve-reviewer", "--author-model", "codex", "--owned-path", "example.py",
            "--routing-snapshot-file", str(snapshot),
        ],
        capture_output=True, text=True, timeout=12, check=False,
    )
    assert result.returncode == 1
    error = json.loads(result.stderr)["error"]
    assert "timed out" in error and "retry" in error.lower()
    assert not result.stdout and not state.exists()

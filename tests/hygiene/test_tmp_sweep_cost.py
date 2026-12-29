"""Regression checks for the hourly sweep's bounded ledger reader."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

from lu_machinery.dispatcher import session_retention
from lu_machinery.hygiene import pytest_retention
from lu_machinery.hygiene import tmp_sweep as sweep
from lu_machinery.hygiene import tmp_sweep_ledger as ledger


def test_sweep_limits_decode_size_and_replays_every_manifest_node(tmp_path, monkeypatch):
    writer = ledger.Ledger(tmp_path)
    nodes = [
        {"path": f'{i}/"name\\\u2028', "mtime_ns": i, "size": 1, "type": "file", "sha256": "a" * 64}
        for i in range(5000)
    ]
    writer.append({"event": "quarantine", "ledger_id": "large", "manifest": nodes, "newest_ctime": "old"})
    writer.append({"event": "quarantined", "ledger_id": "large"})
    reader = ledger.Ledger(tmp_path, prefix=ledger.LedgerPrefix())
    decode = ledger.json_depth.loads
    sizes = []

    def observe(data, **options):
        sizes.append(len(data))
        return decode(data, **options)

    monkeypatch.setattr(ledger.json_depth, "loads", observe)
    entries, malformed = reader.entries()
    assert not malformed
    held = entries["large"]
    assert held.state == "quarantined"
    for _ in range(2):  # screening and the final check both need the full manifest
        assert list(held.intent["manifest"]) == nodes
    assert max(sizes) < 128 * 1024

    raw = writer.path.read_bytes()
    writer.path.write_bytes(raw.replace(b'"size":1', b'"size":2'))
    assert list(reader.entries()[0]["large"].intent["manifest"])[-1]["size"] == 2
    writer.path.write_bytes(raw.replace(b'"size":1', b'"size":?', 1))
    assert reader.entries() == ({}, 2)
    writer.path.write_bytes(raw)
    assert reader.read() == ([json.loads(line) for line in raw.split(b"\n") if line], 0)


def test_scheduled_worker_matches_full_scan_and_inspects_held_tree_at_three(tmp_path, monkeypatch, capsys):
    """The worker policy must keep both thresholds and revisit hourly holds during the full inventory."""
    root = tmp_path / "worker"
    root.mkdir()
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    held = root / "held"
    held.mkdir()
    (held / "nested").mkdir()
    (root / "old").mkdir()
    (root / "ssh-protected").mkdir()
    for i in range(381):
        name = f"job-{i}"
        (root / name).mkdir()
        (tasks / f"{name}.json").write_text(json.dumps({"task_id": name, "status": "running"}))
    monkeypatch.setattr(pytest_retention, "scratch_scan_roots", list)
    monkeypatch.setattr(session_retention, "expire_kept_sessions_dir", lambda **kwargs: {"errors": 0})
    clock = datetime.fromtimestamp(held.stat().st_ctime, UTC).replace(hour=3).timestamp() + 3 * 86400
    monkeypatch.setattr(sweep, "time", SimpleNamespace(time=lambda: clock))
    monkeypatch.setattr(sweep, "_VAR_TMP", root)
    monkeypatch.setattr(sweep, "SYSTEM_TEMP_AREAS", (root,))
    monkeypatch.setattr(sweep, "protected_roots", set)
    monkeypatch.setattr(sweep, "process_snapshot", lambda: ([(42, held)], True))
    monkeypatch.setattr(sweep, "registered_worktrees", lambda _: set())
    monkeypatch.setattr(sweep, "state_root", lambda: tmp_path)
    monkeypatch.delenv(sweep.HOLDER_PROBE_ENV, raising=False)

    def inventory(**kwargs):
        report = sweep.sweep(task_root=tasks, repo_root=tmp_path, **kwargs)
        return {r["name"]: (r["decision"], r["reason"]) for r in report["rows"]}

    expected = inventory(temp_root=root, scratch=sweep.ScratchPolicy(23 * 3600, 23 * 3600))
    assert len(expected) == 384
    assert expected["old"] == ("would_reap", "unattributed_scratch")
    assert expected["held"] == ("preserve", "live_process")
    seen = []
    facts = sweep.tree_facts

    def trace(path, **kwargs):
        seen.append(path)
        return facts(path, **kwargs)

    def run(part, **kwargs):
        if part == "worker-scratch":
            assert kwargs["temp_root"] == root
            assert kwargs["scratch"] == sweep.ScratchPolicy(23 * 3600, 23 * 3600)
            assert inventory(**kwargs) == expected
        return {"errors": 0, "task_inventory_complete": True, "process_probe_complete": True}

    monkeypatch.setattr(sweep, "tree_facts", trace)
    monkeypatch.setattr(sweep, "_scheduled_summary", run)
    for hour in (4, 3):
        clock += (hour - datetime.fromtimestamp(clock, UTC).hour) * 3600
        seen.clear()
        assert sweep.main(["scheduled", "--worker-scratch-hours", "23"]) == 0
        parts = [json.loads(line)["part"] for line in capsys.readouterr().out.splitlines()]
        assert parts == ["temp", "worker-scratch", "batch-scratch"]
        assert (held in seen) == (hour == 3)


def test_incomplete_process_probe_holds_before_git_walk(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    visits = []
    monkeypatch.setattr(sweep, "_find_git_repos", lambda path, **kwargs: (visits.append(path) or [], None))
    row = sweep.classify_path(
        tmp_path, tasks=sweep.TaskInventory({}, frozenset(), True), references=[], process_complete=False,
        managed=set(), worktrees=set(), now=tmp_path.stat().st_ctime + 86400 * 3, min_age_s=3600,
        scratch=sweep.ScratchPolicy(), skip_held_trees=True,
    )
    assert (row["decision"], row["reason"]) == ("preserve", "liveness_unknown")
    assert visits == []


def test_receipt_paths_need_one_decode_but_still_protect_an_unsettled_task(tmp_path, monkeypatch):
    receipt = tmp_path / "example.write-boundary.json"
    held = tmp_path / "held"
    receipt.write_text(json.dumps({"schema": "receipt", "task_id": "example", "path": str(held)}))
    decode = sweep.json_depth.loads
    parsed = []

    def observe(data, **options):
        record = decode(data, **options)
        parsed.append(record)
        return record

    monkeypatch.setattr(sweep.json_depth, "loads", observe)
    inventory = sweep.load_tasks(tmp_path)
    assert inventory.complete and held in inventory.references
    assert len(parsed) == 1
    receipt.write_text('{"schema":"receipt","task_id":"example","bad":NaN}')
    assert not sweep.load_tasks(tmp_path).complete


def test_three_part_command_withholds_success_on_each_incomplete_probe(monkeypatch, capsys):
    """The unit uses exit zero to mark all three parts, so a failed probe must block the marks."""
    for field in ("process_probe_complete", "task_inventory_complete"):
        def incomplete(part, *, missing=field, **kwargs):
            result = {"errors": 0, "task_inventory_complete": True, "process_probe_complete": True}
            if part == "worker-scratch":
                result[missing] = False
            return result

        monkeypatch.setattr(sweep, "_scheduled_summary", incomplete)
        assert sweep.main(["scheduled", "--worker-scratch-hours", "23", "--apply"]) == 1
        rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert [row["part"] for row in rows] == ["temp", "worker-scratch", "batch-scratch"]
        assert [row[field] for row in rows] == [True, False, True]

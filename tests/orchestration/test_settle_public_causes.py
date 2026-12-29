"""#9907: settle writers use the shared public-cause sink, including without a callback."""

from __future__ import annotations

import ast
import json
import os
import stat
from pathlib import Path

import pytest

from lu_machinery.dispatcher import store
from lu_machinery.orchestration import dead_worker_state, dispatch_settle, task_record_causes, task_record_store

RAW_REASON = "synthetic settle diagnostic at private-worker.example.invalid"
DEFAULT_REASONS = {
    "dead-worker": "worker_process_dead",
    "missing-worktree": "worktree_missing_at_settle",
}


def _record(tmp_path: Path, writer: str, last_error: str | None, schema: int | None = None) -> tuple[Path, dict]:
    path = tmp_path / f"{writer}.json"
    state = {
        "task_id": writer,
        "status": "running",
        "pid": 999_999_999,
        "run_nonce": "attempt-1",
        "started_at": "2026-01-01T00:00:00Z",
        "worktree_path": str(tmp_path / "missing"),
        "require_review_verdict": True,
        "last_error": last_error,
        "finalize_error": RAW_REASON,
        "auto_finalize": {"error": RAW_REASON},
    }
    if schema is not None:
        state.update(schema_version=schema, process_start=None)
    path.write_text(json.dumps(state), encoding="utf-8")
    return path, state


def _assert_persisted(path: Path, writer: str, last_error: str | None) -> None:
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["status"] == "failed"
    assert record["exit_code"] == record["returncode"] == -9
    assert record["failure_reason"] == (
        "worker_process_dead" if writer == "dead-worker" else "worktree_missing_at_settle"
    )
    for field in task_record_causes.PUBLIC_RECORD_REASON_FIELDS:
        if record.get(field) is not None:
            assert task_record_causes.is_public_cause(record[field]), (field, record[field])
    assert record["last_error"] == (
        last_error if last_error == "worker_failed" else "unclassified_error" if last_error else DEFAULT_REASONS[writer]
    )
    assert record["finalize_error"] == record["auto_finalize"]["error"] == "unclassified_error"
    diagnostic = path.with_suffix(".diag")
    assert stat.S_IMODE(diagnostic.stat().st_mode) == 0o600
    entries = [json.loads(line) for line in diagnostic.read_text(encoding="utf-8").splitlines()]
    kept = {entry["field"]: entry["diagnostic"] for entry in entries}
    assert kept["finalize_error"] == kept["auto_finalize.error"] == RAW_REASON
    if not last_error or last_error == "worker_failed":
        assert "last_error" not in kept
    else:
        assert kept["last_error"] == last_error
    assert all(entry["source"] == "record" for entry in entries)


@pytest.mark.parametrize("last_error", [None, RAW_REASON, "worker_failed"])
@pytest.mark.parametrize("schema", [None, 1, 2])
def test_dead_worker_settle_persists_only_public_causes(tmp_path, monkeypatch, last_error, schema):
    path, _state = _record(tmp_path, "dead-worker", last_error, schema)
    monkeypatch.setattr(dispatch_settle, "_pid_alive", lambda _pid: False)

    assert dispatch_settle.heal_zombie_task(tmp_path, "dead-worker") == ["marked_failed_zombie_running"]

    _assert_persisted(path, "dead-worker", last_error)
    monkeypatch.setattr(store, "tasks_dir", lambda: tmp_path)
    shown = store.read("dead-worker")
    assert shown["last_error"] == json.loads(path.read_text(encoding="utf-8"))["last_error"]
    assert RAW_REASON not in json.dumps(shown)


@pytest.mark.parametrize("last_error", [None, RAW_REASON, "worker_failed"])
@pytest.mark.parametrize("schema", [None, 1, 2])
def test_missing_worktree_settle_persists_only_public_causes(tmp_path, monkeypatch, last_error, schema):
    path, _state = _record(tmp_path, "missing-worktree", last_error, schema)
    monkeypatch.setattr(dispatch_settle, "_pid_alive", lambda _pid: False)

    assert dispatch_settle.settle_missing_worktree(tmp_path, "missing-worktree") == ["marked_failed_missing_worktree"]

    _assert_persisted(path, "missing-worktree", last_error)
    monkeypatch.setattr(store, "tasks_dir", lambda: tmp_path)
    shown = store.read("missing-worktree")
    assert shown["last_error"] == json.loads(path.read_text(encoding="utf-8"))["last_error"]
    assert RAW_REASON not in json.dumps(shown)


@pytest.mark.parametrize("schema", [None, 1, 2])
@pytest.mark.parametrize("injected", [False, True])
def test_orphaned_default_writer_uses_the_same_sink(tmp_path, monkeypatch, schema, injected):
    from unittest.mock import Mock

    path, state = _record(tmp_path, "orphaned", RAW_REASON, schema)
    clock = Mock(wraps=dead_worker_state.datetime)
    clock.now.return_value = dead_worker_state.datetime(2026, 1, 1, tzinfo=dead_worker_state.UTC)
    monkeypatch.setattr(dead_worker_state, "datetime", clock)
    monkeypatch.setattr(task_record_causes, "datetime", clock)
    replace = Mock(wraps=store.replace)
    monkeypatch.setattr(store, "replace", replace)
    write = Mock(wraps=task_record_store.write_record_unlocked) if injected else None
    current, changed = dead_worker_state._mark_orphaned_pidless_crashed(
        path,
        state,
        is_orphaned=lambda _state: True,
        reason="dispatch_died_during_worktree_prep",
        excerpt=lambda _state, _prior: "dispatcher died",
        write=write,
    )
    assert changed
    if injected:
        write.assert_called_once_with(path, current)
    elif schema == 2:
        replace.assert_called_once()
        assert replace.call_args.args[1] == path
    else:
        replace.assert_not_called()
    expected_path = tmp_path / "expected.json"
    task_record_store.write_record_unlocked(expected_path, current)
    if schema != 2 or injected:
        assert path.read_bytes() == expected_path.read_bytes()
    else:
        assert json.loads(path.read_text()) == json.loads(expected_path.read_text())
    assert path.with_suffix(".diag").read_bytes() == expected_path.with_suffix(".diag").read_bytes()
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["status"] == "crashed"
    assert record["last_error"] == "unclassified_error"
    entries = [json.loads(line) for line in path.with_suffix(".diag").read_text(encoding="utf-8").splitlines()]
    assert any(entry["field"] == "last_error" and entry["diagnostic"] == RAW_REASON for entry in entries)


def test_settle_default_writers_cannot_bypass_the_public_cause_sink():
    """Enumerate the external writers that must use the shared public-cause sink."""
    for module in (dead_worker_state, task_record_store, task_record_causes):
        source = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(source):
            if isinstance(node, ast.ImportFrom):
                assert node.module != "scripts.delegate"
                assert not (node.module == "scripts" and any(alias.name == "delegate" for alias in node.names))
            elif isinstance(node, ast.Import):
                assert all(alias.name != "scripts.delegate" for alias in node.names)
    tree = ast.parse(Path(dead_worker_state.__file__).read_text(encoding="utf-8"))
    writers = {}
    for function in tree.body:
        if not isinstance(function, ast.FunctionDef):
            continue
        for call in ast.walk(function):
            if not isinstance(call, ast.Call):
                continue
            if isinstance(call.func, ast.Name):
                assert call.func.id != "write_state_unlocked", function.name
            elif isinstance(call.func, ast.BoolOp):
                writers[function.name] = ast.unparse(call.func)
    assert writers == {
        "_replace_if_unchanged": "write or write_record_unlocked",
    }


def test_diagnostic_open_keeps_stat_error_when_close_fails(tmp_path, monkeypatch, caplog):
    """Defect class: os.close after a failed diagnostic open replaced the open error."""
    directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    real_close = os.close

    def fail_fstat(fd):
        raise OSError("injected fstat failure")

    def fail_close(fd):
        if fd == directory:
            return real_close(fd)
        raise OSError("injected fd close failure")

    monkeypatch.setattr(os, "fstat", fail_fstat)
    monkeypatch.setattr(os, "close", fail_close)
    try:
        with (
            caplog.at_level("WARNING", logger="lu_machinery.orchestration.task_record_causes"),
            pytest.raises(OSError, match="injected fstat failure") as raised,
        ):
            task_record_causes._open_diagnostic(directory, "diag.json")
        assert any("injected fd close failure" in note for note in raised.value.__notes__)
        assert "diagnostic fd cleanup failed" in caplog.text
    finally:
        real_close(directory)


def test_counts_as_lost_work_judges_handoffs_old_reports_and_real_losses(tmp_path):
    """Defect class (#3494 AC-03, AC-05): shared lost-work classifier treats lead handoffs or old delivered reports as lost, or hides real losses."""
    import hashlib

    report_prompt = tmp_path / "old-report.prompt"
    report_prompt.write_text("Card: #3494\nDelivery: report-only\n\nAudit.\n", encoding="utf-8")
    report_result = tmp_path / "old-report.result"
    report_result.write_text("Findings.\n", encoding="utf-8")
    report_sha = hashlib.sha256(report_result.read_bytes()).hexdigest()

    change_prompt = tmp_path / "change.prompt"
    change_prompt.write_text("Card: #3494\nDelivery: full-send\n\nChange.\n", encoding="utf-8")

    # Non-loss cases: done, verified lead handoff (record / event / legacy receipt), old delivered report (local & placed).
    assert task_record_causes.counts_as_lost_work({"status": "done"}) is False
    assert task_record_causes.counts_as_lost_work({
        "status": "no_deliverable",
        "no_deliverable_reason": "orchestrator_handoff: turn handed off (handoff_ref=note-1)",
    }) is False
    assert task_record_causes.counts_as_lost_work({
        "status": "no_deliverable", "settle_cause": "orchestrator_handoff",
    }) is False
    assert task_record_causes.counts_as_lost_work({
        "status": "no_deliverable", "orchestrator_handoff_receipt": {"outcome": "handoff"},
    }) is False
    old_local = {
        "status": "no_deliverable",
        "no_deliverable_reason": "no_commits_or_unknown",
        "worktree_dirty_on_exit": False,
        "commits_ahead": 0,
        "prompt_file": str(report_prompt),
        "prompt_sha256": hashlib.sha256(report_prompt.read_bytes()).hexdigest(),
        "result_file": str(report_result),
        "result_sha256": report_sha,
    }
    assert task_record_causes.counts_as_lost_work(old_local) is False
    # Archived record prefers its own archived sibling over a hot prompt overwritten by a later run.
    archive = tmp_path / "archive"
    archive.mkdir()
    archived_json = archive / "old-report.20261228T000000Z.0.archived.json"
    archived_json.with_suffix(".prompt").write_text("Card: #3494\nDelivery: full-send\n", encoding="utf-8")
    archived_json.with_suffix(".result").write_text("Long report.\n", encoding="utf-8")
    assert task_record_causes.counts_as_lost_work(old_local, record_path=archived_json) is True
    old_placed = {
        **old_local,
        "no_deliverable_reason": "placement_commits_missing",
        "placement": {"server": "host-peer", "no_changes": True},
    }
    assert task_record_causes.counts_as_lost_work(old_placed) is False

    # Loss cases: broken handoffs, change orders with no commits, dirty/unknown tree, unreadable order, symlink report, failed runs.
    for lost_record in (
        {"status": "no_deliverable", "no_deliverable_reason": "orchestrator_handoff_receipt_missing"},
        {"status": "no_deliverable", "no_deliverable_reason": "orchestrator_handoff_receipt_invalid"},
        {"status": "no_deliverable", "no_deliverable_reason": "orchestrator_blocked: waiting"},
        {**old_local, "prompt_file": str(change_prompt)},
        {**old_local, "prompt_sha256": "0" * 64},
        {**old_local, "worktree_dirty_on_exit": True},
        {**old_local, "worktree_dirty_on_exit": None},
        {**old_local, "commits_ahead": None},
        {**old_local, "prompt_file": str(tmp_path / "missing.prompt")},
        {**old_local, "result_sha256": "0" * 64},
        {**old_placed, "placement": {"server": "host-peer"}},
        {"status": "failed", "error": "provider exited unsuccessfully"},
        {"status": "timeout"},
    ):
        assert task_record_causes.counts_as_lost_work(lost_record) is True, lost_record

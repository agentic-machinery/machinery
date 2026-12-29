"""Read an ended run's activity without disclosing any free-form provider or task data."""

import gzip
import json
import os

import pytest

from lu_machinery.dispatcher import cli, store

_PRIVATE = "private-example-never-print"
_ID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"


@pytest.fixture
def saved_run(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "tasks_dir", lambda: tmp_path)
    path = store.record_path("audit")
    record = {
        "task_id": "audit", "run_nonce": "first", "started_at": store.now(),
        "status": "timeout", "agent": "codex", "error": _PRIVATE,
        "session": {"schema": "session-retention.v1", "status": "available", "provider": "codex",
                    "id": _ID, "place": _PRIVATE, "account": _PRIVATE, "server": "main"},
    }
    log, _ = store.name_stream_logs(record, path)
    log.parent.mkdir()
    return path, record, log


def _stream(*events):
    return b"".join(json.dumps(event).encode() + b"\n" for event in events)


def test_timed_out_codex_keeps_unfinished_steps_without_printing_private_data(saved_run, capsys):
    path, record, log = saved_run
    path.write_text(json.dumps(record))
    log.write_bytes(_stream(
        {"type": "thread.started", "thread_id": _ID},
        {"type": "item.completed", "item": {"type": "command_execution", "command": "git diff " + _PRIVATE,
                                           "aggregated_output": _PRIVATE, "exit_code": 1}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": _PRIVATE}},
        {"type": "item.started", "item": {"type": "file_change", "changes": [{"path": _PRIVATE}]}},
    ) + b'{"type":')
    before = path.read_bytes(), log.read_bytes()
    assert cli.main(["session", "audit", "--run-nonce", "first"]) == 0
    out, err = capsys.readouterr()
    assert _PRIVATE not in out + err
    assert "timeout" in out and out.index("git diff") < out.index("message") < out.index("file change")
    assert "failed" in out and "started" in out
    assert before == (path.read_bytes(), log.read_bytes())


def test_archived_peer_gemini_reads_compressed_import_after_checkout_removal(saved_run, capsys):
    path, record, log = saved_run
    record.update(agent="agy", placement={"server": "peer"})
    record["session"].update(provider="agy", server="peer")
    archive = path.parent / store.ARCHIVE_DIR_NAME
    archive.mkdir()
    (archive / path.name).write_text(json.dumps(record))
    log.with_suffix(".log.gz").write_bytes(gzip.compress(_stream(
        {"event": "init", "init": {"conversation_id": _ID}},
        {"event": "step_update", "step_update": {"tool_name": "view_file", "state": "DONE",
                                                  "tool_info": {"output": _PRIVATE}}},
        {"event": "step_update", "step_update": {"tool_name": _PRIVATE, "state": "ERROR"}},
        {"event": "result", "result": {"status": "SUCCESS", "response": _PRIVATE}},
    )))
    assert cli.main(["session", "audit"]) == 0
    out, err = capsys.readouterr()
    assert _PRIVATE not in out + err
    assert out.index("read file") < out.index("failed") < out.index("result")


def test_claude_calls_results_and_bound_review_trace_hide_login_data(saved_run, capsys):
    path, record, log = saved_run
    record.update(agent="claude", status="done")
    record["session"].update(provider="claude")
    path.write_text(json.dumps(record))
    log.write_bytes(_stream(
        {"type": "system", "subtype": "init", "session_id": _ID, "apiKeySource": _PRIVATE},
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "pytest " + _PRIVATE}},
            {"type": "thinking", "thinking": _PRIVATE}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "is_error": True, "content": _PRIVATE}]}},
    ))
    assert cli.main(["session", "audit"]) == 0
    out, err = capsys.readouterr()
    assert _PRIVATE not in out + err
    assert out.index("pytest") < out.index("failed")
    record["review_attempt"] = {"attempt_id": "review"}
    path.write_text(json.dumps(record))
    log.write_bytes(_stream({"name": "Read", "arguments": {"path": _PRIVATE}, "result": _PRIVATE}))
    assert cli.main(["session", "audit"]) == 0
    out, err = capsys.readouterr()
    assert "read file" in out and _PRIVATE not in out + err


@pytest.mark.parametrize("fault", [
    "running", "nonce", "task", "session", "missing", "stale", "symlink", "corrupt", "unrecognized",
    "provider", "time", "oversize", "many", "long",
])
def test_untrusted_or_unavailable_stream_never_yields_a_timeline(saved_run, capsys, fault, monkeypatch):
    path, record, log = saved_run
    events = _stream({"type": "thread.started", "thread_id": _ID}, {"type": "turn.completed"})
    log.write_bytes(events)
    if fault == "running":
        record["status"] = "running"
    elif fault == "nonce":
        record["run_nonce"] = "second"
    elif fault == "task":
        record["task_id"] = "different"
    elif fault == "session":
        record["session"]["id"] = "11111111-2222-4333-8444-555555555555"
    elif fault == "missing":
        log.unlink()
        other = path.parent / "other"
        other.write_bytes(events)
        record["log_paths"]["stdout"] = str(other)
    elif fault == "stale":
        os.utime(log, (1, 1))
    elif fault == "symlink":
        log.symlink_to(log.rename(path.parent / "other"))
        log.with_suffix(".log.gz").write_bytes(gzip.compress(events))
    elif fault == "corrupt":
        log.unlink()
        log.with_suffix(".log.gz").write_bytes(gzip.compress(events)[:-4])
    elif fault == "provider":
        record["agent"] = _PRIVATE
    elif fault == "time":
        record["started_at"] = _PRIVATE
    elif fault == "oversize":
        from lu_machinery.dispatcher import session_retention

        monkeypatch.setattr(session_retention, "MAX_SESSION_BYTES", len(events) - 1)
    elif fault == "many":
        from lu_machinery.dispatcher import session_steps

        monkeypatch.setattr(session_steps, "_MAX_STEPS", 1)
        log.write_bytes(events + events)
    elif fault == "long":
        log.write_bytes(events + _stream({"type": "turn.completed", "data": "x" * (4 * 1024 * 1024)}))
    elif fault == "unrecognized":
        log.write_bytes(_stream({"type": _PRIVATE}, {"type": []}, {"item": None}))
    path.write_text(json.dumps(record))
    assert cli.main(["session", "audit", "--run-nonce", "first"]) == 2
    out, err = capsys.readouterr()
    assert not out and err and _PRIVATE not in err


def test_task_reused_while_reading_suppresses_buffered_steps(saved_run, capsys, monkeypatch):
    from lu_machinery.common import task_log_io

    path, record, log = saved_run
    path.write_text(json.dumps(record))
    log.write_bytes(_stream({"type": "turn.completed"}))
    original = task_log_io.open_task_log_below

    def replace_record(*args, **kwargs):
        path.write_text(json.dumps({**record, "status": "running", "run_nonce": "later"}))
        return original(*args, **kwargs)

    monkeypatch.setattr(task_log_io, "open_task_log_below", replace_record)
    assert cli.main(["session", "audit"]) == 2
    assert not capsys.readouterr().out

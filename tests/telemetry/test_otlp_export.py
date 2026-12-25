"""OTLP span export of a task's trace (#3022): one trace per task, silent no-op when the receiver is unavailable."""
from __future__ import annotations

import contextlib
import json
import socket
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from lu_machinery.orchestration.fleet_repos import FleetRepo
from lu_machinery.telemetry import emit as emit_mod
from lu_machinery.telemetry import otlp
from tests.wait_helpers import wait_until

NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
REPOS = {"pub": FleetRepo(key="pub", github="example-org/pub", local_name="pub", role="public-labs")}
TRACE = "5b0c8070a514a1f9f27e8d20186490e2"
SPAN = "e1c539c3088b6d3e"
PARENT = "b28883bec7f0aba3"


class _Receiver:
    """A loopback OTLP/HTTP receiver that records every request, answering ``status``."""

    def __init__(self, status: int = 200) -> None:
        self.requests: list[dict] = []
        received = self.requests

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                assert self.path == "/v1/traces"
                assert self.headers["Content-Type"] == "application/json"
                received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(status)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *_args: object) -> None:
                return None

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def env(self) -> dict[str, str]:
        return {otlp.ENDPOINT_ENV: f"http://127.0.0.1:{self.server.server_port}"}

    @property
    def spans(self) -> list[dict]:
        return [span for body in self.requests for resource in body["resourceSpans"]
                for scope in resource["scopeSpans"] for span in scope["spans"]]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def receiver() -> Iterator[_Receiver]:
    server = _Receiver()
    yield server
    server.close()


@pytest.fixture
def batch_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path / "state"
    tasks = state / "batch_state" / "tasks"
    tasks.mkdir(parents=True)
    state.chmod(0o700)
    monkeypatch.setenv("LU_STATE_ROOT", str(state))
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    for name in (otlp.ENDPOINT_ENV, otlp.TRACES_ENDPOINT_ENV, otlp.SDK_DISABLED_ENV, otlp.TRACES_EXPORTER_ENV,
                 otlp.LU_DISABLED_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    monkeypatch.setattr(emit_mod, "disk_space",
                        lambda _p: emit_mod.DiskSpace(available=50 * 2**30, total=100 * 2**30))
    return tasks.parent


def _record(tmp_path: Path, **extra: object) -> dict:
    log = tmp_path / "task.stdout.log"
    log.write_text("\n".join(json.dumps(line) for line in (
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "mcp__sources__verify_words", "input": {"words": ["кіт"]}},
            {"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": ".venv/bin/python -m pytest -q tests"}},
        ]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t2", "content": "==== 1 failed, 41 passed in 3.2s ===="},
        ]}},
    )) + "\n", encoding="utf-8")
    return {"task_id": "task-a", "run_nonce": "a" * 32, "status": "done", "repo": "pub", "agent": "claude",
            "model": "claude-opus-5-5", "effort": "high", "mode": "workspace-write",
            "research_task_family": "infra", "research_role": "author",
            "trace_id": TRACE, "span_id": SPAN, "parent_span_id": PARENT,
            "requested_at": "2026-12-20T11:00:00+00:00", "admitted_at": "2026-12-20T11:00:05+00:00",
            "running_at": "2026-12-20T11:00:10+00:00", "first_output_at": "2026-12-20T11:00:12+00:00",
            "provider_exited_at": "2026-12-20T11:30:00+00:00", "finished_at": "2026-12-20T11:30:01+00:00",
            "placement": {"server": "main", "reason": "--server"},
            "log_paths": {"stdout": str(log)}, **extra}


def _attrs(span: dict) -> dict:
    out = {}
    for item in span["attributes"]:
        value = item["value"]
        if "arrayValue" in value:
            out[item["key"]] = [entry["stringValue"] for entry in value["arrayValue"]["values"]]
        else:
            ((kind, raw),) = value.items()
            out[item["key"]] = int(raw) if kind == "intValue" else raw
    return out


# --- AC-03: receiver unavailability is a silent no-op -------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_refused_receiver_fails_settlement_export_silently_and_keeps_the_event(
        batch_state: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: an unreachable OTLP receiver fails or blocks the dispatcher's settlement write."""
    monkeypatch.setenv(otlp.ENDPOINT_ENV, f"http://127.0.0.1:{_free_port()}")
    record = _record(tmp_path)

    assert otlp.export_task(record) == "failed"
    assert emit_mod.emit_settlement(record, batch_state) == "written"


def test_hung_receiver_is_abandoned_within_the_export_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a receiver that accepts but never answers stalls the settling dispatcher."""
    monkeypatch.setattr(otlp, "TIMEOUT_S", 0.2)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)  # accepts the connection in the kernel, never answers
        started = time.monotonic()
        result = otlp.export_task(_record(tmp_path),
                                  environ={otlp.ENDPOINT_ENV: f"http://127.0.0.1:{listener.getsockname()[1]}"})
    assert result == "failed"
    assert time.monotonic() - started < 2.0


def test_slow_answering_receiver_cannot_hold_the_export_past_its_total_deadline(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a receiver that keeps answering just inside each read timeout stalls settlement past the cap."""
    monkeypatch.setattr(otlp, "TIMEOUT_S", 0.5)
    released = threading.Event()  # each phase answers late, just inside the per-read timeout; set at teardown

    class Slow(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            released.wait(0.45)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.flush()
            released.wait(0.45)
            self.wfile.write(b"{}")

        def log_message(self, *_args: object) -> None:
            return None

    server = HTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        started = time.monotonic()
        result = otlp.export_task(_record(tmp_path),
                                  environ={otlp.ENDPOINT_ENV: f"http://127.0.0.1:{server.server_port}"})
        elapsed = time.monotonic() - started
    finally:
        released.set()
        server.shutdown()
        server.server_close()
    assert result == "failed"
    assert elapsed < 0.8  # the old per-read timeout let this run past 0.9 s


def test_closing_response_with_a_slow_body_does_not_outlive_the_deadline(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a connection-closing response keeps the export's worker and socket alive past the deadline."""
    monkeypatch.setattr(otlp, "TIMEOUT_S", 0.3)
    released = threading.Event()  # set at teardown, ending the trickle

    class ClosingSlowBody(BaseHTTPRequestHandler):  # HTTP/1.0: the response owns the connection's socket
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Length", "64")
            self.end_headers()
            with contextlib.suppress(OSError):
                # One byte at a time, each well inside the per-read timeout, so only a total deadline ends the read.
                for _ in range(64):
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    if released.wait(0.1):
                        return

        def log_message(self, *_args: object) -> None:
            return None

    def exporting() -> bool:
        return any(thread.name == "otlp-export" and thread.is_alive() for thread in threading.enumerate())

    server = HTTPServer(("127.0.0.1", 0), ClosingSlowBody)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        result = otlp.export_task(_record(tmp_path),
                                  environ={otlp.ENDPOINT_ENV: f"http://127.0.0.1:{server.server_port}"})
        assert result == "failed"
        wait_until(lambda: not exporting(), timeout=1.5, message="the export worker exits after the deadline")
    finally:
        released.set()
        server.shutdown()
        server.server_close()


def test_redirecting_receiver_is_a_failure_and_never_followed(tmp_path: Path) -> None:
    """Defect class: a receiver's redirect sends the export to another address or is recorded as sent."""
    followed: list[str] = []

    class Target(BaseHTTPRequestHandler):
        def _any(self) -> None:
            followed.append(self.command)
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_POST = _any

        def log_message(self, *_args: object) -> None:
            return None

    target = HTTPServer(("127.0.0.1", 0), Target)

    class Redirect(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(303)
            self.send_header("Location", f"http://127.0.0.1:{target.server_port}/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            return None

    server = HTTPServer(("127.0.0.1", 0), Redirect)
    for running in (target, server):
        threading.Thread(target=running.serve_forever, daemon=True).start()
    try:
        result = otlp.export_task(_record(tmp_path),
                                  environ={otlp.ENDPOINT_ENV: f"http://127.0.0.1:{server.server_port}"})
    finally:
        for running in (target, server):
            running.shutdown()
            running.server_close()
    assert result == "failed"
    assert followed == []


def test_receiver_error_status_is_a_silent_failure(tmp_path: Path) -> None:
    """Defect class: an OTLP receiver error response raises into the caller."""
    failing = _Receiver(status=503)
    try:
        assert otlp.export_task(_record(tmp_path), environ=failing.env) == "failed"
    finally:
        failing.close()


def test_malformed_chunk_size_is_a_silent_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a receiver's broken chunk framing raises on the export thread and prints a traceback."""
    class BadChunk(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"-" + b"f" * 20 + b"\r\n{}\r\n")
            self.close_connection = True

        def log_message(self, *_args: object) -> None:
            return None

    unhandled: list[object] = []
    monkeypatch.setattr(threading, "excepthook", unhandled.append)
    server = HTTPServer(("127.0.0.1", 0), BadChunk)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        result = otlp.export_task(_record(tmp_path),
                                  environ={otlp.ENDPOINT_ENV: f"http://127.0.0.1:{server.server_port}"})
    finally:
        server.shutdown()
        server.server_close()
    assert result == "failed"
    assert unhandled == []


def test_export_is_off_unless_a_loopback_http_endpoint_is_configured() -> None:
    """Defect class: task telemetry leaves the host (a non-loopback or TLS-less remote OTLP endpoint is used)."""
    assert otlp.endpoint({}) is None
    assert otlp.endpoint({otlp.ENDPOINT_ENV: "http://10.0.0.7:4318"}) is None
    assert otlp.endpoint({otlp.ENDPOINT_ENV: "https://127.0.0.1:4318"}) is None
    assert otlp.endpoint({otlp.ENDPOINT_ENV: "http://user:pw@127.0.0.1:4318"}) is None
    assert otlp.endpoint({otlp.ENDPOINT_ENV: "http://127.0.0.1:99999"}) is None  # malformed port
    assert otlp.endpoint({otlp.ENDPOINT_ENV: "http://127.0.0.1:4318/"}) == "http://127.0.0.1:4318/v1/traces"
    assert otlp.endpoint({otlp.TRACES_ENDPOINT_ENV: "http://[::1]:4318/v1/traces"}) == "http://[::1]:4318/v1/traces"
    on = {otlp.ENDPOINT_ENV: "http://localhost:4318"}
    for off in ({otlp.SDK_DISABLED_ENV: "true"}, {otlp.TRACES_EXPORTER_ENV: "none"}, {otlp.LU_DISABLED_ENV: "1"}):
        assert otlp.endpoint({**on, **off}) is None
    assert otlp.export_task({"trace_id": TRACE}, environ={}) == "off"


# --- AC-01: one trace per task ---------------------------------------------------------------------------------------


def test_settlement_exports_one_task_trace_with_stage_spans_and_tool_usage(
        batch_state: Path, tmp_path: Path, receiver: _Receiver, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a settled task's spans land outside its own trace or lose the parent and tool usage."""
    for name, value in receiver.env.items():
        monkeypatch.setenv(name, value)

    assert emit_mod.emit_settlement(_record(tmp_path), batch_state) == "written"

    spans = {span["name"]: span for span in receiver.spans}
    assert set(spans) == {"task", "dispatch.admission", "dispatch.placement", "worker.run", "worker.settle"}
    assert {span["traceId"] for span in spans.values()} == {TRACE}
    task = spans["task"]
    assert (task["spanId"], task["parentSpanId"], task["status"]) == (SPAN, PARENT, {"code": 1})
    assert all(span["parentSpanId"] == SPAN for name, span in spans.items() if name != "task")
    run = spans["worker.run"]
    assert (int(run["startTimeUnixNano"]), int(run["endTimeUnixNano"])) == (
        int(datetime(2026, 12, 20, 11, 0, 10, tzinfo=UTC).timestamp()) * 10**9,
        int(datetime(2026, 12, 20, 11, 30, 0, tzinfo=UTC).timestamp()) * 10**9)
    attrs = _attrs(task)
    assert attrs["lu.agent"] == "claude"
    assert attrs["lu.research.task_family"] == "infra"
    assert attrs["lu.tools.sources_mcp.calls"] == 1
    assert attrs["lu.tools.sources_mcp.tools"] == ["verify_words=1"]
    assert (attrs["lu.tools.tests.runs"], attrs["lu.tools.tests.passed"], attrs["lu.tools.tests.failed"]) == (1, 41, 1)
    assert attrs["lu.tools.tests.runners"] == ["python -m pytest=1"]
    assert _attrs(spans["dispatch.placement"])["lu.placement.server"] == "main"


def test_task_span_sets_checkout_changes_beside_the_agents_tool_edits(tmp_path: Path) -> None:
    """Defect class: a write outside the task checkout by the agent's own tools is invisible in the task trace."""
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    record = _record(tmp_path, worktree_path=str(checkout), commits_ahead=2, worktree_dirty_on_exit=False,
                     push_state="pushed", credited_commits=["a" * 40, "b" * 40])
    log = Path(record["log_paths"]["stdout"])
    with log.open("a", encoding="utf-8") as stream:
        for index, path in enumerate((checkout / "lu_machinery" / "x.py", tmp_path / "elsewhere" / "y.json")):
            stream.write(json.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": f"e{index}", "name": "Write", "input": {"file_path": str(path)}}]}}) + "\n")
    (task, *_) = otlp.task_spans(record, otlp.tool_usage.record_tool_usage(record))
    attrs = _attrs(task)
    assert (attrs["lu.changes.commits_ahead"], attrs["lu.changes.dirty_on_exit"], attrs["lu.changes.push_state"],
            attrs["lu.changes.credited_commits"]) == (2, False, "pushed", 2)
    assert (attrs["lu.changes.tool_edited_files"], attrs["lu.changes.tool_edited_outside_checkout"]) == (2, 1)
    assert attrs["lu.changes.tool_edited_paths"] == ["lu_machinery/x.py"]
    assert attrs["lu.changes.tool_edited_overflow"] is False


def test_escaped_symlink_and_ambiguous_edit_targets_are_counted_without_names(tmp_path: Path) -> None:
    """Defect class: edit targets escaping the checkout via parent traversal, symlinks or an absent checkout leak
    names into ``lu.changes.tool_edited_paths`` instead of being counted as outside."""
    checkout = tmp_path / "checkout"
    (checkout / "lu_machinery").mkdir(parents=True)
    (checkout / "sub").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (checkout / "link").symlink_to(outside)
    (checkout / "sub" / "link").symlink_to(outside)
    (checkout / "dangling").symlink_to(outside / "missing.txt")
    (checkout / "loop_a").symlink_to(checkout / "loop_b")
    (checkout / "loop_b").symlink_to(checkout / "loop_a")
    (checkout / "alias.py").symlink_to(checkout / "lu_machinery" / "ok.py")

    escaped = {
        "../outside/rel.py",
        "sub/../../outside/nested.py",
        f"{checkout}/../outside/abs.py",
        f"{checkout}-other/sibling.py",
        "link/secret.txt",
        f"{checkout}/link/secret2.txt",
        "sub/link/../secret3.txt",
        "dangling",
        "loop_a",
        ".",
        str(checkout),
        "bad\x00path",
    }
    inside_spellings = {"lu_machinery/ok.py", str(checkout / "lu_machinery" / "ok.py"), "alias.py"}
    usage = otlp.tool_usage.ToolUsage(edited_paths=escaped | inside_spellings)

    attrs = otlp.change_attributes({"worktree_path": str(checkout)}, usage)
    assert attrs["lu.changes.tool_edited_paths"] == ["lu_machinery/ok.py"]
    assert attrs["lu.changes.tool_edited_outside_checkout"] == len(escaped)
    assert attrs["lu.changes.tool_edited_files"] == len(escaped | inside_spellings)

    missing_attrs = otlp.change_attributes({"worktree_path": str(tmp_path / "removed")}, usage)
    assert missing_attrs["lu.changes.tool_edited_paths"] == []
    assert missing_attrs["lu.changes.tool_edited_outside_checkout"] == len(escaped | inside_spellings)


def test_worker_publish_reap_republish_exports_task_span_once_and_keeps_settlement_updates(
        batch_state: Path, tmp_path: Path, receiver: _Receiver, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: republishing a terminal task record after worktree removal re-exports the same span with
    contradictory checkout facts and a false outside-edit count."""
    import shutil

    from lu_machinery.dispatcher import store

    for name, value in receiver.env.items():
        monkeypatch.setenv(name, value)
    checkout = tmp_path / "checkout"
    (checkout / "lu_machinery").mkdir(parents=True)
    record_path = batch_state / "tasks" / "task-a.json"
    running = {
        "schema_version": 2, "task_id": "task-a", "run_nonce": "a" * 32, "status": "running", "repo": "pub",
        "agent": "claude", "model": "claude-opus-5-5", "effort": "high", "mode": "workspace-write",
        "trace_id": TRACE, "span_id": SPAN, "parent_span_id": PARENT, "worktree_path": str(checkout),
    }
    record_path.write_text(json.dumps(running), encoding="utf-8")

    terminal = _record(tmp_path, schema_version=2, worktree_path=str(checkout), commits_ahead=1,
                       worktree_dirty_on_exit=False, push_state="pushed")
    log = Path(terminal["log_paths"]["stdout"])
    with log.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "e1", "name": "Edit",
             "input": {"file_path": str(checkout / "lu_machinery" / "x.py")}},
        ]}}) + "\n")

    # Write 1: worker publishes terminal record while checkout is still on disk.
    store.replace(dict(terminal), record_path, require_existing=True)
    # Reap: checkout directory is removed and disposition updated.
    shutil.rmtree(checkout)
    reaped = {**terminal, "worktree_disposition": "removed", "worktree_disposition_reason": "clean"}
    # Write 2: worker republishes terminal record after worktree removal.
    store.replace(reaped, record_path, require_existing=True)

    assert len(receiver.requests) == 1
    (task, *_) = [span for span in receiver.spans if span["name"] == "task"]
    attrs = _attrs(task)
    assert attrs["lu.changes.tool_edited_paths"] == ["lu_machinery/x.py"]
    assert attrs["lu.changes.tool_edited_outside_checkout"] == 0

    # Both settlement events were still written to telemetry-event.v2.
    public_events = list((batch_state / "telemetry" / "events" / "public").glob("*.jsonl"))
    assert len(public_events) == 1
    rows = [json.loads(line) for line in public_events[0].read_text(encoding="utf-8").splitlines()]
    assert [row["event_type"] for row in rows] == ["task.settled", "task.settled"]


def test_change_audit_reaches_the_task_span_as_counts_without_paths(tmp_path: Path) -> None:
    """Defect class: an unreported or out-of-scope change found by the change audit is missing from the trace,
    or its file paths leak into span attributes."""
    audit = {
        "reported": {"files": ["a.py"], "outside": []},
        "actual": {"files": {"path": "task-a.artifacts/audit_files-x.json", "sha256": "f" * 64, "count": 140},
                   "outside": ["svc:lu-api"], "protected": ["agent-config", "/not/an/id"]},
        "unreported": ["b.py", "svc:lu-api"], "out_of_scope": {"path": "p", "sha256": "e" * 64, "count": 3},
        "alert": True, "gaps": ["outside_coverage_partial", "Bad Gap"],
        "write_boundary": {"contained": False, "receipt_writes": [], "tool_writes": ["svc:lu-api"]},
    }
    (task, *_) = otlp.task_spans(_record(tmp_path, change_audit=audit))
    attrs = {key: value for key, value in _attrs(task).items() if key.startswith("lu.change_audit.")}
    assert attrs == {
        "lu.change_audit.reported": True, "lu.change_audit.reported.files": 1, "lu.change_audit.reported.outside": 0,
        "lu.change_audit.actual.files": 140, "lu.change_audit.actual.outside": 1,
        "lu.change_audit.actual.protected": ["agent-config"], "lu.change_audit.unreported": 2,
        "lu.change_audit.out_of_scope": 3, "lu.change_audit.alert": True,
        "lu.change_audit.gaps": ["outside_coverage_partial"], "lu.change_audit.contained": False,
    }
    (no_report, *_) = otlp.task_spans(_record(tmp_path, change_audit={**audit, "reported": None}))
    assert _attrs(no_report)["lu.change_audit.reported"] is False
    (unaudited, *_) = otlp.task_spans(_record(tmp_path))
    assert not any(key.startswith("lu.change_audit.") for key in _attrs(unaudited))


def test_re_exported_settlement_names_the_same_spans(tmp_path: Path, receiver: _Receiver) -> None:
    """Defect class: each re-emitted terminal write adds a duplicate set of spans to the task's trace."""
    record = _record(tmp_path)
    otlp.export_task(record, environ=receiver.env)
    otlp.export_task(record, environ=receiver.env)
    first, second = receiver.requests
    ids = [[span["spanId"] for span in body["resourceSpans"][0]["scopeSpans"][0]["spans"]] for body in (first, second)]
    assert ids[0] == ids[1]
    assert len(set(ids[0])) == len(ids[0])


def test_failed_task_marks_its_span_and_settle_stage_as_errors(tmp_path: Path) -> None:
    """Defect class: a failed or timed-out task reads as a healthy span in its trace."""
    spans = {span["name"]: span for span in otlp.task_spans(_record(tmp_path, status="timeout"))}
    assert spans["task"]["status"] == {"code": 2, "message": "status=timeout"}
    assert spans["worker.settle"]["status"]["code"] == 2
    assert "status" not in spans["worker.run"]


def test_record_without_a_valid_trace_exports_nothing(tmp_path: Path, receiver: _Receiver) -> None:
    """Defect class: a record with a malformed trace id is exported under an invented trace."""
    assert otlp.export_task(_record(tmp_path, trace_id="XYZ"), environ=receiver.env) == "empty"
    assert receiver.requests == []


def test_review_verdict_span_joins_the_review_runs_trace_when_the_public_event_withholds_it(
        batch_state: Path, tmp_path: Path, receiver: _Receiver, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a public review.round event (inherited trace withheld) drops the verdict from the task trace."""
    for name, value in receiver.env.items():
        monkeypatch.setenv(name, value)
    review = {"task_id": "task-a-review", "run_nonce": "b" * 32, "repo": "pub", "trace_id": TRACE,
              "span_id": "1111111111111111", "parent_span_id": SPAN, "parent_task_id": "task-a"}
    (batch_state / "tasks" / "task-a-review.json").write_text(json.dumps(review), encoding="utf-8")
    event = emit_mod.review_round_event(review, pr=7, reviewed_sha="c" * 40, review_round=1, verdict="APPROVED")
    assert event["trace_id"] is None  # public scope withholds the inherited trace id

    assert emit_mod.emit_v2(event, batch_state) == "written"

    (span,) = receiver.spans
    assert (span["name"], span["traceId"], span["parentSpanId"]) == ("review.verdict", TRACE, "1111111111111111")
    assert _attrs(span)["lu.review.verdict"] == "APPROVED"


def test_commit_and_trace_identifiers_reach_span_attributes_unredacted(tmp_path: Path) -> None:
    """Defect class: the secret redactor rewrites commit SHAs in span attributes, so a span names no commit."""
    (task, *_) = otlp.task_spans(_record(tmp_path, head_sha="7" * 40, delivery_merge_sha="8" * 40))
    attrs = _attrs(task)
    assert (attrs["lu.head_sha"], attrs["lu.merge_sha"]) == ("7" * 40, "8" * 40)


def test_review_trace_lookup_refuses_another_run_of_the_same_task(batch_state: Path) -> None:
    """Defect class: a verdict span is filed under the trace of a different run of the same task id."""
    (batch_state / "tasks" / "task-r.json").write_text(json.dumps(
        {"task_id": "task-r", "run_nonce": "old", "trace_id": TRACE, "span_id": SPAN}), encoding="utf-8")
    assert emit_mod._task_trace(batch_state, "task-r", "new") is None
    assert emit_mod._task_trace(batch_state, "../task-r", "old") is None
    assert emit_mod._task_trace(batch_state, "task-r", "old") == {"trace_id": TRACE, "span_id": SPAN}


def test_ci_result_with_transferred_ownership_lands_in_every_owner_trace() -> None:
    """Defect class: a CI result shared by two owners of one head reaches only one task's trace."""
    other = {"trace_id": "a" * 32, "span_id": "2" * 16, "pr": 7, "head_sha": "d" * 40}
    mine = {"trace_id": TRACE, "span_id": SPAN, "pr": 7, "head_sha": "d" * 40}
    event = {"event_type": "ci.result", "ts": NOW.isoformat(), "repo": "pub", "pr": 7, "pr_head_sha": "d" * 40,
             "run_id": 99, "run_attempt": 1, "conclusion": "failure", "ci_binding": "exact",
             "failed_jobs": ["tests (1)"], "ownership": "transferred", "span_links": [mine, other]}
    spans = otlp.event_spans(event)
    assert [(span["traceId"], span["parentSpanId"]) for span in spans] == [(TRACE, SPAN), ("a" * 32, "2" * 16)]
    assert spans[0]["links"] == [{"traceId": "a" * 32, "spanId": "2" * 16}]
    assert spans[0]["status"]["code"] == 2
    assert _attrs(spans[0])["lu.ci.failed_jobs"] == ["tests (1)"]


def test_duplicate_ci_event_is_not_exported_again(batch_state: Path, receiver: _Receiver,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a CI result the log already holds is exported again on every keeper pass."""
    for name, value in receiver.env.items():
        monkeypatch.setenv(name, value)
    owner = {"task_id": "task-a", "run_nonce": "a" * 32, "repo": "pub", "pr": 7, "head_sha": "d" * 40,
             "trace_id": TRACE, "span_id": SPAN}
    run = {"id": 99, "run_attempt": 1, "head_sha": "d" * 40, "status": "completed", "conclusion": "success"}
    event = emit_mod.ci_result_event(repo="pub", visibility="public", pr=7, pr_head_sha="d" * 40, runs=[run],
                                     tested_sha="e" * 40, jobs=[], jobs_attempt=1, owners=[owner], repos=REPOS)
    assert emit_mod.emit_v2(event, batch_state, unique_key=emit_mod.CI_RESULT_KEY) == "written"
    assert emit_mod.emit_v2(event, batch_state, unique_key=emit_mod.CI_RESULT_KEY) == "duplicate"
    assert [span["name"] for span in receiver.spans] == ["ci.result"]
    assert receiver.spans[0]["traceId"] == TRACE


def test_task_review_and_merge_spans_can_be_found_by_their_page(tmp_path: Path) -> None:
    """Defect class: a page finds its task but not the review or the merge, because a public event withholds the trace
    a dispatched task inherited and the keeper proves no membership, so neither gets a span; or the span names that
    trace after all."""
    page, head = "bio/oleksa-dovbush", "d" * 40
    task = _record(tmp_path, page=page, parent_task_id="coordinator")
    run = {"id": 99, "run_attempt": 1, "head_sha": head, "status": "completed", "conclusion": "failure"}
    keeper = {"repo": "pub", "visibility": "public", "jobs": [], "jobs_attempt": 1, "owners": [task], "repos": REPOS,
              "now": NOW, "pr": 7}
    events = [
        emit_mod.review_round_event(task, pr=7, reviewed_sha=head, review_round=1, verdict="APPROVED", now=NOW, repos=REPOS),
        emit_mod.ci_result_event(pr_head_sha=head, runs=[run], tested_sha="e" * 40, **keeper),
        emit_mod.merge_group_event(run=run, receipt=None, head_sha=head, **keeper),
    ]
    spans = [span for event in events for span in otlp.event_spans(event)]
    assert [(span["name"], _attrs(span)["lu.page"]) for span in [otlp.task_spans(task)[0], *spans]] == [
        ("task", page), ("review.verdict", page), ("ci.result", page), ("merge_group.result", page)]
    assert len({span["traceId"] for span in spans} | {TRACE}) == 4 and not any("parentSpanId" in span for span in spans)
    assert spans == [span for event in events for span in otlp.event_spans(event)]  # a re-export is the same span
    assert otlp.event_spans({**events[2], "page": None}) == []


"""Contract tests for the bounded long-horizon hydration capsule."""

from __future__ import annotations

import http.client
import http.server
import json
import sqlite3
import threading
import time
from contextlib import suppress
from copy import deepcopy
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator, FormatChecker

from lu_machinery.session_canary import codex_lane
from lu_machinery.session_canary import shared_hydration as hydration
from tests.epics_monitor_stub import public_lease
from tests.helpers.product_tree import configured_roots  # noqa: F401

pytestmark = pytest.mark.usefixtures("configured_roots")


def _evidence() -> dict[str, object]:
    return {
        "driver_identity": {"agent": "gemini", "harness": "agy", "instance_id": "gemini-1"},
        "lease_state": {"lease": "active", "session": "open"},
        "fencing_token": 4,
        "next_drive_boundary": {"entry_id": 12, "instruction": "Run the focused tests."},
    }


@pytest.fixture(autouse=True)
def _half_second_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """Existing timing cases pin the 0.5 s floor through the supported override."""
    monkeypatch.setenv(hydration.HYDRATION_DEADLINE_ENV, "0.5")


def test_capsule_is_schema_and_format_checker_compliant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hydration, "_collect_stream_evidence", lambda stream_id, deadline: _evidence())
    capsule = hydration.build_hydration_capsule("epic:123", "gemini")

    validator = Draft202012Validator(hydration.HYDRATION_CAPSULE_V1_SCHEMA, format_checker=FormatChecker())
    assert list(validator.iter_errors(capsule)) == []
    assert capsule["schema_version"] == "1.3"
    assert capsule["deadline_ms"] == 500.0
    assert hydration.HYDRATION_DEADLINE_SECONDS == 2.0
    assert hydration.HYDRATION_CAPSULE_V1_SCHEMA["$id"].endswith("HydrationCapsuleV1-1.3.json")
    assert capsule["state"] == "ready"
    assert capsule["execution_allowed"] is True
    assert capsule["blocked"] is False


def test_deadline_is_monotonic_and_degrades_without_blocking(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter((10.0, 10.02, 10.501, 10.501))
    monkeypatch.setattr(hydration.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(hydration, "_collect_stream_evidence", lambda stream_id, deadline: _evidence())

    capsule = hydration.build_hydration_capsule("epic:123", "gemini")

    assert capsule["state"] == "degraded"
    assert capsule["degradation_reasons"] == ["deadline-exceeded"]
    assert capsule["execution_allowed"] is True
    assert capsule["blocked"] is False


def test_unavailable_critical_evidence_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(stream_id: str, *, deadline: float) -> dict[str, object]:
        raise LookupError("missing")

    monkeypatch.setattr(hydration, "_collect_stream_evidence", unavailable)
    capsule = hydration.build_hydration_capsule("epic:123", "gemini")

    assert capsule["state"] == "blocked"
    assert capsule["execution_allowed"] is False
    assert capsule["blocked"] is True
    assert capsule["lease_state"]["status"] != "ok"


def test_unsafe_stream_evidence_resets_driver_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    unsafe_evidence = _evidence()
    unsafe_evidence["driver_identity"] = {
        "agent": "gemini",
        "harness": "agy",
        "instance_id": "ghp_" + ("a" * 26),
    }
    monkeypatch.setattr(hydration, "_collect_stream_evidence", lambda stream_id, deadline: unsafe_evidence)

    capsule = hydration.build_hydration_capsule("epic:123", "gemini")

    for field in ("driver_identity", "lease_state", "fencing_token", "next_drive_boundary"):
        assert capsule[field] == {"status": "unavailable", "reason": "unsafe-stream-evidence"}


def _published(response: dict[str, object]) -> dict[str, object]:
    """``response`` as Monitor answers it: the fixture keeps the exact envelope, Monitor only its digest."""
    published = deepcopy(response)
    published["lease"] = public_lease(published.get("lease"))
    return published


def _remote_stream(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """The launcher's environment lease and Monitor's stream answer, its lease still the full envelope."""
    values = {
        "SESSION_STREAM_ID": "epic:123",
        "SESSION_STREAM_SESSION_ID": "session-fixture",
        "SESSION_STREAM_LEASE_ID": "lease-fixture",
        "SESSION_STREAM_GENERATION": "2",
        "SESSION_STREAM_FENCING_TOKEN": "7",
        "SESSION_STREAM_AGENT": "gemini",
        "SESSION_STREAM_HARNESS": "agy",
        "SESSION_STREAM_INSTANCE_ID": "agy-fixture",
        "SESSION_STREAM_PROCESS_ID": "1234",
        "SESSION_STREAM_TASK_ID": "launcher-fixture",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("LU_MONITOR_HOST_ID", raising=False)
    return {
        "stream_id": "epic:123",
        "lease": {
            "stream_id": "epic:123",
            "session_id": "session-fixture",
            "lease_id": "lease-fixture",
            "generation": 2,
            "fencing_token": 7,
            "holder": {
                "agent": "gemini",
                "harness": "agy",
                "instance_id": "agy-fixture",
                "task_id": "launcher-fixture",
                "process_id": 1234,
                "holder_kind": "process",
                "host_id": None,
            },
            "state": "active",
            "session_state": "open",
            "expires_at": "2099-01-01T00:00:00Z",
        },
        "digest": {
            "stream_id": "epic:123",
            "limit": 1,
            "pinned": [],
            "recent": [],
            "high_water_entry_id": 0,
        },
    }


@pytest.fixture(params=[0.0, 0.250], ids=["fast-fetch", "slow-in-budget-fetch"])
def stream_fetch(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest):
    """Inject fetch latency without replacing lease or capsule validation."""
    clock = [10.0]
    monkeypatch.setattr(hydration.time, "monotonic", lambda: clock[0])

    def install(response: dict[str, object]) -> None:
        def fetch(stream_id: str, *, deadline: float) -> dict[str, object]:
            assert stream_id == "epic:123"
            assert deadline == 10.5
            clock[0] += request.param
            return _published(response)

        monkeypatch.setattr(hydration, "_fetch_remote_stream", fetch)

    return install


@pytest.mark.parametrize(
    "refusal",
    ["missing-lease", "launcher-stream", "digest-stream", "lane-identity", "unsafe-evidence"],
)
def test_non_timing_refusals_stay_blocked(monkeypatch: pytest.MonkeyPatch, stream_fetch, refusal: str) -> None:
    response = _remote_stream(monkeypatch)
    lane = "gemini"
    reason = "stream-evidence-unavailable"
    if refusal == "missing-lease":
        response["lease"] = None
    elif refusal == "launcher-stream":
        monkeypatch.setenv("SESSION_STREAM_ID", "epic:456")
    elif refusal == "digest-stream":
        response["digest"]["stream_id"] = "epic:456"
    elif refusal == "lane-identity":
        lane = "codex"
        reason = "lane-lease-identity-mismatch"
    else:
        identity = "ghp_" + "a" * 26
        monkeypatch.setenv("SESSION_STREAM_INSTANCE_ID", identity)
        response["lease"]["holder"]["instance_id"] = identity
        reason = "unsafe-stream-evidence"
    stream_fetch(response)

    capsule = hydration.build_hydration_capsule("epic:123", lane)

    assert capsule["state"] == "blocked"
    assert capsule["blocked"] is True
    assert capsule["execution_allowed"] is False
    field = "driver_identity" if refusal == "lane-identity" else "lease_state"
    assert capsule[field]["reason"] == reason
    assert "deadline-exceeded" not in capsule["degradation_reasons"]


def test_remote_launcher_lease_hydrates_without_next_action_or_local_db(
    monkeypatch: pytest.MonkeyPatch, stream_fetch
) -> None:
    response = _remote_stream(monkeypatch)
    stream_fetch(response)

    def local_db_forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("hydration must not read a local stream database")

    monkeypatch.setattr(sqlite3, "connect", local_db_forbidden)

    capsule = hydration.build_hydration_capsule("epic:123", "gemini")

    assert capsule["execution_allowed"] is True
    assert capsule["next_drive_boundary"]["value"]["kind"] == "queue_orientation"
    assert capsule["next_drive_boundary"]["value"]["entry_id"] == 0
    assert capsule["fencing_token"]["value"] == 7


@pytest.mark.parametrize(
    "case",
    [
        "matching-claim",
        "other-task-claim",
        "prior-run-claim",
        "wrong-stream",
        "contradictory-public-holder",
        "non-integer-fence",
        "inactive-claim",
        "expired-claim",
        "monitor-unreachable",
        "missing-run-identity",
        "misbound-run-identity",
        "missing-task-identity",
        "missing-own-record",
        "missing-claim-envelope",
        "mismatched-record-monitor",
        "replaced-run-record",
        "settling-run-record",
    ],
)
def test_codex_hydrate_requires_its_own_active_dispatch_turn(
    monkeypatch: pytest.MonkeyPatch, tmp_path, capsys, case: str
) -> None:
    """Catch false refusals of the exact turn and admission from mismatched or absent claim evidence."""
    stream_id = "epic:123"
    task_id = "turn-hydrate-fixture"
    run_nonce = "nonce-fixture"
    monitor = "http://127.0.0.1:8123"
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", task_id)
    monkeypatch.setenv("LU_INBOX_WORKER", f"{task_id}-{run_nonce}")
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    monkeypatch.setenv("LU_MONITOR_LOOPBACK", monitor)
    lease = {
        "stream_id": stream_id,
        "session_id": "turn-session-fixture",
        "lease_id": "turn-lease-fixture",
        "generation": 2,
        "fencing_token": 7,
        "holder": {
            "agent": "codex",
            "harness": "dispatch-turn",
            "instance_id": run_nonce,
            "task_id": task_id,
            "process_id": 1234,
            "holder_kind": "process",
            "host_id": None,
        },
        "expires_at": "2099-01-01T00:00:00Z",
        "ttl_seconds": 300,
    }
    record = {
        "task_id": task_id,
        "run_nonce": run_nonce,
        "agent": "codex",
        "status": "running",
        "orchestrator": {"stream": stream_id},
        "turn_lease": {"monitor": monitor, "lease": lease},
    }
    if case == "replaced-run-record":
        record["run_nonce"] = "nonce-replacement"
    if case == "settling-run-record":
        record["settling_at"] = "2000-01-01T00:00:00Z"
    if case == "missing-claim-envelope":
        del record["turn_lease"]
    if case == "mismatched-record-monitor":
        record["turn_lease"]["monitor"] = "http://127.0.0.1:8124"
    if case != "missing-own-record":
        (tmp_path / f"{task_id}.json").write_text(json.dumps(record), encoding="utf-8")

    match case:
        case "other-task-claim":
            lease["holder"]["task_id"] = "turn-other-fixture"
        case "prior-run-claim":
            lease["holder"]["instance_id"] = "nonce-prior"
        case "missing-run-identity":
            monkeypatch.delenv("LU_INBOX_WORKER")
        case "misbound-run-identity":
            monkeypatch.setenv("LU_INBOX_WORKER", f"turn-other-fixture-{run_nonce}")
        case "missing-task-identity":
            monkeypatch.delenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID")
    current = public_lease(lease | {"state": "active", "session_state": "open"})
    match case:
        case "contradictory-public-holder":
            current["holder"]["task_id"] = "turn-other-fixture"
        case "non-integer-fence":
            current["fencing_token"] = 7.0
        case "inactive-claim":
            current["state"] = "released"
        case "expired-claim":
            current["expires_at"] = "2000-01-01T00:00:00Z"

    def fetch(requested_stream: str, *, deadline: float) -> dict[str, object]:
        assert requested_stream == stream_id
        if case == "monitor-unreachable":
            raise ConnectionRefusedError
        return {
            "stream_id": "epic:456" if case == "wrong-stream" else stream_id,
            "lease": current,
            "digest": {"stream_id": stream_id, "limit": 1, "pinned": [], "recent": [], "high_water_entry_id": 0},
        }

    monkeypatch.setattr(hydration, "_fetch_remote_stream", fetch)
    exit_code = codex_lane.main(["hydrate", "--epic", "devops", "--stream", stream_id])
    capsule = json.loads(capsys.readouterr().out.splitlines()[0])

    if case == "matching-claim":
        assert exit_code == 0
        assert capsule["execution_allowed"] is True
        assert capsule["lease_state"]["value"]["kind"] == "dispatch-turn"
        assert capsule["fencing_token"]["value"] == 7
    else:
        assert exit_code == 2
        assert capsule["execution_allowed"] is False
        reason = "stream-evidence-connection-failure" if case == "monitor-unreachable" else "stream-evidence-invalid"
        assert reason in capsule["degradation_reasons"]


def test_remote_next_action_becomes_exact_drive_boundary(monkeypatch: pytest.MonkeyPatch, stream_fetch) -> None:
    response = _remote_stream(monkeypatch)
    response["digest"]["recent"] = [
        {
            "entry_id": 12,
            "stream_id": "epic:123",
            "session_id": "session-fixture",
            "agent": "gemini",
            "harness": "agy",
            "ts": "2026-09-23T00:00:00Z",
            "type": "next_action",
            "body": "Reconcile issue 5512.",
            "body_sha256": "0" * 64,
            "idempotency_key": "fixture-next-action",
            "refs": [],
        }
    ]
    response["digest"]["high_water_entry_id"] = 12
    stream_fetch(response)

    capsule = hydration.build_hydration_capsule("epic:123", "gemini")

    assert capsule["execution_allowed"] is True
    assert capsule["next_drive_boundary"]["value"] == {
        "kind": "stream_next_action",
        "entry_id": 12,
        "instruction": "Reconcile issue 5512.",
    }


@pytest.mark.parametrize(
    "digest",
    [
        None,
        [],
        {},
        {"stream_id": "epic:1001", "limit": 1, "recent": []},
        {"stream_id": "epic:123", "limit": 1, "recent": ["x"]},
        {"stream_id": "epic:123", "limit": 1, "recent": [{}]},
        {"stream_id": "epic:123", "limit": float("inf"), "recent": []},
    ],
)
def test_malformed_remote_digest_blocks_without_traceback(
    monkeypatch: pytest.MonkeyPatch, digest: object, stream_fetch
) -> None:
    response = _remote_stream(monkeypatch)
    response["digest"] = digest
    stream_fetch(response)

    capsule = hydration.build_hydration_capsule("epic:123", "gemini")

    assert capsule["state"] == "blocked"
    assert capsule["execution_allowed"] is False
    assert capsule["lease_state"]["reason"] == "stream-evidence-unavailable"


def test_remote_expiry_overflow_blocks_without_traceback(monkeypatch: pytest.MonkeyPatch, stream_fetch) -> None:
    response = _remote_stream(monkeypatch)
    response["lease"]["expires_at"] = "0001-01-01T00:00:00+05:00"
    stream_fetch(response)

    capsule = hydration.build_hydration_capsule("epic:123", "gemini")

    assert capsule["state"] == "blocked"
    assert capsule["execution_allowed"] is False
    assert capsule["lease_state"]["reason"] == "stream-evidence-unavailable"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("stream_id", "epic:1001"),
        ("session_id", "session-other"),
        ("lease_id", "lease-other"),
        ("generation", 3),
        ("generation", True),
        ("generation", 2.0),
        ("fencing_token", 8),
        ("fencing_token", 7.0),
        ("holder.agent", "codex"),
        ("holder.harness", "codex-cli"),
        ("holder.instance_id", "other-instance"),
        ("holder.process_id", 4321),
        ("holder.process_id", 1234.0),
        ("holder.task_id", "other-task"),
        ("holder.host_id", "other-host"),
        ("state", "closed"),
        ("session_state", "closed"),
        ("session_state", []),
        ("session_state", {}),
        ("expires_at", "2000-01-01T00:00:00Z"),
    ],
)
def test_remote_launcher_lease_mismatch_blocks(
    monkeypatch: pytest.MonkeyPatch, field: str, value: object, stream_fetch
) -> None:
    response = deepcopy(_remote_stream(monkeypatch))
    target = response["lease"]
    if field.startswith("holder."):
        target = target["holder"]
        field = field.split(".", 1)[1]
    elif field == "stream_id":
        target = response
    target[field] = value
    stream_fetch(response)

    capsule = hydration.build_hydration_capsule("epic:123", "gemini")

    assert capsule["execution_allowed"] is False
    assert capsule["lease_state"]["reason"] == "stream-evidence-unavailable"


def test_missing_launcher_lease_or_remote_timeout_blocks(monkeypatch: pytest.MonkeyPatch, stream_fetch) -> None:
    response = _remote_stream(monkeypatch)
    monkeypatch.delenv("SESSION_STREAM_LEASE_ID")
    stream_fetch(response)
    assert hydration.build_hydration_capsule("epic:123", "gemini")["execution_allowed"] is False

    monkeypatch.setenv("SESSION_STREAM_LEASE_ID", "lease-fixture")

    def timed_out(stream_id: str, *, deadline: float) -> dict[str, object]:
        raise TimeoutError("timeout")

    monkeypatch.setattr(hydration, "_fetch_remote_stream", timed_out)
    assert hydration.build_hydration_capsule("epic:123", "gemini")["execution_allowed"] is False


def test_remote_hydration_transport_is_read_only_bounded_and_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: dict[str, object] = {}

    class Socket:
        def settimeout(self, seconds: float) -> None:
            assert 0 < seconds <= 1
            calls["timeout_set"] = True

    class Connection:
        sock = Socket()

        def __init__(self, host: str, port: int, timeout: float) -> None:
            calls["timeout"] = timeout

        def request(self, method: str, path: str, headers: dict[str, str]) -> None:
            calls["request"] = (method, path)

        def getresponse(self) -> object:
            pieces = iter((b'{"stream_id":"epic:123"}', b""))
            return SimpleNamespace(
                status=200,
                fp=SimpleNamespace(raw=SimpleNamespace(_sock=self.sock)),
                read=lambda size: next(pieces),
                isclosed=lambda: False,
                length=None,
            )

        def close(self) -> None:
            calls["closed"] = True

    monkeypatch.setattr(hydration.http.client, "HTTPConnection", Connection)
    result = hydration._fetch_remote_stream("epic:123", deadline=time.monotonic() + 1)

    assert result == {"stream_id": "epic:123"}
    assert calls["request"] == ("GET", "/api/epics/v1/epic:123?limit=1")
    assert calls["timeout_set"] is True
    assert calls["closed"] is True


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (503, b"{}"),
        (200, b"not-json"),
        (200, b"[]"),
        pytest.param(
            200,
            b"{" + b"x" * (hydration._MAX_STREAM_RESPONSE_BYTES + 1),
            id="oversized",
        ),
    ],
)
def test_remote_transport_rejects_bad_responses_and_closes(
    monkeypatch: pytest.MonkeyPatch, status: int, body: bytes
) -> None:
    calls: dict[str, bool] = {}

    class Socket:
        def settimeout(self, seconds: float) -> None:
            assert seconds > 0

    class Response:
        fp = SimpleNamespace(raw=SimpleNamespace(_sock=Socket()))

        def __init__(self) -> None:
            self.status = status
            self.offset = 0
            self.length = len(body)

        def read(self, size: int) -> bytes:
            chunk = body[self.offset : self.offset + size]
            self.offset += len(chunk)
            self.length -= len(chunk)
            return chunk

        def isclosed(self) -> bool:
            return self.length == 0

    class Connection:
        sock = None  # HTTPConnection detaches its socket on Connection: close.

        def __init__(self, host: str, port: int, timeout: float) -> None:
            pass

        def request(self, method: str, path: str, headers: dict[str, str]) -> None:
            assert method == "GET"
            self.sock = Socket()

        def getresponse(self) -> Response:
            self.sock = None
            return Response()

        def close(self) -> None:
            calls["closed"] = True

    monkeypatch.setattr(hydration.http.client, "HTTPConnection", Connection)

    with pytest.raises(LookupError):
        hydration._fetch_remote_stream("epic:123", deadline=time.monotonic() + 1)
    assert calls["closed"] is True


@pytest.mark.parametrize("case", ["valid", "oversize", "truncated"])
def test_remote_transport_real_loopback_connection_close(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    payload = (
        b"x" * (hydration._MAX_STREAM_RESPONSE_BYTES + 1)
        if case == "oversize"
        else json.dumps({"stream_id": "epic:123"}).encode()
    )

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            assert self.path == "/api/epics/v1/epic:123?limit=1"
            self.send_response(200)
            length = len(payload) + 10 if case == "truncated" else len(payload)
            self.send_header("Content-Length", str(length))
            self.send_header("Connection", "close")
            self.end_headers()
            with suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("LU_MONITOR_LOOPBACK", f"http://127.0.0.1:{server.server_port}")
    try:
        if case != "valid":
            with pytest.raises(LookupError, match=r"too large|incomplete"):
                hydration._fetch_remote_stream("epic:123", deadline=time.monotonic() + 1)
        else:
            assert hydration._fetch_remote_stream("epic:123", deadline=time.monotonic() + 1) == {
                "stream_id": "epic:123"
            }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=1)


@pytest.mark.parametrize(
    "value",
    [
        {"raw_stdout": "not allowed"},
        {"credential": "ghp_" + ("a" * 26)},
        {"path": "/tmp/not-in-repository"},
    ],
)
def test_sanitizer_rejects_raw_output_secrets_and_external_paths(value: dict[str, str]) -> None:
    with pytest.raises(hydration.HydrationSanitizationError):
        hydration.sanitize_hydration_value(value)


@pytest.mark.parametrize(
    "failure",
    [
        "lease-mismatch",
        "expired",
        "unsafe",
        "malformed-digest",
        "invalid-stream",
        "invalid-lane",
        "lane-mismatch",
        "missing-env",
        "http-status",
        "malformed-json",
    ],
)
def test_retry_refuses_nontransient_failures_even_after_deadline(monkeypatch, failure) -> None:
    response = _remote_stream(monkeypatch)
    clock = [10.0]
    calls = []
    monkeypatch.setattr(hydration.time, "monotonic", lambda: clock[0])
    if failure == "lease-mismatch":
        response["lease"]["fencing_token"] += 1
    elif failure == "expired":
        response["lease"]["expires_at"] = "2000-01-01T00:00:00Z"
    elif failure == "unsafe":
        response["lease"]["holder"]["instance_id"] = "ghp_" + "a" * 26
        monkeypatch.setenv("SESSION_STREAM_INSTANCE_ID", response["lease"]["holder"]["instance_id"])
    elif failure == "malformed-digest":
        response["digest"] = None
    elif failure == "missing-env":
        monkeypatch.delenv("SESSION_STREAM_LEASE_ID")

    def fetch(stream_id, *, deadline):
        calls.append(deadline)
        clock[0] += 0.501
        if failure in {"http-status", "malformed-json"}:
            raise LookupError("timeout deadline-exceeded connection failure")
        return _published(response)

    def no_sleep(seconds):
        pytest.fail("permanent failures must not back off or retry")

    monkeypatch.setattr(hydration, "_fetch_remote_stream", fetch)
    monkeypatch.setattr(hydration.time, "sleep", no_sleep)
    stream = "invalid" if failure == "invalid-stream" else "epic:123"
    lane = "invalid lane" if failure == "invalid-lane" else "codex" if failure == "lane-mismatch" else "gemini"
    capsule, attempts = hydration.build_hydration_capsule_with_retry(stream, lane)
    assert attempts == 1
    assert capsule["blocked"] is True
    assert len(calls) <= 1


def test_retry_does_not_repeat_degraded_allowed_capsule(monkeypatch) -> None:
    # Retry start, attempt budget, then the capsule's own start/end/elapsed reads.
    clock = iter((10.0, 10.0, 10.0, 10.501, 10.501))
    monkeypatch.setattr(hydration.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(hydration, "_collect_stream_evidence", lambda stream, deadline: _evidence())
    capsule, attempts = hydration.build_hydration_capsule_with_retry("epic:123", "gemini")
    assert attempts == 1
    assert capsule["state"] == "degraded"
    assert capsule["execution_allowed"] is True

"""Tests for the private-gate read exception in the shared Monitor body-read guard (#3973)."""

from __future__ import annotations

import ast
import hmac
import http.client
import json
import logging
import os
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import uvicorn
from fastapi.testclient import TestClient
from starlette.requests import Request

from lu_machinery.api import launchd_supervisor, runtime_router
from lu_machinery.api import main as api_main
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.product_contribution import EMPTY
from lu_machinery.api.snapshot_store import SNAPSHOT_DB_ENV, SnapshotStoreWriter, snapshot_db_path
from tests.wait_helpers import wait_until

# Clearly synthetic, low-entropy 64-char lowercase hex values covering all hex digits 0-9a-f.
_TEST_SECRET = "0" * 48 + "0123456789abcdef"
_WRONG_SECRET = "0" * 48 + "fedcba9876543210"
_PRIVATE_HOST = "phone.internal.example"
_OTHER_ALLOWED_HOST = "desk.internal.example:8765"
_LOOPBACK_ORIGIN = "http://127.0.0.1:8765"
_BRIEF_PATH = "/api/monitor/brief/v1"

# Every route in Monitor that invokes local_body_read_refusal_response (directly or via helper).
# Each entry is (route_template, method, concrete_url, json_body).
_GUARDED_REFUSAL_ROUTES: tuple[tuple[str, str, str, dict[str, Any] | None], ...] = (
    (_BRIEF_PATH, "GET", _BRIEF_PATH, None),
    ("/api/occupancy", "GET", "/api/occupancy?fresh=true", None),
    ("/api/epics/graph/v1", "GET", "/api/epics/graph/v1?fresh=true", None),
    ("/api/fleet/messages/{message_id}/body", "GET", "/api/fleet/messages/msg-1/body", None),
    ("/api/fleet/messages/{message_id}/thread", "GET", "/api/fleet/messages/msg-1/thread", None),
    ("/api/session-streams/v1/coordinators", "GET", "/api/session-streams/v1/coordinators?view=details", None),
    ("/api/session-streams/v1/coordinators/{coordinator_id}", "GET", "/api/session-streams/v1/coordinators/cto", None),
    ("/api/cto/retros", "GET", "/api/cto/retros", None),
    ("/api/cto/retros/{retro_date}", "GET", "/api/cto/retros/2026-01-01", None),
    ("/api/delegate/tasks/{task_id}", "GET", "/api/delegate/tasks/task-1", None),
    ("/api/issues/streams", "GET", "/api/issues/streams?fresh=true", None),
    ("/api/issues/upkeep", "GET", "/api/issues/upkeep", None),
    ("/api/journal", "GET", "/api/journal", None),
    ("/api/news", "GET", "/api/news", None),
    ("/api/state/owner-waits/v1", "GET", "/api/state/owner-waits/v1", None),
    ("/api/state/owner-orders/v1", "GET", "/api/state/owner-orders/v1", None),
    ("/api/state/pages/v1", "GET", "/api/state/pages/v1", None),
    ("/api/state/page/v1/{kind}/{slug}", "GET", "/api/state/page/v1/docs/home", None),
    ("/api/state/page-live/v1", "GET", "/api/state/page-live/v1", None),
    ("/api/state/page-live/v1/{kind}/{slug}", "GET", "/api/state/page-live/v1/docs/home", None),
    ("/api/state/page-requests/v1/{kind}/{slug}", "GET", "/api/state/page-requests/v1/docs/home", None),
    (
        "/api/state/page-requests/v1/{kind}/{slug}",
        "POST",
        "/api/state/page-requests/v1/docs/home",
        {"action": "stop", "request_id": "0" * 32},
    ),
    ("/api/state/prompts/v1", "GET", "/api/state/prompts/v1", None),
    ("/api/state/seat/v1", "GET", "/api/state/seat/v1", None),
    (
        "/api/runtime/acp/conversations/{conversation_id}/transcript",
        "GET",
        "/api/runtime/acp/conversations/conv-1/transcript",
        None,
    ),
    ("/api/state/routing-budget", "GET", "/api/state/routing-budget?fresh_codexbar=true", None),
    ("/api/state/pace/v1", "GET", "/api/state/pace/v1", None),
    (
        "/api/telemetry/tool-timings",
        "POST",
        "/api/telemetry/tool-timings",
        {"ts": "2026-01-01T00:00:00Z", "tool_name": "fixture", "duration_ms": 1},
    ),
    ("/api/orient", "GET", "/api/orient?lean=true&view=steering&cache_only=true", None),
)

# Audience-scoped routes calling local_body_read_access_refusal (must never become trusted via the gate).
_AUDIENCE_SCOPED_PATHS: tuple[str, ...] = (
    "/metrics",
    "/api/delegate/tasks",
    "/api/delegate/active",
    "/api/delegate/recent",
    "/api/session-streams/v1/coordinators",
    "/api/state/routing-budget",
    "/api/telemetry/v1/trace/task-1",
    "/api/telemetry/v1/work-item",
    "/api/telemetry/v1/errors",
    "/api/telemetry/v1/triggers",
    "/api/telemetry/v1/tests",
    "/api/telemetry/v1/deploy-check",
    "/api/telemetry/v1/capacity",
    "/api/telemetry/v1/process-report",
    "/api/telemetry/v1/tasks",
    "/api/telemetry/v1/servers",
)


def _write_key_file(path: Path, content: bytes | str = _TEST_SECRET + "\n", mode: int = 0o600) -> Path:
    if isinstance(content, str):
        path.write_text(content, encoding="utf-8")
    else:
        path.write_bytes(content)
    path.chmod(mode)
    return path


def _configure_gate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, mode: int = 0o600) -> Path:
    key_file = _write_key_file(tmp_path / "private_gate.key", _TEST_SECRET + "\n", mode=mode)
    monkeypatch.setenv(runtime_router.MONITOR_PRIVATE_GATE_KEY_FILE_ENV, str(key_file))
    monkeypatch.setenv(runtime_router.MONITOR_PRIVATE_GATE_HOST_ENV, _PRIVATE_HOST)
    return key_file


def _clear_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(runtime_router.MONITOR_PRIVATE_GATE_KEY_FILE_ENV, raising=False)
    monkeypatch.delenv(runtime_router.MONITOR_PRIVATE_GATE_HOST_ENV, raising=False)


def _gate_headers(
    *,
    host: str = "127.0.0.1:8765",
    forwarded_host: str = _PRIVATE_HOST,
    forwarded_proto: str = "https",
    secret: str = _TEST_SECRET,
    origin: str | None = f"https://{_PRIVATE_HOST}",
    sec_fetch_site: str | None = "same-origin",
) -> dict[str, str]:
    headers = {
        "Host": host,
        "X-Forwarded-For": "203.0.113.10",
        "X-Forwarded-Host": forwarded_host,
        "X-Forwarded-Proto": forwarded_proto,
        "X-LU-Private-Gate": secret,
    }
    if origin is not None:
        headers["Origin"] = origin
    if sec_fetch_site is not None:
        headers["Sec-Fetch-Site"] = sec_fetch_site
    return headers


def _raw_gate_request(
    *,
    method: str = "GET",
    path: str = _BRIEF_PATH,
    raw_path: bytes | None = None,
    query_string: bytes = b"",
    root_path: str = "",
    scheme: str = "http",
    server: tuple[str, int] | None = ("127.0.0.1", 8765),
    client: tuple[str, int] | None = ("127.0.0.1", 50000),
    headers: list[tuple[bytes, bytes]] | None = None,
) -> Request:
    if headers is None:
        headers = [
            (b"host", b"127.0.0.1:8765"),
            (b"x-forwarded-for", b"203.0.113.10"),
            (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
            (b"x-forwarded-proto", b"https"),
            (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
            (b"origin", f"https://{_PRIVATE_HOST}".encode("ascii")),
            (b"sec-fetch-site", b"same-origin"),
        ]
    scope: dict[str, Any] = {
        "type": "http",
        "method": method,
        "scheme": scheme,
        "path": path,
        "root_path": root_path,
        "query_string": query_string,
        "headers": headers,
        "server": server,
        "client": client,
    }
    if raw_path is not None:
        scope["raw_path"] = raw_path
    return Request(scope)


def _discover_refusal_routes(app: Any) -> set[tuple[str, str]]:
    """Find every (path_template, method) in Monitor whose handler calls local_body_read_refusal_response."""
    api_dir = Path(runtime_router.__file__).resolve().parent
    refusal_funcs: set[tuple[str, str]] = set()
    for py in sorted(api_dir.glob("*.py")):
        src = py.read_text(encoding="utf-8")
        if "local_body_read_refusal_response" not in src:
            continue
        tree = ast.parse(src)
        mod_name = f"lu_machinery.api.{py.stem}"
        calls: dict[str, set[str]] = {}
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                callees: set[str] = set()
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Call):
                        if isinstance(sub.func, ast.Name):
                            callees.add(sub.func.id)
                        elif isinstance(sub.func, ast.Attribute):
                            callees.add(sub.func.attr)
                calls[node.name] = callees
        direct = {fn for fn, cs in calls.items() if "local_body_read_refusal_response" in cs}
        changed = True
        while changed:
            changed = False
            for fn, cs in calls.items():
                if fn not in direct and (cs & direct):
                    direct.add(fn)
                    changed = True
        for fn in direct:
            refusal_funcs.add((mod_name, fn))

    def walk(routes: list[Any], prefix: str = "") -> list[tuple[str, str]]:
        found: list[tuple[str, str]] = []
        for r in routes:
            if hasattr(r, "original_router"):
                found.extend(walk(r.original_router.routes, prefix + getattr(r.include_context, "prefix", "")))
            else:
                ep = getattr(r, "endpoint", None)
                if ep is not None and (ep.__module__, ep.__name__) in refusal_funcs:
                    for m in sorted(getattr(r, "methods", ())):
                        found.append((prefix + getattr(r, "path", ""), m))
        return found

    return set(walk(app.routes))


def test_guarded_route_table_covers_every_route_and_opens_only_brief(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """AC-01 / Defect class: private-gate exception opens any route besides /api/monitor/brief/v1,
    omits a guarded route from coverage, leaks the secret, or activates when settings are absent."""
    ctx = fixture_context(tmp_path)
    app = api_main.create_app(ctx, product=EMPTY, snapshot_mode="legacy", disable_background_loops=True)

    discovered = _discover_refusal_routes(app)
    table_keys = {(tpl, method) for tpl, method, _, _ in _GUARDED_REFUSAL_ROUTES}
    assert discovered == table_keys, f"Table drift: missing={discovered - table_keys}, extra={table_keys - discovered}"

    client = TestClient(app, base_url=_LOOPBACK_ORIGIN, client=("127.0.0.1", 50000), raise_server_exceptions=False)

    # Desk baseline for /api/monitor/brief/v1 (direct loopback, no forwarding headers).
    _clear_gate(monkeypatch)
    desk_resp = client.get(_BRIEF_PATH)
    assert desk_resp.status_code == 200
    assert desk_resp.headers.get("cache-control") == "no-store"

    # Without the settings, EVERY guarded route (including /api/monitor/brief/v1) is 403 as today.
    no_origin_headers = _gate_headers(origin=None, sec_fetch_site=None)
    for _tpl, method, url, body in _GUARDED_REFUSAL_ROUTES:
        resp = client.request(method, url, headers=no_origin_headers, json=body)
        assert resp.status_code == 403, (method, url, resp.text)
        assert resp.headers.get("cache-control") == "no-store"
        assert _TEST_SECRET not in resp.text

    # With the settings and valid gate secret + host: ONLY /api/monitor/brief/v1 answers 200; all others 403.
    _configure_gate(monkeypatch, tmp_path)
    caplog.set_level(logging.DEBUG)
    for host_header in ("127.0.0.1:8765", _PRIVATE_HOST):
        for origin_header in (f"https://{_PRIVATE_HOST}", None):
            headers = _gate_headers(host=host_header, origin=origin_header)
            for _tpl, method, url, body in _GUARDED_REFUSAL_ROUTES:
                resp = client.request(method, url, headers=headers, json=body)
                if method == "GET" and url == _BRIEF_PATH:
                    assert resp.status_code == 200, (host_header, origin_header, resp.text)
                    assert resp.headers.get("cache-control") == "no-store"
                    assert resp.json()["schema_version"] == desk_resp.json()["schema_version"]
                else:
                    assert resp.status_code == 403, (host_header, origin_header, method, url, resp.text)
                    assert resp.headers.get("cache-control") == "no-store"
                assert _TEST_SECRET not in resp.text
                assert _TEST_SECRET not in str(resp.headers)

    # Audience-scoped routes and /metrics remain untrusted (never pass the shared guard via the gate).
    for path in _AUDIENCE_SCOPED_PATHS:
        assert runtime_router.local_body_read_access_refusal(_raw_gate_request(path=path)) == "forwarding_header_present"
    # Second guarded query branch of /api/orient (?fresh=true) is also 403 via the gate.
    assert client.get("/api/orient?fresh=true", headers=_gate_headers()).status_code == 403

    # Logs must never contain the secret.
    assert _TEST_SECRET not in caplog.text


def test_private_gate_works_in_snapshot_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: SnapshotServeMiddleware refuses an authorized private-gate brief read or admits an unauthorized one."""
    ctx = fixture_context(tmp_path)
    db_path = snapshot_db_path(ctx)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    writer = SnapshotStoreWriter(db_path)
    try:
        writer.write_snapshot(
            key="monitor:brief:v1",
            status_code=200,
            content_type="application/json",
            headers={"Cache-Control": "no-store"},
            body=b'{"schema_version":"monitor-brief.v1","ok":true}',
            collected_at=time.time(),
            stale_after_s=120.0,
            unavailable=False,
        )
    finally:
        writer.close()

    app = api_main.create_app(ctx, product=EMPTY, snapshot_mode="snapshot", disable_background_loops=True)
    client = TestClient(app, base_url=_LOOPBACK_ORIGIN, client=("127.0.0.1", 50000), raise_server_exceptions=False)

    _clear_gate(monkeypatch)
    assert client.get(_BRIEF_PATH, headers=_gate_headers(origin=None)).status_code == 403

    _configure_gate(monkeypatch, tmp_path)
    ok = client.get(_BRIEF_PATH, headers=_gate_headers())
    assert ok.status_code == 200
    assert ok.json()["schema_version"] == "monitor-brief.v1"
    assert _TEST_SECRET not in ok.text

    metrics_resp = client.get("/metrics")
    assert metrics_resp.status_code == 200
    assert _TEST_SECRET not in metrics_resp.text


def test_private_gate_accepts_owner_readonly_and_exact_newline_forms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: valid 0400 key file, bare 64-byte key, CRLF key, or canonical HTTPS host config is falsely refused."""
    key_file = tmp_path / "gate.key"
    monkeypatch.setenv(runtime_router.MONITOR_PRIVATE_GATE_KEY_FILE_ENV, str(key_file))
    for content, mode, host_env in (
        (_TEST_SECRET, 0o400, _PRIVATE_HOST),
        (_TEST_SECRET + "\n", 0o600, _PRIVATE_HOST.upper()),
        (_TEST_SECRET + "\r\n", 0o600, f"{_PRIVATE_HOST}:443"),
    ):
        if key_file.exists():
            key_file.chmod(0o600)
        _write_key_file(key_file, content, mode=mode)
        monkeypatch.setenv(runtime_router.MONITOR_PRIVATE_GATE_HOST_ENV, host_env)
        try:
            req = _raw_gate_request()
            assert runtime_router.browser_request_access_refusal(req) is None
            assert runtime_router.local_body_read_access_refusal(req) is None
        finally:
            key_file.chmod(0o600)


def test_private_gate_allows_get_and_head_and_uses_constant_time_compare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: GET or HEAD for /api/monitor/brief/v1 is falsely refused, or secret is not compared with hmac.compare_digest."""
    _configure_gate(monkeypatch, tmp_path)
    compared: list[tuple[bytes, bytes]] = []
    real_compare = hmac.compare_digest

    def spy_compare(a: Any, b: Any) -> bool:
        compared.append((a, b))
        return real_compare(a, b)

    monkeypatch.setattr(runtime_router.hmac, "compare_digest", spy_compare)

    for method in ("GET", "HEAD"):
        req = _raw_gate_request(method=method, raw_path=_BRIEF_PATH.encode("ascii"))
        assert runtime_router.browser_request_access_refusal(req) is None
        assert runtime_router.local_body_read_access_refusal(req) is None
    assert len(compared) >= 2
    # HEAD on any other route stays refused.
    assert runtime_router.local_body_read_access_refusal(_raw_gate_request(method="HEAD", path="/api/journal")) == "forwarding_header_present"


@pytest.mark.parametrize(
    ("label", "headers"),
    [
        (
            "secret_missing",
            [
                (b"host", b"127.0.0.1:8765"),
                (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
                (b"x-forwarded-proto", b"https"),
            ],
        ),
        (
            "secret_wrong",
            [
                (b"host", b"127.0.0.1:8765"),
                (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
                (b"x-forwarded-proto", b"https"),
                (b"x-lu-private-gate", _WRONG_SECRET.encode("ascii")),
            ],
        ),
        (
            "secret_uppercase",
            [
                (b"host", b"127.0.0.1:8765"),
                (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
                (b"x-forwarded-proto", b"https"),
                (b"x-lu-private-gate", _TEST_SECRET.upper().encode("ascii")),
            ],
        ),
        (
            "secret_twice_same",
            [
                (b"host", b"127.0.0.1:8765"),
                (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
                (b"x-forwarded-proto", b"https"),
                (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
                (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
            ],
        ),
        (
            "secret_twice_different",
            [
                (b"host", b"127.0.0.1:8765"),
                (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
                (b"x-forwarded-proto", b"https"),
                (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
                (b"x-lu-private-gate", _WRONG_SECRET.encode("ascii")),
            ],
        ),
        (
            "forwarded_host_missing",
            [
                (b"host", b"127.0.0.1:8765"),
                (b"x-forwarded-proto", b"https"),
                (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
            ],
        ),
        (
            "forwarded_host_wrong",
            [
                (b"host", b"127.0.0.1:8765"),
                (b"x-forwarded-host", b"other.example"),
                (b"x-forwarded-proto", b"https"),
                (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
            ],
        ),
        (
            "forwarded_host_other_in_allowed_list",
            [
                (b"host", b"127.0.0.1:8765"),
                (b"x-forwarded-host", _OTHER_ALLOWED_HOST.encode("ascii")),
                (b"x-forwarded-proto", b"https"),
                (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
            ],
        ),
        (
            "forwarded_host_twice",
            [
                (b"host", b"127.0.0.1:8765"),
                (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
                (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
                (b"x-forwarded-proto", b"https"),
                (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
            ],
        ),
        (
            "forwarded_host_comma_list",
            [
                (b"host", b"127.0.0.1:8765"),
                (b"x-forwarded-host", f"{_PRIVATE_HOST}, evil.example".encode("ascii")),
                (b"x-forwarded-proto", b"https"),
                (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
            ],
        ),
        (
            "forwarded_proto_missing",
            [
                (b"host", b"127.0.0.1:8765"),
                (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
                (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
            ],
        ),
        (
            "forwarded_proto_http",
            [
                (b"host", b"127.0.0.1:8765"),
                (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
                (b"x-forwarded-proto", b"http"),
                (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
            ],
        ),
        (
            "forwarded_proto_twice",
            [
                (b"host", b"127.0.0.1:8765"),
                (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
                (b"x-forwarded-proto", b"https"),
                (b"x-forwarded-proto", b"https"),
                (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
            ],
        ),
        (
            "rfc_forwarded_header_present",
            [
                (b"host", b"127.0.0.1:8765"),
                (b"forwarded", f"for=127.0.0.1;host={_PRIVATE_HOST};proto=https".encode("ascii")),
                (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
                (b"x-forwarded-proto", b"https"),
                (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
            ],
        ),
    ],
)
def test_private_gate_refuses_bad_or_duplicate_gate_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, label: str, headers: list[tuple[bytes, bytes]]
) -> None:
    """AC-02 / Defect class: missing, wrong, or duplicate gate/forwarding header still opens the exception."""
    _configure_gate(monkeypatch, tmp_path)
    monkeypatch.setenv(runtime_router.MONITOR_ALLOWED_HOSTS_ENV, _OTHER_ALLOWED_HOST)
    req = _raw_gate_request(headers=headers)
    assert runtime_router.local_body_read_access_refusal(req) == "forwarding_header_present", label


@pytest.mark.parametrize(
    ("label", "headers", "expected_reason"),
    [
        (
            "host_unlisted",
            [
                (b"host", b"evil.example"),
                (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
                (b"x-forwarded-proto", b"https"),
                (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
            ],
            "invalid_host",
        ),
        (
            "host_other_allowed_host",
            [
                (b"host", _OTHER_ALLOWED_HOST.encode("ascii")),
                (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
                (b"x-forwarded-proto", b"https"),
                (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
            ],
            "invalid_host",
        ),
        (
            "host_missing",
            [
                (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
                (b"x-forwarded-proto", b"https"),
                (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
            ],
            "invalid_host",
        ),
        (
            "host_duplicate",
            [
                (b"host", b"127.0.0.1:8765"),
                (b"host", _PRIVATE_HOST.encode("ascii")),
                (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
                (b"x-forwarded-proto", b"https"),
                (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
            ],
            "invalid_host",
        ),
        (
            "origin_http_instead_of_https",
            [
                (b"host", b"127.0.0.1:8765"),
                (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
                (b"x-forwarded-proto", b"https"),
                (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
                (b"origin", f"http://{_PRIVATE_HOST}".encode("ascii")),
            ],
            "invalid_origin",
        ),
        (
            "origin_loopback_instead_of_private_host",
            [
                (b"host", b"127.0.0.1:8765"),
                (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
                (b"x-forwarded-proto", b"https"),
                (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
                (b"origin", b"http://127.0.0.1:8765"),
            ],
            "invalid_origin",
        ),
        (
            "origin_wrong_host",
            [
                (b"host", b"127.0.0.1:8765"),
                (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
                (b"x-forwarded-proto", b"https"),
                (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
                (b"origin", b"https://evil.example"),
            ],
            "invalid_origin",
        ),
        (
            "origin_duplicate",
            [
                (b"host", b"127.0.0.1:8765"),
                (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
                (b"x-forwarded-proto", b"https"),
                (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
                (b"origin", f"https://{_PRIVATE_HOST}".encode("ascii")),
                (b"origin", f"https://{_PRIVATE_HOST}".encode("ascii")),
            ],
            "invalid_origin",
        ),
        (
            "sec_fetch_site_cross_site",
            [
                (b"host", b"127.0.0.1:8765"),
                (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
                (b"x-forwarded-proto", b"https"),
                (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
                (b"sec-fetch-site", b"cross-site"),
            ],
            "cross_site_request",
        ),
        (
            "sec_fetch_site_same_site",
            [
                (b"host", b"127.0.0.1:8765"),
                (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
                (b"x-forwarded-proto", b"https"),
                (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
                (b"sec-fetch-site", b"same-site"),
            ],
            "cross_site_request",
        ),
        (
            "sec_fetch_site_duplicate",
            [
                (b"host", b"127.0.0.1:8765"),
                (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
                (b"x-forwarded-proto", b"https"),
                (b"x-lu-private-gate", _TEST_SECRET.encode("ascii")),
                (b"sec-fetch-site", b"same-origin"),
                (b"sec-fetch-site", b"same-origin"),
            ],
            "cross_site_request",
        ),
    ],
)
def test_private_gate_enforces_host_and_browser_headers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    headers: list[tuple[bytes, bytes]],
    expected_reason: str,
) -> None:
    """AC-02 / Defect class: wrong Host, Origin, or Sec-Fetch-Site passes on an authenticated gate request."""
    _configure_gate(monkeypatch, tmp_path)
    monkeypatch.setenv(runtime_router.MONITOR_ALLOWED_HOSTS_ENV, _OTHER_ALLOWED_HOST)
    req = _raw_gate_request(headers=headers)
    assert runtime_router.browser_request_access_refusal(req) == expected_reason, label
    assert runtime_router.local_body_read_access_refusal(req) == expected_reason, label


@pytest.mark.parametrize(
    ("label", "kwargs", "expected_reason"),
    [
        ("peer_non_loopback_ipv4", {"client": ("198.51.100.7", 50000)}, "non_loopback_peer"),
        ("peer_non_loopback_ipv6", {"client": ("2001:db8::1", 50000)}, "non_loopback_peer"),
        ("peer_missing", {"client": None}, "non_loopback_peer"),
        ("listener_non_loopback", {"server": ("198.51.100.1", 8765)}, "invalid_listener"),
        ("scheme_https", {"scheme": "https"}, "invalid_scheme"),
        ("method_post", {"method": "POST"}, "forwarding_header_present"),
        ("method_put", {"method": "PUT"}, "forwarding_header_present"),
        ("method_delete", {"method": "DELETE"}, "forwarding_header_present"),
        ("path_trailing_slash", {"path": f"{_BRIEF_PATH}/", "raw_path": f"{_BRIEF_PATH}/".encode("ascii")}, "forwarding_header_present"),
        ("path_double_slash_leading", {"path": f"/{_BRIEF_PATH}", "raw_path": f"/{_BRIEF_PATH}".encode("ascii")}, "forwarding_header_present"),
        ("path_double_slash_inner", {"path": "/api//monitor/brief/v1", "raw_path": b"/api//monitor/brief/v1"}, "forwarding_header_present"),
        ("path_percent_encoded", {"path": _BRIEF_PATH, "raw_path": b"/api/monitor/brief/%761"}, "forwarding_header_present"),
        ("path_dot_segment_raw", {"path": _BRIEF_PATH, "raw_path": b"/api/monitor/../monitor/brief/v1"}, "forwarding_header_present"),
        ("path_with_query", {"path": _BRIEF_PATH, "raw_path": _BRIEF_PATH.encode("ascii"), "query_string": b"x=1"}, "forwarding_header_present"),
        ("path_with_root_path", {"path": _BRIEF_PATH, "root_path": "/sub"}, "forwarding_header_present"),
        ("path_prefix_extension", {"path": f"{_BRIEF_PATH}/extra"}, "forwarding_header_present"),
    ],
)
def test_private_gate_refuses_peer_listener_scheme_method_and_path_variants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    kwargs: dict[str, Any],
    expected_reason: str,
) -> None:
    """AC-02 / Defect class: non-loopback peer/listener, non-http scheme, POST, or path/query variant bypasses guard."""
    _configure_gate(monkeypatch, tmp_path)
    req = _raw_gate_request(**kwargs)
    assert runtime_router.local_body_read_access_refusal(req) == expected_reason, label


@pytest.mark.parametrize(
    "case",
    [
        "host_env_missing",
        "key_env_missing",
        "host_env_malformed",
        "key_path_relative",
        "file_missing",
        "file_empty",
        "file_too_short",
        "file_too_long",
        "file_uppercase_hex",
        "file_non_hex",
        "file_extra_newline",
        "file_group_readable",
        "file_world_readable",
        "file_directory",
        "file_symlink",
        "file_fifo",
        "file_other_owner",
        "file_unreadable",
    ],
)
def test_private_gate_refuses_missing_or_invalid_key_file_and_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """AC-02 / Defect class: missing, empty, malformed, widely readable, non-regular, or wrong-owner key file still opens exception."""
    _configure_gate(monkeypatch, tmp_path)
    key_file = tmp_path / "private_gate.key"

    if case == "host_env_missing":
        monkeypatch.delenv(runtime_router.MONITOR_PRIVATE_GATE_HOST_ENV)
    elif case == "key_env_missing":
        monkeypatch.delenv(runtime_router.MONITOR_PRIVATE_GATE_KEY_FILE_ENV)
    elif case == "host_env_malformed":
        monkeypatch.setenv(runtime_router.MONITOR_PRIVATE_GATE_HOST_ENV, f"{_PRIVATE_HOST}, other.example")
    elif case == "key_path_relative":
        monkeypatch.setenv(runtime_router.MONITOR_PRIVATE_GATE_KEY_FILE_ENV, "relative.key")
    elif case == "file_missing":
        key_file.unlink()
    elif case == "file_empty":
        _write_key_file(key_file, "")
    elif case == "file_too_short":
        _write_key_file(key_file, _TEST_SECRET[:-1])
    elif case == "file_too_long":
        _write_key_file(key_file, _TEST_SECRET + "0")
    elif case == "file_uppercase_hex":
        _write_key_file(key_file, _TEST_SECRET.upper())
    elif case == "file_non_hex":
        _write_key_file(key_file, "g" * 64)
    elif case == "file_extra_newline":
        _write_key_file(key_file, _TEST_SECRET + "\n\n")
    elif case == "file_group_readable":
        key_file.chmod(0o640)
    elif case == "file_world_readable":
        key_file.chmod(0o604)
    elif case == "file_directory":
        key_dir = tmp_path / "key_dir"
        key_dir.mkdir(mode=0o700)
        monkeypatch.setenv(runtime_router.MONITOR_PRIVATE_GATE_KEY_FILE_ENV, str(key_dir))
    elif case == "file_symlink":
        link = tmp_path / "key_link"
        link.symlink_to(key_file)
        monkeypatch.setenv(runtime_router.MONITOR_PRIVATE_GATE_KEY_FILE_ENV, str(link))
    elif case == "file_fifo":
        fifo = tmp_path / "key_fifo"
        os.mkfifo(fifo, 0o600)
        monkeypatch.setenv(runtime_router.MONITOR_PRIVATE_GATE_KEY_FILE_ENV, str(fifo))
    elif case == "file_other_owner":
        real_fstat = os.fstat

        def other_uid_fstat(fd: int) -> Any:
            st = real_fstat(fd)
            return SimpleNamespace(st_mode=st.st_mode, st_uid=st.st_uid + 1, st_size=st.st_size)

        monkeypatch.setattr(runtime_router.os, "fstat", other_uid_fstat)
    elif case == "file_unreadable":
        key_file.chmod(0o000)

    try:
        req = _raw_gate_request()
        assert runtime_router.local_body_read_access_refusal(req) == "forwarding_header_present", case
    finally:
        if key_file.exists():
            key_file.chmod(0o600)


def test_private_gate_respects_malformed_allowed_hosts_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: malformed LU_MONITOR_ALLOWED_HOSTS fails open under the private-gate exception."""
    _configure_gate(monkeypatch, tmp_path)
    monkeypatch.setenv(runtime_router.MONITOR_ALLOWED_HOSTS_ENV, "*")
    req = _raw_gate_request()
    assert runtime_router.browser_request_access_refusal(req) == "invalid_allowed_hosts_config"
    assert runtime_router.local_body_read_access_refusal(req) == "invalid_allowed_hosts_config"


def test_direct_loopback_peer_refuses_forwarding_headers() -> None:
    """Defect class: disabling Uvicorn proxy_headers makes _direct_loopback_peer accept forwarded requests."""
    direct = _raw_gate_request(
        method="POST",
        path="/api/fleet/projects/v1/report",
        headers=[(b"host", b"127.0.0.1:8765")],
    )
    assert runtime_router._direct_loopback_peer(direct) is True

    for hdr_name, hdr_val in (
        (b"forwarded", b"for=203.0.113.10;proto=https"),
        (b"x-forwarded-for", b"203.0.113.10"),
        (b"x-forwarded-host", _PRIVATE_HOST.encode("ascii")),
        (b"x-forwarded-proto", b"https"),
    ):
        proxied = _raw_gate_request(
            method="POST",
            path="/api/fleet/projects/v1/report",
            headers=[(b"host", b"127.0.0.1:8765"), (hdr_name, hdr_val)],
        )
        assert runtime_router._direct_loopback_peer(proxied) is False, hdr_name


def test_uvicorn_launchers_disable_proxy_headers(tmp_path: Path) -> None:
    """Defect class: Uvicorn launchers omit --no-proxy-headers, breaking private-gate loopback peer identity."""
    repo_root = Path(__file__).resolve().parents[2]
    unit = (repo_root / "packaging" / "systemd" / "learn-ukrainian-api.service").read_text(encoding="utf-8")
    assert "--no-proxy-headers" in unit

    command, _, _, _ = launchd_supervisor._prepare_api_command(tmp_path / "repo", live_mode=True, port=8765)
    assert "--no-proxy-headers" in command


def test_real_uvicorn_socket_before_and_after_opens_only_brief(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: disabling Uvicorn proxy_headers opens any local-only or audience-scoped route besides /api/monitor/brief/v1."""
    ctx = fixture_context(tmp_path)
    db_path = snapshot_db_path(ctx)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    writer = SnapshotStoreWriter(db_path)
    try:
        writer.write_heartbeat(pid=os.getpid(), started_at=now, heartbeat_at=now, cycle_count=1, rss_bytes=1024, cpu_seconds=0.1)
        writer.write_snapshot(
            key="monitor:brief:v1",
            status_code=200,
            content_type="application/json",
            headers={"Cache-Control": "no-store"},
            body=b'{"schema_version":"monitor-brief.v1","ok":true}',
            collected_at=now,
            stale_after_s=120.0,
            unavailable=False,
        )
    finally:
        writer.close()

    monkeypatch.setenv(SNAPSHOT_DB_ENV, str(db_path))
    _configure_gate(monkeypatch, tmp_path)
    allowlisted_https_host = "allowlisted.internal.example"
    monkeypatch.setenv(runtime_router.MONITOR_ALLOWED_HOSTS_ENV, allowlisted_https_host)

    # All _direct_loopback_peer mutation routes plus all 29 guarded refusal routes plus /metrics and audience routes.
    direct_loopback_routes: tuple[tuple[str, str, dict[str, Any]], ...] = (
        ("POST", "/api/epics/v1/epic:1/claim", {}),
        ("POST", "/api/epics/v1/epic:1/heartbeat", {}),
        ("POST", "/api/epics/v1/epic:1/handoff", {}),
        ("POST", "/api/epics/v1/epic:1/release", {}),
        ("POST", "/api/fleet/projects/v1/report", {}),
    )
    audience_get_routes: tuple[str, ...] = (
        "/metrics",
        "/api/session-streams/v1/coordinators",
        "/api/state/routing-budget",
        "/api/delegate/tasks",
        "/api/delegate/active",
        "/api/delegate/recent",
    )

    def _run_uvicorn(proxy_headers: bool) -> dict[tuple[str, str], tuple[int, str]]:
        app = api_main.create_app(ctx, product=EMPTY, snapshot_mode="snapshot", collector_mode="external", disable_background_loops=True)
        with socket.create_server(("127.0.0.1", 0)) as sock:
            host, port = sock.getsockname()
            server = uvicorn.Server(
                uvicorn.Config(app, lifespan="off", log_level="critical", access_log=False, proxy_headers=proxy_headers)
            )
            thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
            thread.start()
            try:
                def _ready() -> bool:
                    try:
                        conn = http.client.HTTPConnection(host, port, timeout=2)
                        conn.request("GET", "/api/health")
                        status = conn.getresponse().status
                        conn.close()
                        return status == 200
                    except OSError:
                        return False

                wait_until(_ready, timeout=5.0, message="uvicorn listener ready")

                def send(method: str, target: str, headers: dict[str, str], body: dict[str, Any] | None = None) -> tuple[int, str]:
                    payload = json.dumps(body).encode("utf-8") if body is not None else None
                    req_headers = dict(headers)
                    if payload is not None:
                        req_headers["Content-Type"] = "application/json"
                    conn = http.client.HTTPConnection(host, port, timeout=5)
                    conn.request(method, target, body=payload, headers=req_headers)
                    resp = conn.getresponse()
                    text = resp.read().decode("utf-8", "replace")
                    conn.close()
                    return resp.status, text

                # Verify direct local /metrics exposes process metrics (proving our /metrics probe detects local elevation).
                direct_metrics_status, direct_metrics_text = send("GET", "/metrics", {"Host": f"{host}:{port}"})
                assert direct_metrics_status == 200
                assert "process_cpu_seconds_total" in direct_metrics_text

                # Omit Origin on non-brief routes so MonitorBrowserRequestMiddleware lets each route's own guard decide;
                # send Origin on /api/monitor/brief/v1 to prove the full browser + gate flow end to end.
                brief_hdrs = _gate_headers(host=f"{host}:{port}")
                route_hdrs = _gate_headers(host=f"{host}:{port}", origin=None)
                https_allowlisted_hdrs = {
                    "Host": allowlisted_https_host,
                    "Origin": f"https://{allowlisted_https_host}",
                    "Sec-Fetch-Site": "same-origin",
                    "X-Forwarded-For": "203.0.113.10",
                    "X-Forwarded-Proto": "https",
                }
                results: dict[tuple[str, str], tuple[int, str]] = {}
                for _tpl, method, url, body in _GUARDED_REFUSAL_ROUTES:
                    hdrs = brief_hdrs if (method, url) == ("GET", _BRIEF_PATH) else route_hdrs
                    results[(method, url)] = send(method, url, hdrs, body)
                for method, url, body in direct_loopback_routes:
                    results[(method, url)] = send(method, url, route_hdrs, body)
                for url in audience_get_routes:
                    results[("GET", url)] = send("GET", url, route_hdrs)
                # Existing allowlisted HTTPS callers behind a loopback TLS proxy (no private-gate header).
                results[("GET", "https_allowlisted:/api/health")] = send("GET", "/api/health", https_allowlisted_hdrs)
                results[("GET", "https_allowlisted:/metrics")] = send("GET", "/metrics", https_allowlisted_hdrs)
                results[("GET", "https_allowlisted:/api/journal")] = send("GET", "/api/journal", https_allowlisted_hdrs)
                results[("GET", "https_allowlisted_wrong_scheme:/api/health")] = send(
                    "GET", "/api/health", {**https_allowlisted_hdrs, "Origin": f"http://{allowlisted_https_host}"}
                )
                return results
            finally:
                server.should_exit = True
                thread.join(timeout=5)

    before = _run_uvicorn(proxy_headers=True)
    after = _run_uvicorn(proxy_headers=False)

    # 1) /api/monitor/brief/v1: 403 before (ProxyHeadersMiddleware rewrote peer/scheme) -> 200 after (--no-proxy-headers).
    assert before[("GET", _BRIEF_PATH)][0] == 403
    assert after[("GET", _BRIEF_PATH)][0] == 200
    assert "monitor-brief.v1" in after[("GET", _BRIEF_PATH)][1]
    assert _TEST_SECRET not in after[("GET", _BRIEF_PATH)][1]

    # 2) Every other guarded refusal route stays 403 both before and after.
    for _tpl, method, url, _body in _GUARDED_REFUSAL_ROUTES:
        if (method, url) == ("GET", _BRIEF_PATH):
            continue
        assert before[(method, url)][0] == 403, ("before", method, url)
        assert after[(method, url)][0] == 403, ("after", method, url)
        assert _TEST_SECRET not in after[(method, url)][1]

    # 3) Every _direct_loopback_peer mutation route stays 403 both before and after (not opened by --no-proxy-headers!).
    for method, url, _body in direct_loopback_routes:
        assert before[(method, url)][0] == 403, ("before", method, url)
        assert after[(method, url)][0] == 403, ("after", method, url)

    # 4) /metrics stays public (no process metrics!) both before and after.
    assert before[("GET", "/metrics")][0] == 200
    assert after[("GET", "/metrics")][0] == 200
    assert "process_cpu_seconds_total" not in before[("GET", "/metrics")][1]
    assert "process_cpu_seconds_total" not in after[("GET", "/metrics")][1]
    assert _TEST_SECRET not in after[("GET", "/metrics")][1]

    # 5) Every other audience-scoped route keeps the exact same status and non-local classification before and after.
    for url in audience_get_routes[1:]:
        assert after[("GET", url)][0] == before[("GET", url)][0], (url, before[("GET", url)][0], after[("GET", url)][0])
        assert _TEST_SECRET not in after[("GET", url)][1]

    # 6) Existing allowlisted HTTPS origins behind a loopback TLS proxy preserve 200 on public routes, 403 on local routes.
    assert before[("GET", "https_allowlisted:/api/health")][0] == 200
    assert after[("GET", "https_allowlisted:/api/health")][0] == 200
    assert before[("GET", "https_allowlisted:/metrics")][0] == 200
    assert after[("GET", "https_allowlisted:/metrics")][0] == 200
    assert "process_cpu_seconds_total" not in after[("GET", "https_allowlisted:/metrics")][1]
    assert before[("GET", "https_allowlisted:/api/journal")][0] == 403
    assert after[("GET", "https_allowlisted:/api/journal")][0] == 403
    assert before[("GET", "https_allowlisted_wrong_scheme:/api/health")][0] == 403
    assert after[("GET", "https_allowlisted_wrong_scheme:/api/health")][0] == 403


def test_proxied_https_origin_trusts_only_singular_loopback_forwarded_proto(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: proxied HTTPS Origin check trusts non-loopback or duplicate X-Forwarded-Proto, or opens local guard."""
    allowlisted = "allowlisted.internal.example"
    monkeypatch.setenv(runtime_router.MONITOR_ALLOWED_HOSTS_ENV, allowlisted)
    _clear_gate(monkeypatch)
    base_headers = [
        (b"host", allowlisted.encode("ascii")),
        (b"origin", f"https://{allowlisted}".encode("ascii")),
        (b"sec-fetch-site", b"same-origin"),
        (b"x-forwarded-proto", b"https"),
    ]
    # Direct loopback peer with singular X-Forwarded-Proto: https passes browser middleware, never local body-read guard.
    ok_req = _raw_gate_request(path="/api/health", headers=base_headers)
    assert runtime_router.browser_request_access_refusal(ok_req) is None
    assert runtime_router.local_body_read_access_refusal(ok_req) == "forwarding_header_present"

    # Non-loopback peer cannot spoof X-Forwarded-Proto: https.
    remote_req = _raw_gate_request(path="/api/health", client=("198.51.100.7", 50000), headers=base_headers)
    assert runtime_router.browser_request_access_refusal(remote_req) == "invalid_origin"

    # Duplicate X-Forwarded-Proto headers are refused.
    dup_req = _raw_gate_request(
        path="/api/health",
        headers=[*base_headers, (b"x-forwarded-proto", b"https")],
    )
    assert runtime_router.browser_request_access_refusal(dup_req) == "invalid_origin"

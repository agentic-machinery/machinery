"""Defect class: a GET that returns 5xx is treated as a passing api verify."""

from __future__ import annotations

import dataclasses
import fcntl
import hashlib
import importlib.util
import json
import os
import resource
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from lu_machinery.api.route_contracts import RouteContract
from lu_machinery.ops import page_browser, verify_pages, verify_run
from lu_machinery.storage import topology
from tests.helpers.wheel import install_release, release_wheel

_REPO = Path(__file__).resolve().parents[2]
_FIXTURES = _REPO / "tests" / "ops" / "fixtures" / "verify_pages"
_LOOPBACK = "lu_machinery/packaging/systemd/learn-ukrainian-loopback.target"
_INSTALLED_PROBE = r"""
import json
from pathlib import Path

import lu_machinery.ops.verify_run as verify_run
from lu_machinery.common.repo_root import machinery_path, machinery_root

path = machinery_path("packaging/systemd/learn-ukrainian-loopback.target")
text = verify_run._loopback_text()
module = Path(verify_run.__file__).resolve()
legacy = module.parents[2] / "packaging" / "systemd" / "learn-ukrainian-loopback.target"
root = machinery_root().resolve()
print(json.dumps({
    "path": str(path.resolve()),
    "inside_package": path.resolve().is_relative_to(root),
    "is_file": path.is_file(),
    "legacy_exists": legacy.is_file(),
    "units": verify_run.pinned_units(text),
    "text": text,
}))
"""


def _contract(pattern: str, match: str) -> RouteContract:
    return RouteContract(
        pattern,
        match,  # type: ignore[arg-type]
        "http",
        "purpose",
        "source",
        "freshness",
        (),
        "overlap",
        "risk",
        "keep",
    )


def test_healthy_slow_route_passes_below_cap_and_above_cap_fails() -> None:
    """Defect class: a healthy route slower than the per-probe budget fails the gate."""
    release = threading.Event()

    class _LatencyHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/slow":
                if release.wait(timeout=1.15):
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")
                return
            if self.path == "/above-cap":
                if release.wait(timeout=0.5):
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"too late")
                return
            self.send_response(200)
            self.end_headers()

        def log_message(self, fmt: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _LatencyHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        receipt = verify_run.run(["api"], base_url=base, api_paths=["/slow"])
        capped = verify_run.run(
            ["api"], base_url=base, budget=0.15, api_paths=["/above-cap"]
        )
    finally:
        release.set()
        server.shutdown()
        server.server_close()

    assert receipt["ok"] is True
    area = receipt["areas"][0]
    assert area["passed"] == 1
    assert area["failed"] == []
    assert area["slow"] == ["/slow"]
    assert area["slow_threshold_s"] == verify_run.DEFAULT_SLOW_THRESHOLD_S
    check = area["checks"][0]
    assert check["target"] == "/slow"
    assert check["ok"] is True
    assert check["status"] == 200
    assert check["elapsed_s"] >= verify_run.DEFAULT_SLOW_THRESHOLD_S

    assert capped["ok"] is False
    capped_area = capped["areas"][0]
    assert capped_area["failed"] == ["/above-cap"]
    assert capped_area["checks"][0]["ok"] is False
    assert capped_area["checks"][0]["detail"] in {"timed out", "slower than 0.15s"}

    with pytest.raises(verify_run.VerifyFailure):
        verify_run.run(["api"], base_url=base, budget=float("nan"), api_paths=["/slow"])
    with pytest.raises(verify_run.VerifyFailure):
        verify_run.run(["api"], base_url=base, budget=float("inf"), api_paths=["/slow"])


def test_5xx_and_bad_openapi_shape_are_never_retried_into_a_pass() -> None:
    """Defect class: a 5xx is retried into a pass."""
    hits: dict[str, int] = {}

    class _FlakyFailureHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            count = hits.get(self.path, 0) + 1
            hits[self.path] = count
            if self.path == "/flaky-500":
                code = 500 if count == 1 else 200
                self.send_response(code)
                self.end_headers()
                self.wfile.write(b"err" if code == 500 else b"ok")
                return
            if self.path == "/openapi.json":
                self.send_response(200)
                self.end_headers()
                if count == 1:
                    self.wfile.write(b"not-json")
                else:
                    self.wfile.write(b'{"paths": {"/ok": {"get": {}}}}')
                return
            self.send_response(200)
            self.end_headers()

        def log_message(self, fmt: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _FlakyFailureHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        receipt = verify_run.run(["api"], base_url=base, api_paths=["/flaky-500"])
        bad_shape = verify_run.run(["api"], base_url=base)
    finally:
        server.shutdown()
        server.server_close()

    assert receipt["ok"] is False
    assert hits["/flaky-500"] == 1
    check = receipt["areas"][0]["checks"][0]
    assert check["ok"] is False
    assert check["status"] == 500
    assert check["detail"] == "HTTP 500"

    assert bad_shape["ok"] is False
    assert hits["/openapi.json"] == 1
    assert bad_shape["areas"][0]["checks"][0]["detail"] == "openapi.json was not JSON"


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/broken":
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"no")
            return
        if self.path in {"/ok", "/api/health"}:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"yes")
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, fmt: str, *args: object) -> None:
        return


def test_checkout_catches_broken_route_while_installed_monitor_passes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from lu_machinery.api import main, snapshot_store
    from lu_machinery.api.product_contribution import ProductContribution

    # CI runs from the installed wheel with the checkout package removed.
    # Give the verifier its own checkout and a real, distinct Git identity.
    root = tmp_path / "branch"
    module = root / "lu_machinery" / "ops" / "verify_run.py"
    module.parent.mkdir(parents=True)
    module.write_bytes(Path(verify_run.__file__).read_bytes())
    monkeypatch.chdir(root)
    subprocess.run(["git", "init", "-q"], check=True, timeout=10)
    subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=t@example.org",
                    "commit", "-q", "--allow-empty", "-m", "fixture"], check=True, timeout=10)
    spec = importlib.util.spec_from_file_location("checkout_verifier", module)
    assert spec and spec.loader
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)

    db = tmp_path / "live.db"
    monkeypatch.setenv(snapshot_store.SNAPSHOT_DB_ENV, str(db))
    monkeypatch.setenv("LU_TASK_SCRATCH", str(tmp_path))
    writer = snapshot_store.SnapshotStoreWriter(db)
    writer.write_heartbeat(pid=42, started_at=1, heartbeat_at=2, cycle_count=3, rss_bytes=4, cpu_seconds=5)
    writer.close()
    observed = []
    health = main._snapshot_health_summary

    def broken_health(request, ctx):
        summary = health(request, ctx)
        observed.append((snapshot_store.snapshot_db_path(ctx), summary["collector_heartbeat"]["pid"],
                         summary["collector_mode"]))
        raise RuntimeError("broken checkout route")

    monkeypatch.setattr(main, "load_product", lambda ctx: ProductContribution())
    monkeypatch.setattr(main, "_snapshot_health_summary", broken_health)
    monkeypatch.setattr(verifier, "discover_api_paths", lambda base, budget: (["/api/health"], False))
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(verifier, "DEFAULT_MONITOR", f"http://127.0.0.1:{server.server_port}")
    try:
        assert verifier.main(["--area", "api"]) == 0
        capsys.readouterr()
        assert verifier.main(["--area", "api", "--checkout"]) == 1
        captured = capsys.readouterr()
        assert captured.out, captured.err
        receipt = json.loads(captured.out)
        assert receipt["areas"][0]["checks"][0]["status"] == 500
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True, timeout=10).strip()
        assert receipt["checkout"]["commit"] == head
        assert receipt["checkout"]["clean"] is False  # the untracked verifier
        [(path, pid, mode)] = observed
        assert pid == 42 and mode == "external" and path != db and not path.exists()
        port = urlsplit(receipt["areas"][0]["base_url"]).port
        assert port and port != server.server_port
        with pytest.raises(ConnectionRefusedError):
            socket.create_connection(("127.0.0.1", port), timeout=1)
    finally:
        server.shutdown()
        server.server_close()


def test_a_5xx_route_fails_and_a_fast_200_does_not(monkeypatch, tmp_path) -> None:
    """A 5xx must fail the command, and the dashboard pipeline GET must be selected."""
    targets = verify_run.select_api_targets(
        ["/machinery"],
        [
            _contract("/api/dashboard", "prefix"),
            _contract("/api/fleet/facade/board", "exact"),
        ],
        [
            "/api/dashboard/pipeline",
            "/api/fleet/facade/board",
            "/api/dashboard/pipeline/{stage}",
        ],
    )
    assert "/api/dashboard/pipeline" in targets
    assert "/api/fleet/facade/board" in targets
    assert "/machinery" in targets
    assert all("{" not in target for target in targets)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    base = f"http://{host}:{port}"
    monkeypatch.setattr(
        verify_run,
        "discover_api_paths",
        lambda _base, budget=1.0: (["/ok", "/broken"], False),
    )
    receipt_path = tmp_path / "receipt.json"
    try:
        code = verify_run.main(
            ["--area", "api", "--base-url", base, "--receipt", str(receipt_path)]
        )
    finally:
        server.shutdown()
        server.server_close()

    assert code == 1
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["ok"] is False
    checks = {item["target"]: item for item in receipt["areas"][0]["checks"]}
    assert checks["/broken"]["ok"] is False
    assert checks["/broken"]["status"] == 500
    assert checks["/ok"]["ok"] is True


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ("valid", ""),
        ("missing", "selector_missing"),
        ("regular_file", "regular_file"),
        ("directory", "selector_not_file_or_link"),
        ("foreign", "selector_target_outside_generations"),
        ("linked_generation_directory", "generations_dir_not_real_directory"),
        ("dangling", "selected_generation_missing"),
        ("linked_generation", "selected_generation_not_regular_file"),
        ("writable", "current_generation_writable"),
        ("legacy_wal", "selected_generation_legacy_wal"),
        ("invalid_header", "candidate_not_sqlite"),
        ("sidecar", "selected_sidecars_present"),
        ("sidecar_directory", "selected_sidecar_not_regular_file"),
        ("missing_receipt", "selected_receipt_mismatch"),
        ("wrong_receipt_size", "selected_receipt_mismatch"),
        ("unreadable", "selection_unknown"),
    ],
)
def test_sources_smoke_passes_only_with_a_valid_selection(
    state, reason, monkeypatch, tmp_path, capsys, request
) -> None:
    """Defect class: smoke passes while the Sources selection is broken."""
    primary = tmp_path / "product"
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {primary / '.git/worktrees/probe'}\n")
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(worktree))
    monkeypatch.delenv("LU_SOURCES_DB", raising=False)
    topology.live_store_path.cache_clear()
    request.addfinalizer(topology.live_store_path.cache_clear)

    data = primary / "data"
    directory = data / "sources-generations"
    directory.mkdir(parents=True)
    candidate = tmp_path / "candidate.db"
    with closing(sqlite3.connect(candidate)) as conn:
        mode = "wal" if state == "legacy_wal" else "delete"
        assert conn.execute(f"PRAGMA journal_mode={mode}").fetchone() == (mode,)
        conn.execute("CREATE TABLE sample (value TEXT)")
    if state == "invalid_header":
        candidate.write_bytes(b"not sqlite")
    digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
    name = f"sources.20261201T000000Z-{digest[:12]}.db"
    generation = directory / name
    selector = data / "sources.db"
    if state == "linked_generation_directory":
        directory.rmdir()
        directory.symlink_to(tmp_path, target_is_directory=True)
    if state == "regular_file":
        candidate.rename(selector)
    elif state == "directory":
        selector.mkdir()
    elif state == "foreign":
        selector.symlink_to(candidate)
    elif state != "missing":
        selector.symlink_to(f"sources-generations/{name}")

    if state == "linked_generation":
        generation.symlink_to(candidate)
    elif state not in {"missing", "regular_file", "directory", "foreign", "linked_generation_directory", "dangling"}:
        candidate.rename(generation)
        size = generation.stat().st_size
        generation.chmod(0o644 if state == "writable" else 0o444)
        if state != "missing_receipt":
            generation.with_name(f"{name}.receipt.json").write_text(
                json.dumps(
                    {
                        "schema": "sources-generation.receipt.v1",
                        "generation": name,
                        "sha256": digest,
                        "size_bytes": size + (state == "wrong_receipt_size"),
                        "state": "published",
                    }
                )
            )
        if state in {"sidecar", "sidecar_directory"}:
            sidecar = generation.with_name(f"{name}-journal")
            if state == "sidecar_directory":
                sidecar.mkdir(mode=0o555)
            else:
                sidecar.touch(mode=0o444)
    if state == "unreadable":
        open_file = os.open

        def refuse_generation_open(path, *args, **kwargs):
            if path == generation:
                raise PermissionError("test generation is unreadable")
            return open_file(path, *args, **kwargs)

        monkeypatch.setattr(os, "open", refuse_generation_open)

    def healthy_exchange(url, **_kwargs):
        body = (
            b'{"status": "ok"}'
            if url.endswith("/health")
            else b'{"result":{"content":[{"text":"matches in VESUM"}]}}'
        )
        return 200, body, 0.01, ""

    monkeypatch.setattr(verify_run, "_exchange", healthy_exchange)
    code = verify_run.main(["--area", "sources"])
    receipt = json.loads(capsys.readouterr().out)
    area = receipt["areas"][0]
    checks = {item["target"]: item for item in area["checks"]}
    assert checks["/health"]["ok"] is True
    assert checks["verify_word"]["ok"] is True
    assert code == (1 if reason else 0)
    assert receipt["ok"] is (not reason)
    assert area["failed"] == (["store_selection"] if reason else [])
    assert checks["store_selection"]["detail"] == reason
    assert checks["store_selection"]["elapsed_s"] < area["budget_s"]


@pytest.mark.parametrize("case", [
    "valid", "offline", "wrong_selector", "missing_identity", "switched", "tool_error", "wrong_word", "http_error",
])
def test_peer_sources_requires_stable_identity_and_live_lookup(monkeypatch, case):
    """Placement-dependent environment drift: a healthy tunnel masks the wrong store or a failed lookup."""
    monkeypatch.setenv("LU_PLACED_LAUNCH", "task:" + "a" * 24 + ":1")
    monkeypatch.delenv("LU_SOURCES_DB", raising=False)
    monkeypatch.setattr(verify_run.generations, "verify_selection", lambda: pytest.fail("peer opened local store"))
    calls = []

    def exchange(url, *, method, body=None, **kwargs):
        if url == verify_run.DEFAULT_SOURCES + "/health":
            assert method == "GET"
            if case == "offline":
                return None, b"", 0.1, "connection failed"
            path = "/product/data/other.db" if case == "wrong_selector" else "/product/data/sources.db"
            return 200, json.dumps({"status": "ok", "db_path": path}).encode(), 0.01, ""
        assert url == verify_run.DEFAULT_SOURCES + "/mcp" and method == "POST"
        request = json.loads(body)
        assert request["method"] == "tools/call"
        params = request["params"]
        calls.append(params["name"])
        status = 200
        if params["name"] == "mcp_server_identity":
            assert params["arguments"] == {}
            digest = "b" * 64 if case == "switched" and len(calls) > 1 else "a" * 64
            identity = {"scheme": "file-meta-v1", "sha256": digest}
            text = json.dumps({"sources_db_meta_identity": identity, "sources_db_bytes": 1000})
            result = {"content": [{"text": "{}" if case == "missing_identity" else text}]}
        else:
            assert params == {"name": "verify_word", "arguments": {"word": verify_run.DEFAULT_WORD}}
            status = 403 if case == "http_error" else 200
            word = "other" if case == "wrong_word" else verify_run.DEFAULT_WORD
            result = {"isError": case == "tool_error", "content": [{"text": f"'{word}' — matches in VESUM:"}],
                      "structuredContent": {"tool": "verify_word", "query": {"word": word}, "match_count": 1,
                                            "status": "ok", "success": True}}
        return status, json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode(), 0.01, ""

    monkeypatch.setattr(verify_run, "_exchange", exchange)
    area = verify_run.run_sources(verify_run.DEFAULT_SOURCES, verify_run.DEFAULT_WORD)
    assert area["ok"] is (case == "valid")
    if case == "valid":
        assert calls == ["mcp_server_identity", "verify_word", "mcp_server_identity"]
        assert area["sources_db_meta_identity"] == {"scheme": "file-meta-v1", "sha256": "a" * 64}
    elif case in {"tool_error", "wrong_word", "http_error"}:
        assert "verify_word" in area["failed"]
    else:
        assert "store_selection" in area["failed"]
    assert "/product/" not in json.dumps(area)


def test_installed_wheel_ships_loopback_target_inside_the_package(tmp_path: Path) -> None:
    """Defect class: an installed wheel omits the loopback target, so host verify reports it unreadable."""
    wheel = release_wheel(_REPO, tmp_path)
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
        assert _LOOPBACK in names
        assert "packaging/systemd/learn-ukrainian-loopback.target" not in names
        shipped = archive.read(_LOOPBACK)
    # The pytest job removes checkout lu_machinery before the test runs and
    # points LU_TEST_WHEEL at the wheel built from that tree. Compare the
    # installed text with the wheel bytes. When the checkout file is still
    # present, it must be those same bytes.
    checkout = _REPO / _LOOPBACK
    if checkout.is_file():
        assert shipped == checkout.read_bytes()
    python = install_release(wheel, tmp_path / "consumer")
    ran = subprocess.run(
        [str(python), "-I", "-c", _INSTALLED_PROBE],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr
    located = json.loads(ran.stdout)
    assert isinstance(located, dict)
    units = located["units"]
    assert isinstance(units, list) and all(isinstance(unit, str) for unit in units)
    assert located["is_file"] is True
    assert located["inside_package"] is True
    assert located["legacy_exists"] is False
    assert located["text"] == shipped.decode()
    assert located["units"] == [
        "learn-ukrainian-api.service",
        "learn-ukrainian-sources.service",
        "learn-ukrainian-work.service",
        "learn-ukrainian-astro.service",
    ]
    assert located["path"].endswith("/lu_machinery/packaging/systemd/learn-ukrainian-loopback.target")


def _load_fixture_manifest() -> dict[str, object]:
    return json.loads((_FIXTURES / "manifest.json").read_text(encoding="utf-8"))


def _inject_fault(html_text: str, fault: str) -> bytes:
    if not fault:
        return html_text.encode("utf-8")
    tag = f"<script>window.__FAULT__ = {json.dumps(fault)};</script>"
    return html_text.replace("<script>", f"{tag}\n<script>", 1).encode("utf-8")


class _HomeFixtureServer:
    """Loopback server serving both canonical home fixtures with deterministic fault hooks."""

    def __init__(
        self,
        *,
        machinery_fault: str = "",
        product_fault: str = "",
        alerts_payload: dict[str, object] | None = None,
        subs_payload: dict[str, object] | None = None,
        overview_payload: dict[str, object] | None = None,
        alerts_status: int = 200,
        refresh_alerts_status: int | None = None,
        overlap_payloads: tuple[dict[str, object], dict[str, object]] | None = None,
        redirect_map: dict[str, str] | None = None,
    ) -> None:
        manifest = _load_fixture_manifest()
        pages = manifest["pages"]
        assert isinstance(pages, list)
        machinery_fixtures = pages[0]["source_fixtures"]
        product_fixtures = pages[1]["source_fixtures"]
        self.machinery_html = _inject_fault(
            (_FIXTURES / "machinery_home.html").read_text(encoding="utf-8"), machinery_fault
        )
        self.product_html = _inject_fault(
            (_FIXTURES / "product_home.html").read_text(encoding="utf-8"), product_fault
        )
        self.alerts_payload = alerts_payload if alerts_payload is not None else machinery_fixtures["/api/ops/v1/alerts"]
        self.subs_payload = subs_payload if subs_payload is not None else machinery_fixtures["/api/runtime/subscriptions"]
        self.overview_payload = overview_payload if overview_payload is not None else product_fixtures["/api/product/overview"]
        self.alerts_status = alerts_status
        self.refresh_alerts_status = refresh_alerts_status
        self.overlap_payloads = overlap_payloads
        self.redirect_map = dict(redirect_map or {})
        self.hits: list[str] = []
        self.probe_headers: list[str | None] = []
        self._alerts_count = 0
        self._lock = threading.Lock()
        self._overlap_new_acked = threading.Event()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> _HomeFixtureServer:
        owner = self

        class _PageHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parsed = urlsplit(self.path)
                path = parsed.path
                query = parse_qs(parsed.query)
                with owner._lock:
                    owner.hits.append(path)
                    owner.probe_headers.append(self.headers.get("X-LU-Probe"))
                if path in owner.redirect_map:
                    self.send_response(302)
                    self.send_header("Location", owner.redirect_map[path])
                    self.end_headers()
                    return
                if path == "/machinery":
                    self._send(200, "text/html; charset=utf-8", owner.machinery_html)
                    return
                if path == "/":
                    self._send(200, "text/html; charset=utf-8", owner.product_html)
                    return
                if path == "/api/ops/v1/ack":
                    if query.get("req") == ["3"]:
                        owner._overlap_new_acked.set()
                    self._send(200, "application/json", b'{"acked":true}')
                    return
                if path == "/api/ops/v1/alerts":
                    req_tag = query.get("req", [""])[0]
                    if owner.overlap_payloads is not None and req_tag in ("2", "3"):
                        old_doc, new_doc = owner.overlap_payloads
                        if req_tag == "2":
                            # Hold browser-sequenced req=2 until the page confirms it rendered req=3.
                            owner._overlap_new_acked.wait(timeout=5.0)
                            self._send(200, "application/json", json.dumps(old_doc).encode("utf-8"))
                            return
                        self._send(200, "application/json", json.dumps(new_doc).encode("utf-8"))
                        return
                    with owner._lock:
                        owner._alerts_count += 1
                        call_num = owner._alerts_count
                    status = (
                        owner.refresh_alerts_status
                        if owner.refresh_alerts_status is not None and call_num >= 2
                        else owner.alerts_status
                    )
                    body = b'{"error":"not found"}' if status >= 400 else json.dumps(owner.alerts_payload).encode("utf-8")
                    self._send(status, "application/json", body)
                    return
                if path == "/api/runtime/subscriptions":
                    self._send(200, "application/json", json.dumps(owner.subs_payload).encode("utf-8"))
                    return
                if path == "/api/product/overview":
                    self._send(200, "application/json", json.dumps(owner.overview_payload).encode("utf-8"))
                    return
                self._send(404, "application/json", b'{"detail":"missing"}')

            def _send(self, code: int, content_type: str, payload: bytes) -> None:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, fmt: str, *args: object) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _PageHandler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    @property
    def base_url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_port}"

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self._overlap_new_acked.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


@pytest.fixture(scope="module")
def chrome_loaded() -> None:
    """Start Chrome and open a page once, so no page budget pays for the browser's first start.

    That start reads 300 MB from the disk. With a CI runner's disk busy it took longer than the
    page budgets, so a healthy page failed now and then (#3324).
    """
    spec = verify_pages.parse_manifest(_load_fixture_manifest())[0][0]
    budgets = verify_pages.PageBudgets(
        total_s=90.0, per_page_s=90.0, settle_s=90.0, max_redirects=2, max_response_bytes=1_048_576
    )
    deadline = time.monotonic() + budgets.total_s
    with (
        _HomeFixtureServer() as server,
        verify_pages.ChromeCdpAdapter(deadline=deadline, base_url=server.base_url) as browser,
    ):
        seen = browser.observe_page(server.base_url, spec, budgets=budgets, deadline=deadline)
    assert seen.initial_settled and not seen.error_code, (seen.error_code, seen.error_detail, seen.elapsed_s)


@pytest.mark.parametrize("stream", ["announcement", "holder", "websocket"])
def test_pages_devtools_reads_above_select_descriptor_limit(stream: str) -> None:
    """A crowded process must still read the startup pipe, the holder's state and the DevTools socket."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard != resource.RLIM_INFINITY and hard <= 1024:
        pytest.skip("hard descriptor limit does not permit a descriptor above 1023")
    raised = soft != resource.RLIM_INFINITY and soft <= 1024
    try:
        if raised:
            resource.setrlimit(resource.RLIMIT_NOFILE, (1025, hard))
        reader, writer = socket.socketpair()
        with reader, writer, socket.socket(fileno=fcntl.fcntl(reader, fcntl.F_DUPFD_CLOEXEC, 1024)) as high:
            url = "ws://127.0.0.1:1234/devtools/browser/demo"
            writer.sendall(f"DevTools listening on {url}\n".encode())
            deadline = time.monotonic() + 2
            if stream == "announcement":
                _output, match = page_browser._read_until(high, page_browser._ANNOUNCEMENT, deadline)
                assert match is not None and match.group(1) == b"/devtools/browser/demo"
            elif stream == "holder":
                assert page_browser._ended(high.fileno())  # readable, as a pidfd is once its process ended
            else:
                ws = object.__new__(verify_pages._LoopbackWebSocket)
                ws._sock = high
                ws._buf = bytearray()
                ws._fill(deadline)
                assert url.encode() in ws._buf
    finally:
        if raised:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


@pytest.mark.usefixtures("chrome_loaded")
def test_pages_cli_passes_both_fixture_homes_with_valid_zero_and_safe_diagnostics(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect class: --area pages fails valid fixture homes, rejects valid zero, or leaks response bodies."""
    monkeypatch.setattr(
        verify_run,
        "joined_contracts",
        lambda: (["/machinery", "/"], [], True),
    )
    receipt_path = tmp_path / "pages-receipt.json"
    with _HomeFixtureServer() as server:
        code = verify_run.main(
            [
                "--area",
                "pages",
                "--base-url",
                server.base_url,
                "--pages-manifest",
                str(_FIXTURES / "manifest.json"),
                "--receipt",
                str(receipt_path),
            ]
        )

    stdout_text = capsys.readouterr().out
    assert code == 0, stdout_text
    assert "verify" in server.probe_headers
    receipt = json.loads(stdout_text)
    assert receipt == json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["schema_version"] == "verify-run.v1"
    assert receipt["ok"] is True
    area = receipt["areas"][0]
    assert area["area"] == "pages"
    assert area["product_contracts"] is True
    assert area["counts"] == {"expected": 9, "checked": 9, "failed": 0, "unobserved": 0}
    assert {p["page"] for p in area["pages"]} == {"/machinery", "/"}
    assert {p["application"] for p in area["pages"]} == {"machinery", "learn-ukrainian"}
    # Safe diagnostics: raw response values never leak into the receipt JSON.
    assert "High CPU load" not in stdout_text
    assert "Disk nearing limit" not in stdout_text

    # Product home failing control: valid zero turned empty fails with exact coordinates.
    with _HomeFixtureServer(product_fault="zero-to-empty") as bad_prod:
        bad_code = verify_run.main(
            [
                "--area",
                "pages",
                "--base-url",
                bad_prod.base_url,
                "--pages-manifest",
                str(_FIXTURES / "manifest.json"),
                "--page",
                "/",
            ]
        )
    bad_prod_text = capsys.readouterr().out
    assert bad_code == 1, bad_prod_text
    bad_prod_receipt = json.loads(bad_prod_text)
    assert bad_prod_receipt["ok"] is False
    prod_zero = next(
        c
        for c in bad_prod_receipt["areas"][0]["checks"]
        if c["application"] == "learn-ukrainian"
        and c["page"] == "/"
        and c["row"] == "totals-plan"
        and c["fact"] == "plan_reviewed"
    )
    assert prod_zero["reason_code"] == "zero_to_empty", bad_prod_text


# Fake browsers for the startup phases. Each ignores Chrome's flags; the adapter
# kills its process group on exit, which ends the blocking select().
_FAKE_BROWSER_SCRIPTS = {
    # Never announces DevTools: the launch/announcement phase outlives the budget.
    "silent": "import select\nselect.select([], [], [])\n",
    # Announces DevTools, accepts the WebSocket, never answers the upgrade: the
    # handshake phase outlives its deadline (the hosted failure in #2734).
    "mute_handshake": (
        "import select, socket, sys\n"
        "srv = socket.create_server(('127.0.0.1', int(sys.argv[-1].split('=')[1])))\n"
        "port = srv.getsockname()[1]\n"
        "sys.stderr.write(f'\\nDevTools listening on ws://127.0.0.1:{port}/devtools/browser/fake\\n')\n"
        "sys.stderr.flush()\n"
        "conn, _ = srv.accept()\n"
        "select.select([], [], [])\n"
    ),
    # Announces DevTools, then drops the WebSocket before the upgrade answer.
    "dropped_handshake": (
        "import select, socket, sys\n"
        "srv = socket.create_server(('127.0.0.1', int(sys.argv[-1].split('=')[1])))\n"
        "port = srv.getsockname()[1]\n"
        "sys.stderr.write(f'\\nDevTools listening on ws://127.0.0.1:{port}/devtools/browser/fake\\n')\n"
        "sys.stderr.flush()\n"
        "conn, _ = srv.accept()\n"
        "conn.recv(65536)\n"
        "conn.close()\n"
        "select.select([], [], [])\n"
    ),
    # Exits before announcing DevTools: no browser is available.
    "exits": "raise SystemExit(0)\n",
    # Completes the WebSocket upgrade, then stops reading: DevTools writes back up.
    "stalled_reader": (
        "import base64, hashlib, select, socket, sys\n"
        "srv = socket.socket()\n"
        "srv.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)\n"
        "srv.bind(('127.0.0.1', int(sys.argv[-1].split('=')[1])))\n"
        "srv.listen(1)\n"
        "port = srv.getsockname()[1]\n"
        "sys.stderr.write(f'\\nDevTools listening on ws://127.0.0.1:{port}/devtools/browser/fake\\n')\n"
        "sys.stderr.flush()\n"
        "conn, _ = srv.accept()\n"
        "head = b''\n"
        "while b'\\r\\n\\r\\n' not in head:\n"
        "    head += conn.recv(4096)\n"
        "key = next(line.split(b':', 1)[1].strip() for line in head.split(b'\\r\\n')"
        " if line.lower().startswith(b'sec-websocket-key:'))\n"
        "accept = base64.b64encode(hashlib.sha1(key + b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest())\n"
        "conn.sendall(b'HTTP/1.1 101 Switching Protocols\\r\\nUpgrade: websocket\\r\\n'"
        " b'Connection: Upgrade\\r\\nSec-WebSocket-Accept: ' + accept + b'\\r\\n\\r\\n')\n"
        "select.select([], [], [])\n"
    ),
}


def _fake_browser(tmp_path: Path, mode: str) -> Path:
    path = tmp_path / f"fake-browser-{mode}"
    path.write_text(f"#!{Path(sys.executable).resolve()} -I\n{_FAKE_BROWSER_SCRIPTS[mode]}", encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.mark.parametrize(
    ("mode", "total_s", "reason_code", "detail_word", "min_elapsed_s"),
    [
        ("silent", 30.0, "browser_startup_timeout", "announcement", 0.49),
        ("mute_handshake", 30.0, "browser_startup_timeout", "handshake", 0.49),
        ("dropped_handshake", 30.0, "browser_error", "DevTools connection", 0.0),
        ("exits", 30.0, "browser_unavailable", "exited", 0.0),
    ],
)
def test_pages_browser_startup_failures_are_typed_unobserved_and_never_pass(
    mode: str,
    total_s: float,
    reason_code: str,
    detail_word: str,
    min_elapsed_s: float,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: a browser that is slow, mute, dropped or absent at startup passes, crashes the run, or is reported as page-budget exhaustion."""
    monkeypatch.setattr(verify_run, "joined_contracts", lambda: (["/machinery", "/"], [], True))
    monkeypatch.setenv(page_browser.BROWSER_BIN_ENV, str(_fake_browser(tmp_path, mode)))
    launch_elapsed: list[float] = []
    if mode == "silent":
        # Start the announcement clock only once the relays and namespace stand,
        # so a busy runner cannot spend the budget before the browser launches.
        real_launch = page_browser.HostBrowser._launch

        def _half_second_announcement(
            self: page_browser.HostBrowser, binary: Path, nsenter: Path, pid: int, deadline: float
        ) -> str:
            t0 = time.monotonic()
            try:
                return real_launch(self, binary, nsenter, pid, min(deadline, t0 + 0.5))
            finally:
                launch_elapsed.append(time.monotonic() - t0)

        monkeypatch.setattr(page_browser.HostBrowser, "_launch", _half_second_announcement)
    elif mode == "mute_handshake":
        # Start the handshake clock only once the announcement arrived, so a slow
        # child interpreter cannot move the expiry into the announcement phase.
        real_ws = verify_pages._LoopbackWebSocket

        class _HalfSecondHandshake(real_ws):  # type: ignore[valid-type,misc]
            def __init__(self, ws_url: str, *, deadline: float) -> None:
                super().__init__(ws_url, deadline=min(deadline, time.monotonic() + 0.5))

        monkeypatch.setattr(verify_pages, "_LoopbackWebSocket", _HalfSecondHandshake)
    with _HomeFixtureServer() as server:
        started = time.monotonic()
        code = verify_run.main(
            [
                "--area",
                "pages",
                "--base-url",
                server.base_url,
                "--pages-manifest",
                str(_FIXTURES / "manifest.json"),
                "--pages-total-budget-seconds",
                str(total_s),
            ]
        )
        took_s = time.monotonic() - started
        assert server.hits == []

    receipt = json.loads(capsys.readouterr().out)
    assert code == 1
    assert receipt["ok"] is False
    area = receipt["areas"][0]
    assert area["counts"] == {"expected": 9, "checked": 0, "failed": 0, "unobserved": 9}
    assert area["pages"] == []
    for check in area["checks"]:
        assert check["outcome"] == "unobserved"
        assert check["reason_code"] == reason_code
        assert detail_word in check["detail"]
        assert check["elapsed_s"] >= min_elapsed_s
    if launch_elapsed:
        assert launch_elapsed[0] >= min_elapsed_s
    # Bounded: the run ends within its declared total budget plus teardown grace.
    assert took_s < total_s + 5.0


def test_pages_browser_startup_is_bounded_by_the_declared_total_budget_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Defect class: an undeclared startup constant shorter than the total budget fails slow but healthy browser startups."""
    monkeypatch.setattr(verify_run, "joined_contracts", lambda: (["/machinery", "/"], [], True))
    monkeypatch.setenv(page_browser.BROWSER_BIN_ENV, str(_fake_browser(tmp_path, "exits")))
    seen: list[float] = []
    real_start = page_browser.HostBrowser.start

    def recording_start(self: page_browser.HostBrowser, deadline: float) -> str:
        seen.append(deadline - time.monotonic())
        return real_start(self, deadline)

    monkeypatch.setattr(page_browser.HostBrowser, "start", recording_start)
    receipt = verify_run.run(
        ["pages"],
        base_url="http://127.0.0.1:8765",
        pages_manifest=_FIXTURES / "manifest.json",
        pages_total_budget_s=600.0,
    )
    assert receipt["ok"] is False
    assert len(seen) == 1
    # Startup may use what remains of the 600 s run budget, not a hidden shorter cap.
    assert 590.0 < seen[0] <= 600.0


def test_pages_devtools_write_to_a_browser_that_stopped_reading_ends_at_the_phase_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Defect class: a DevTools write blocks past the caller's page or total deadline when the browser stops reading."""
    monkeypatch.setenv(page_browser.BROWSER_BIN_ENV, str(_fake_browser(tmp_path, "stalled_reader")))
    with verify_pages.ChromeCdpAdapter(
        deadline=time.monotonic() + 60.0, base_url="http://127.0.0.1:8765"
    ) as browser:
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            # 4 MiB is several times what a stalled loopback reader absorbs.
            browser._send("Runtime.evaluate", {"expression": "x" * 4_194_304}, deadline=started + 0.5)
        took_s = time.monotonic() - started
    # The write ends near its 0.5 s deadline, not at the 60 s connection-time socket timeout.
    assert took_s < 10.0


@pytest.mark.parametrize("lost_with", [EOFError("DevTools socket closed"), BrokenPipeError(32, "Broken pipe")])
def test_pages_devtools_loss_during_page_observation_is_typed_unobserved(
    lost_with: BaseException, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: a browser connection lost after startup crashes the run instead of leaving every page unobserved."""
    monkeypatch.setattr(verify_run, "joined_contracts", lambda: (["/machinery", "/"], [], True))

    class _LostConnectionAdapter(verify_pages.ChromeCdpAdapter):
        def __enter__(self) -> _LostConnectionAdapter:
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def _send(self, method: str, params: object = None, **kwargs: object) -> dict[str, object]:
            raise lost_with

    receipt = verify_run.run(
        ["pages"],
        base_url="http://127.0.0.1:8765",
        pages_manifest=_FIXTURES / "manifest.json",
        pages_adapter_factory=lambda: _LostConnectionAdapter(
            deadline=time.monotonic() + 30.0, base_url="http://127.0.0.1:8765"
        ),
    )
    assert receipt["ok"] is False
    area = receipt["areas"][0]
    assert area["counts"] == {"expected": 9, "checked": 0, "failed": 0, "unobserved": 9}
    assert {p["page"] for p in area["pages"]} == {"/machinery", "/"}
    assert {(c["reason_code"], c["detail"]) for c in area["checks"]} == {
        ("browser_error", "DevTools connection lost during page observation")
    }


# CDP Network.ErrorReason: the only errorReason values Chrome accepts in Fetch.failRequest.
_CDP_ERROR_REASONS = frozenset(
    {
        "Failed", "Aborted", "TimedOut", "AccessDenied", "ConnectionClosed", "ConnectionReset", "ConnectionRefused",
        "ConnectionAborted", "ConnectionFailed", "NameNotResolved", "InternetDisconnected", "AddressUnreachable",
        "BlockedByClient", "BlockedByResponse",
    }
)


class _ChildTargetDevTools:
    """Scripted DevTools socket: navigation spawns one child target whose setup command ``reject`` is refused.

    Like Chrome, it refuses ``Fetch.enable`` on a dedicated ``worker`` target and an unknown
    ``Fetch.failRequest`` errorReason. ``redirects`` replays that many redirects of one page request.
    """

    def __init__(self, *, target_type: str = "iframe", reject: str | None = None, redirects: int = 0) -> None:
        self.target_type = target_type
        self.reject = reject
        self.redirects = redirects
        self.sent: list[dict[str, Any]] = []
        self.refused: list[str] = []
        self._replies: list[dict[str, Any]] = []
        self._no_frame = threading.Event()

    def send_text(self, text: str, *, deadline: float) -> None:
        msg = json.loads(text)
        self.sent.append(msg)
        method, params = msg["method"], msg.get("params") or {}
        result: dict[str, Any] = {}
        if method == "Target.createTarget":
            result = {"targetId": "page-target"}
        elif method == "Target.attachToTarget":
            result = {"sessionId": "page-session"}
        elif method == "Runtime.evaluate":
            facts = params["expression"].count('"row_selector"')
            result = {"result": {"value": [{} for _ in range(facts)] if facts else True}}
        on_child = msg.get("sessionId") == "child-session"
        if (
            (on_child and method == self.reject)
            or (on_child and method == "Fetch.enable" and self.target_type == "worker")
            or (method == "Fetch.failRequest" and params.get("errorReason") not in _CDP_ERROR_REASONS)
        ):
            self.refused.append(method)
            self._replies.append({"id": msg["id"], "error": {"code": -32000, "message": "refused"}})
        else:
            self._replies.append({"id": msg["id"], "result": result})
        if method == "Page.navigate":
            self._replies.append(
                {
                    "method": "Target.attachedToTarget",
                    "sessionId": "page-session",
                    "params": {
                        "sessionId": "child-session",
                        "targetInfo": {"type": self.target_type},
                        "waitingForDebugger": True,
                    },
                }
            )
            for hop in range(self.redirects + 1):
                self._replies.append(
                    {
                        "method": "Fetch.requestPaused",
                        "sessionId": "page-session",
                        "params": {
                            "requestId": f"fetch-{hop}",
                            "networkId": "net-1",
                            "request": {"url": "http://127.0.0.1:8765/loop"},
                        },
                    }
                )

    def recv_text(self, *, deadline: float) -> str:
        if self._replies:
            return json.dumps(self._replies.pop(0))
        # Like an idle DevTools socket: no frame arrives before the caller's deadline.
        self._no_frame.wait(max(0.0, deadline - time.monotonic()))
        raise TimeoutError

    def close(self) -> None:
        return None


def _run_scripted_page(devtools: _ChildTargetDevTools, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr(verify_run, "joined_contracts", lambda: (["/machinery"], [], False))
    spec = verify_pages.parse_manifest(_load_fixture_manifest())[0][0]
    budgets = verify_pages.PageBudgets(
        total_s=30.0, per_page_s=15.0, settle_s=0.3, max_redirects=2, max_response_bytes=1_048_576
    )

    class _ScriptedAdapter(verify_pages.ChromeCdpAdapter):
        def __enter__(self) -> _ScriptedAdapter:
            self._ws = devtools  # type: ignore[assignment]
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

    return verify_run.run(
        ["pages"],
        base_url="http://127.0.0.1:8765",
        pages_specs=[spec],
        pages_budgets=budgets,
        pages_adapter_factory=lambda: _ScriptedAdapter(
            deadline=time.monotonic() + 30.0, base_url="http://127.0.0.1:8765"
        ),
    )


@pytest.mark.parametrize(
    ("target_type", "reject", "setup"),
    [
        ("iframe", "Target.setAutoAttach", ["Target.setAutoAttach", "Fetch.enable"]),
        ("iframe", "Fetch.enable", ["Target.setAutoAttach", "Fetch.enable"]),
        ("iframe", None, ["Target.setAutoAttach", "Fetch.enable"]),
        ("worker", "Target.setAutoAttach", ["Target.setAutoAttach"]),
        ("worker", None, ["Target.setAutoAttach"]),
    ],
)
def test_pages_rejected_child_target_setup_fails_the_page_and_never_resumes_the_child(
    target_type: str, reject: str | None, setup: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: an error reply to a child target's setup command is treated like success, so the child resumes without its controls."""
    devtools = _ChildTargetDevTools(target_type=target_type, reject=reject)
    receipt = _run_scripted_page(devtools, monkeypatch)
    child_methods = [m["method"] for m in devtools.sent if m.get("sessionId") == "child-session"]
    checks = receipt["areas"][0]["checks"]
    assert checks
    if reject is None:
        # Control: every setup command succeeds, so the child resumes and no child failure is reported.
        # A dedicated worker gets no Fetch.enable: Chrome has no Fetch domain there.
        assert child_methods == [*setup, "Runtime.runIfWaitingForDebugger"]
        assert devtools.refused == []
        assert not any("child target" in c["detail"] for c in checks)
        return
    assert child_methods == setup
    assert receipt["ok"] is False
    assert {(c["outcome"], c["reason_code"], c["detail"]) for c in checks} == {
        ("unobserved", "browser_error", f"CDP {reject} failed on a child target")
    }


def test_pages_redirect_cap_fails_the_request_with_an_error_reason_chrome_accepts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: the redirect cap sends an errorReason outside CDP Network.ErrorReason, so Chrome refuses to fail the request."""
    devtools = _ChildTargetDevTools(redirects=3)
    receipt = _run_scripted_page(devtools, monkeypatch)
    failed = [m["params"]["errorReason"] for m in devtools.sent if m["method"] == "Fetch.failRequest"]
    assert len(failed) == 1
    assert devtools.refused == []
    assert receipt["ok"] is False
    nav = next(c for c in receipt["areas"][0]["checks"] if c["fact"] == "_navigation")
    assert (nav["outcome"], nav["reason_code"]) == ("failed", "redirect_limit_exceeded")


@pytest.mark.usefixtures("chrome_loaded")
@pytest.mark.parametrize(
    ("fault", "expected_reason", "expected_row", "expected_fact", "expect_unobserved"),
    [
        ("wrong-row", "value_mismatch", "alert:HighLoad", "title", False),
        ("duplicate", "duplicate_row", "alert:HighLoad", "title", False),
        ("blank", "blank_cell", "alert:HighLoad", "title", False),
        ("hidden", "hidden_cell", "alert:HighLoad", "title", False),
        ("ancestor-clipped", "hidden_cell", "alert:HighLoad", "title", False),
        ("clip-path-inset", "hidden_cell", "alert:HighLoad", "title", False),
        ("clip-path-polygon", "clip_unobservable", "alert:HighLoad", "title", True),
        ("known-to-unknown", "known_to_unknown", "alert:HighLoad", "title", False),
        ("zero-to-empty", "zero_to_empty", "pool:claude-a", "blocked_count", False),
        ("stale-boundary", "stale_boundary", "alerts", "freshness", False),
        ("never-ready", "page_timeout", "alert:HighLoad", "title", True),
        ("missing-source", "missing_source", "pool:claude-a", "weekly_left", True),
    ],
)
def test_pages_detects_each_dom_and_source_defect_with_exact_coordinates(
    fault: str,
    expected_reason: str,
    expected_row: str,
    expected_fact: str,
    expect_unobserved: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: visible DOM disagreements or omitted sources pass page verification undetected."""
    monkeypatch.setattr(verify_run, "joined_contracts", lambda: (["/machinery", "/"], [], True))
    manifest_doc = _load_fixture_manifest()
    specs, budgets, _policy = verify_pages.parse_manifest(manifest_doc)
    machinery_spec = specs[0]
    if fault in ("ancestor-clipped", "clip-path-inset", "clip-path-polygon"):
        machinery_spec = verify_pages.PageFactSpec(
            application=machinery_spec.application,
            page=machinery_spec.page,
            template=machinery_spec.template,
            ready_selector=machinery_spec.ready_selector,
            facts=tuple(
                verify_pages.FactExpectation(
                    row=f.row,
                    fact=f.fact,
                    source_endpoint=f.source_endpoint,
                    source_pointer=f.source_pointer,
                    row_selector=f.row_selector,
                    cell_selector="[data-fact='title']" if f.fact == "title" else f.cell_selector,
                    value_type=f.value_type,
                    enum_map=f.enum_map,
                    allow_unknown=f.allow_unknown,
                    freshness=f.freshness,
                    format_template=f.format_template,
                    expected_status=f.expected_status,
                )
                for f in machinery_spec.facts
            ),
            budgets=machinery_spec.budgets,
            source_fixtures=machinery_spec.source_fixtures,
        )
    if fault == "missing-source":
        budgets = verify_pages.PageBudgets(
            total_s=30.0, per_page_s=15.0, settle_s=0.4, max_redirects=2, max_response_bytes=1_048_576
        )
    elif fault == "never-ready":
        budgets = verify_pages.PageBudgets(
            total_s=30.0, per_page_s=15.0, settle_s=1.5, max_redirects=2, max_response_bytes=1_048_576
        )

    with _HomeFixtureServer(machinery_fault=fault) as server:
        receipt = verify_run.run(
            ["pages"],
            base_url=server.base_url,
            pages_specs=[machinery_spec],
            pages_budgets=budgets,
        )

    assert receipt["ok"] is False
    area = receipt["areas"][0]
    counts = area["counts"]
    assert counts["expected"] == len(machinery_spec.facts)
    assert counts["expected"] == counts["checked"] + counts["unobserved"]
    if expect_unobserved:
        assert counts["unobserved"] >= 1
    else:
        assert counts["failed"] >= 1
    matching = [
        item
        for item in area["checks"]
        if item["application"] == "machinery"
        and item["page"] == "/machinery"
        and item["row"] == expected_row
        and item["fact"] == expected_fact
    ]
    assert len(matching) == 1
    assert matching[0]["ok"] is False
    assert matching[0]["reason_code"] == expected_reason
    assert matching[0]["outcome"] == ("unobserved" if expect_unobserved else "failed")


@pytest.mark.usefixtures("chrome_loaded")
def test_pages_detects_unexpected_404_and_source_fixture_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: an unexpected 404 or a server payload diverging from its source fixture passes."""
    monkeypatch.setattr(verify_run, "joined_contracts", lambda: (["/machinery", "/"], [], True))
    specs, budgets, _policy = verify_pages.parse_manifest(_load_fixture_manifest())
    machinery_spec = specs[0]

    with _HomeFixtureServer(alerts_status=404) as server_404:
        res_404 = verify_run.run(
            ["pages"], base_url=server_404.base_url, pages_specs=[machinery_spec], pages_budgets=budgets
        )
    assert res_404["ok"] is False
    title_404 = next(c for c in res_404["areas"][0]["checks"] if c["row"] == "alert:HighLoad" and c["fact"] == "title")
    assert title_404["reason_code"] == "unexpected_404"
    assert title_404["status"] == 404

    drifted_alerts = {
        "status": "ok",
        "meta": {"age_s": 60, "stale_after_s": 60, "stale": False},
        "alerts": [
            {"alertname": "HighLoad", "title": "Drifted live title", "severity": "critical"},
            {"alertname": "DiskWarn", "title": "Disk nearing limit", "severity": "warning"},
        ],
    }
    with _HomeFixtureServer(alerts_payload=drifted_alerts) as server_drift:
        res_drift = verify_run.run(
            ["pages"], base_url=server_drift.base_url, pages_specs=[machinery_spec], pages_budgets=budgets
        )
    assert res_drift["ok"] is False
    title_drift = next(
        c for c in res_drift["areas"][0]["checks"] if c["row"] == "alert:HighLoad" and c["fact"] == "title"
    )
    assert title_drift["reason_code"] == "source_response_mismatch"

    # Over-threshold stale boundary (age_s=61 > stale_after_s=60): passing stale control vs stale-boundary fault.
    stale_alerts = {
        "status": "ok",
        "meta": {"age_s": 61, "stale_after_s": 60, "stale": False},
        "alerts": [
            {"alertname": "HighLoad", "title": "High CPU load", "severity": "critical"},
            {"alertname": "DiskWarn", "title": "Disk nearing limit", "severity": "warning"},
        ],
    }
    live_spec = verify_pages.PageFactSpec(
        application=machinery_spec.application,
        page=machinery_spec.page,
        template=machinery_spec.template,
        ready_selector=machinery_spec.ready_selector,
        facts=machinery_spec.facts,
        budgets=budgets,
    )
    with _HomeFixtureServer(alerts_payload=stale_alerts) as stale_ok_srv:
        stale_ok = verify_run.run(["pages"], base_url=stale_ok_srv.base_url, pages_specs=[live_spec], pages_budgets=budgets)
    assert stale_ok["ok"] is True

    with _HomeFixtureServer(machinery_fault="stale-boundary", alerts_payload=stale_alerts) as stale_bad_srv:
        stale_bad = verify_run.run(["pages"], base_url=stale_bad_srv.base_url, pages_specs=[live_spec], pages_budgets=budgets)
    assert stale_bad["ok"] is False
    stale_check = next(c for c in stale_bad["areas"][0]["checks"] if c["row"] == "alerts" and c["fact"] == "freshness")
    assert stale_check["reason_code"] == "stale_boundary"

    # Missing JSON pointer in a 200 response surfaces as an unobserved missing_source gap.
    missing_ptr_alerts = {"status": "ok", "meta": {"age_s": 10, "stale_after_s": 60, "stale": False}, "alerts": []}
    with _HomeFixtureServer(alerts_payload=missing_ptr_alerts) as missing_ptr_srv:
        missing_ptr = verify_run.run(
            ["pages"], base_url=missing_ptr_srv.base_url, pages_specs=[live_spec], pages_budgets=budgets
        )
    assert missing_ptr["ok"] is False
    assert missing_ptr["areas"][0]["counts"]["unobserved"] >= 1
    missing_title = next(
        c for c in missing_ptr["areas"][0]["checks"] if c["row"] == "alert:HighLoad" and c["fact"] == "title"
    )
    assert missing_title["reason_code"] == "missing_source"
    assert missing_title["outcome"] == "unobserved"


@pytest.mark.usefixtures("chrome_loaded")
def test_pages_detects_failed_refresh_and_stale_response_overwrite_vs_controls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: a failed refresh or an older response overwriting a newer one goes undetected."""
    monkeypatch.setattr(verify_run, "joined_contracts", lambda: (["/machinery"], [], False))
    manifest_doc = _load_fixture_manifest()
    base_spec = verify_pages.parse_manifest(manifest_doc)[0][0]
    budgets = verify_pages.PageBudgets(
        total_s=30.0, per_page_s=15.0, settle_s=2.0, max_redirects=2, max_response_bytes=1_048_576
    )

    # Paired refresh control (200) vs failed refresh (503).
    refresh_spec = verify_pages.PageFactSpec(
        application=base_spec.application,
        page=base_spec.page,
        template=base_spec.template,
        ready_selector=base_spec.ready_selector,
        facts=base_spec.facts,
        budgets=budgets,
        refresh=verify_pages.RefreshAction(
            click_selector="#refresh-retry",
            repeat_clicks=1,
            wait_endpoints=("/api/ops/v1/alerts",),
            ready_selector="body[data-alerts-done='2']",
        ),
    )
    with _HomeFixtureServer(refresh_alerts_status=200) as ok_srv:
        ok_res = verify_run.run(["pages"], base_url=ok_srv.base_url, pages_specs=[refresh_spec], pages_budgets=budgets)
    assert ok_res["ok"] is True

    with _HomeFixtureServer(refresh_alerts_status=503) as bad_srv:
        bad_res = verify_run.run(["pages"], base_url=bad_srv.base_url, pages_specs=[refresh_spec], pages_budgets=budgets)
    assert bad_res["ok"] is False
    bad_title = next(c for c in bad_res["areas"][0]["checks"] if c["row"] == "alert:HighLoad" and c["fact"] == "title")
    assert bad_title["reason_code"] == "failed_refresh"
    assert bad_title["status"] == 503

    # Missing refresh button, no-request refresh click, and initial mismatch healed by refresh all fail.
    missing_btn_spec = verify_pages.PageFactSpec(
        application=base_spec.application,
        page=base_spec.page,
        template=base_spec.template,
        ready_selector=base_spec.ready_selector,
        facts=base_spec.facts,
        budgets=budgets,
        refresh=verify_pages.RefreshAction(click_selector="#does-not-exist", repeat_clicks=1, wait_endpoints=("/api/ops/v1/alerts",)),
    )
    with _HomeFixtureServer() as srv_nobtn:
        nobtn_res = verify_run.run(["pages"], base_url=srv_nobtn.base_url, pages_specs=[missing_btn_spec], pages_budgets=budgets)
    assert nobtn_res["ok"] is False
    assert next(c for c in nobtn_res["areas"][0]["checks"] if c["row"] == "alert:HighLoad" and c["fact"] == "title")["reason_code"] == "failed_refresh"

    with _HomeFixtureServer(machinery_fault="no-refresh-fetch") as srv_nofetch:
        nofetch_res = verify_run.run(["pages"], base_url=srv_nofetch.base_url, pages_specs=[refresh_spec], pages_budgets=budgets)
    assert nofetch_res["ok"] is False
    assert next(c for c in nofetch_res["areas"][0]["checks"] if c["row"] == "alert:HighLoad" and c["fact"] == "title")["reason_code"] == "failed_refresh"

    with _HomeFixtureServer(machinery_fault="initial-mismatch-healed-on-refresh") as srv_healed:
        healed_res = verify_run.run(["pages"], base_url=srv_healed.base_url, pages_specs=[refresh_spec], pages_budgets=budgets)
    assert healed_res["ok"] is False
    assert next(c for c in healed_res["areas"][0]["checks"] if c["row"] == "alert:HighLoad" and c["fact"] == "title")["reason_code"] == "value_mismatch"

    # Page-scope refresh failure: refresh wait_endpoints disjoint from fact sources still fails when button is missing.
    disjoint_refresh_spec = verify_pages.PageFactSpec(
        application=base_spec.application,
        page=base_spec.page,
        template=base_spec.template,
        ready_selector=base_spec.ready_selector,
        facts=base_spec.facts,
        budgets=budgets,
        refresh=verify_pages.RefreshAction(click_selector="#does-not-exist", repeat_clicks=1, wait_endpoints=("/api/ops/v1/ack",)),
    )
    with _HomeFixtureServer() as srv_disjoint:
        disjoint_res = verify_run.run(["pages"], base_url=srv_disjoint.base_url, pages_specs=[disjoint_refresh_spec], pages_budgets=budgets)
    assert disjoint_res["ok"] is False
    assert any(c["fact"] == "_refresh" and c["reason_code"] == "failed_refresh" for c in disjoint_res["areas"][0]["checks"])

    # Refresh timeout after initial observation preserves completed initial fact failures deterministically (no wall-clock race).
    manifest_doc = _load_fixture_manifest()
    fixtures = manifest_doc["pages"][0]["source_fixtures"]
    assert isinstance(fixtures, dict)
    alerts_json = json.dumps(fixtures["/api/ops/v1/alerts"])
    subs_json = json.dumps(fixtures["/api/runtime/subscriptions"])

    class _ScriptedRefreshTimeoutAdapter(verify_pages.ChromeCdpAdapter):
        def __init__(self, *, deadline: float, base_url: str) -> None:
            super().__init__(deadline=deadline, base_url=base_url)
            self._phase = "initial"

        def __enter__(self) -> _ScriptedRefreshTimeoutAdapter:
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def _send_async(self, method: str, params: object, session_id: str | None, *, deadline: float) -> int | None:
            return None

        def _pump_once(self, *, deadline: float, on_event: object) -> bool:
            if self._phase == "refresh":
                raise TimeoutError("scripted refresh deadline expired")
            return False

        def _send(
            self,
            method: str,
            params: object = None,
            *,
            session_id: str | None = None,
            deadline: float,
            on_event: object = None,
        ) -> dict[str, object]:
            if method == "Target.createTarget":
                return {"targetId": "target-1"}
            if method == "Target.attachToTarget":
                return {"sessionId": "session-1"}
            if method == "Page.navigate" and callable(on_event):
                sid = session_id or "session-1"
                for req_id, url, mime, req_type in (
                    ("doc-1", "http://127.0.0.1:8765/machinery", "text/html", "Document"),
                    ("req-alerts", "http://127.0.0.1:8765/api/ops/v1/alerts", "application/json", "Fetch"),
                    ("req-subs", "http://127.0.0.1:8765/api/runtime/subscriptions", "application/json", "Fetch"),
                ):
                    on_event({"sessionId": sid, "method": "Network.requestWillBeSent", "params": {"requestId": req_id, "type": req_type, "request": {"url": url}}})
                    on_event({"sessionId": sid, "method": "Network.responseReceived", "params": {"requestId": req_id, "type": req_type, "response": {"url": url, "status": 200, "headers": {"content-type": mime}}}})
                    on_event({"sessionId": sid, "method": "Network.loadingFinished", "params": {"requestId": req_id}})
                on_event({"sessionId": sid, "method": "Page.loadEventFired", "params": {}})
                return {}
            if method == "Network.getResponseBody":
                req_id = params.get("requestId") if isinstance(params, dict) else ""
                if req_id == "req-alerts":
                    return {"body": alerts_json, "base64Encoded": False}
                if req_id == "req-subs":
                    return {"body": subs_json, "base64Encoded": False}
                return {"body": "", "base64Encoded": False}
            if method == "Runtime.evaluate":
                expr = str(params.get("expression", "")) if isinstance(params, dict) else ""
                if "el.click()" in expr:
                    self._phase = "refresh"
                    return {"result": {"value": True}}
                if "document.querySelector(" in expr:
                    return {"result": {"value": True}}
                if "measureVisibility" in expr:
                    cells = []
                    for fact in refresh_spec.facts:
                        text = "Wrong row text" if (fact.row == "alert:HighLoad" and fact.fact == "title") else {
                            ("alert:HighLoad", "severity"): "Critical",
                            ("pool:claude-a", "weekly_left"): "42%",
                            ("pool:claude-a", "blocked_count"): "0",
                            ("alerts", "freshness"): "fresh",
                        }.get((fact.row, fact.fact), "")
                        cells.append({"row_count": 1, "cell_count": 1, "visible": True, "visibility_unknown": False, "text": text, "dataset": {}})
                    return {"result": {"value": cells}}
                return {"result": {"value": True}}
            return {}

    with monkeypatch.context() as mp:
        mp.setattr(verify_pages, "ChromeCdpAdapter", _ScriptedRefreshTimeoutAdapter)
        stall_res = verify_run.run(
            ["pages"], base_url="http://127.0.0.1:8765", pages_specs=[refresh_spec], pages_budgets=budgets
        )
    assert stall_res["ok"] is False
    assert next(c for c in stall_res["areas"][0]["checks"] if c["row"] == "alert:HighLoad" and c["fact"] == "title")["reason_code"] == "value_mismatch"
    assert any(c["reason_code"] == "failed_refresh" for c in stall_res["areas"][0]["checks"])

    # Paired overlapping-refresh control (guarded page passes) vs buggy page (old response overwrites newer).
    overlap_spec = verify_pages.PageFactSpec(
        application=base_spec.application,
        page=base_spec.page,
        template=base_spec.template,
        ready_selector=base_spec.ready_selector,
        facts=base_spec.facts,
        budgets=budgets,
        refresh=verify_pages.RefreshAction(
            click_selector="#refresh-retry",
            repeat_clicks=2,
            wait_endpoints=("/api/ops/v1/alerts",),
            ready_selector="body[data-alerts-done='3']",
        ),
    )
    old_doc = {
        "status": "ok",
        "meta": {"age_s": 10, "stale_after_s": 60, "stale": False},
        "alerts": [
            {"alertname": "HighLoad", "title": "Older response title", "severity": "critical"},
            {"alertname": "DiskWarn", "title": "Disk nearing limit", "severity": "warning"},
        ],
    }
    new_doc = {
        "status": "ok",
        "meta": {"age_s": 5, "stale_after_s": 60, "stale": False},
        "alerts": [
            {"alertname": "HighLoad", "title": "Newer response title", "severity": "critical"},
            {"alertname": "DiskWarn", "title": "Disk nearing limit", "severity": "warning"},
        ],
    }
    with _HomeFixtureServer(overlap_payloads=(old_doc, new_doc)) as guarded_srv:
        guarded_res = verify_run.run(
            ["pages"], base_url=guarded_srv.base_url, pages_specs=[overlap_spec], pages_budgets=budgets
        )
    assert guarded_res["ok"] is True

    with _HomeFixtureServer(machinery_fault="stale-overwrite", overlap_payloads=(old_doc, new_doc)) as buggy_srv:
        buggy_res = verify_run.run(
            ["pages"], base_url=buggy_srv.base_url, pages_specs=[overlap_spec], pages_budgets=budgets
        )
    assert buggy_res["ok"] is False
    overwrite_check = next(
        c for c in buggy_res["areas"][0]["checks"] if c["row"] == "alert:HighLoad" and c["fact"] == "title"
    )
    assert overwrite_check["reason_code"] == "stale_response_overwrite"


@pytest.mark.usefixtures("chrome_loaded")
def test_pages_enforces_loopback_redirects_and_redirect_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: browser follows a non-loopback redirect or unbounded redirect loop."""
    monkeypatch.setattr(verify_run, "joined_contracts", lambda: (["/machinery", "/old-home", "/loop"], [], False))
    base_spec = verify_pages.parse_manifest(_load_fixture_manifest())[0][0]
    budgets = verify_pages.PageBudgets(
        total_s=30.0, per_page_s=15.0, settle_s=2.0, max_redirects=2, max_response_bytes=1_048_576
    )

    # Loopback redirect /old-home -> /machinery succeeds.
    loopback_spec = verify_pages.PageFactSpec(
        application=base_spec.application,
        page="/old-home",
        template=base_spec.template,
        ready_selector=base_spec.ready_selector,
        facts=base_spec.facts,
        budgets=budgets,
        source_fixtures=base_spec.source_fixtures,
    )
    with _HomeFixtureServer(redirect_map={"/old-home": "/machinery"}) as ok_redir:
        ok_res = verify_run.run(
            ["pages"], base_url=ok_redir.base_url, pages_specs=[loopback_spec], pages_budgets=budgets
        )
    assert ok_res["ok"] is True

    # Non-loopback redirect is blocked before leaving loopback.
    with _HomeFixtureServer(redirect_map={"/machinery": "http://example.invalid/hijack"}) as bad_redir:
        bad_res = verify_run.run(
            ["pages"], base_url=bad_redir.base_url, pages_specs=[base_spec], pages_budgets=budgets
        )
    assert bad_res["ok"] is False
    nav_check = next(c for c in bad_res["areas"][0]["checks"] if c["fact"] == "_navigation")
    assert nav_check["reason_code"] == "non_loopback_redirect"
    assert bad_res["areas"][0]["counts"]["unobserved"] == len(base_spec.facts)

    # Loopback redirect exceeding max_redirects is blocked.
    loop_spec = verify_pages.PageFactSpec(
        application=base_spec.application,
        page="/loop",
        template=base_spec.template,
        ready_selector=base_spec.ready_selector,
        facts=base_spec.facts,
        budgets=budgets,
    )
    with _HomeFixtureServer(redirect_map={"/loop": "/loop"}) as loop_srv:
        loop_res = verify_run.run(
            ["pages"], base_url=loop_srv.base_url, pages_specs=[loop_spec], pages_budgets=budgets
        )
    assert loop_res["ok"] is False
    loop_nav = next(c for c in loop_res["areas"][0]["checks"] if c["fact"] == "_navigation")
    assert loop_nav["reason_code"] == "redirect_limit_exceeded"

    # Non-loopback or credential-bearing base URL fails closed immediately without echoing userinfo.
    cred_marker = "userinfo-marker-xyz"
    auth_url = "".join(("http", "://", "alice", ":", cred_marker, "@", "127.0.0.1:8765"))
    remote_res = verify_run.run(
        ["pages"], base_url=auth_url, pages_specs=[base_spec], pages_budgets=budgets
    )
    assert remote_res["ok"] is False
    assert remote_res["areas"][0]["checks"][0]["reason_code"] == "non_loopback_navigation"
    assert remote_res["areas"][0]["base_url"] is None
    assert cred_marker not in json.dumps(remote_res)

    # Malformed nonnumeric loopback port produces a typed JSON failure receipt rather than ValueError.
    bad_port_res = verify_run.run(
        ["pages"], base_url="http://127.0.0.1:notaport", pages_specs=[base_spec], pages_budgets=budgets
    )
    assert bad_port_res["ok"] is False
    assert bad_port_res["areas"][0]["checks"][0]["reason_code"] == "non_loopback_navigation"
    assert bad_port_res["areas"][0]["base_url"] is None

    # Child WebWorker target trying to leave loopback is blocked by browser-wide egress + Target.setAutoAttach.
    with _HomeFixtureServer(machinery_fault="worker-egress") as worker_srv:
        worker_res = verify_run.run(
            ["pages"], base_url=worker_srv.base_url, pages_specs=[base_spec], pages_budgets=budgets
        )
    assert worker_res["ok"] is False
    worker_nav = next(c for c in worker_res["areas"][0]["checks"] if c["fact"] == "_navigation")
    assert worker_nav["reason_code"] == "non_loopback_navigation"

    # Nested child target (worker inside worker) respects max_redirects via recursive Target.setAutoAttach + Fetch.enable.
    with _HomeFixtureServer(machinery_fault="nested-worker-redirect", redirect_map={"/nested-loop": "/nested-loop"}) as nested_srv:
        nested_res = verify_run.run(
            ["pages"], base_url=nested_srv.base_url, pages_specs=[base_spec], pages_budgets=budgets
        )
    assert nested_res["ok"] is False
    nested_nav = next(c for c in nested_res["areas"][0]["checks"] if c["fact"] == "_navigation")
    assert nested_nav["reason_code"] == "redirect_limit_exceeded"


@pytest.mark.usefixtures("chrome_loaded")
def test_pages_contract_failures_and_full_coverage_activation_interface(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Defect class: missing product, unregistered template, unmapped enum, missing budget, or uncovered page passes."""
    manifest_doc = _load_fixture_manifest()
    specs, budgets, _policy = verify_pages.parse_manifest(manifest_doc)
    machinery_spec, product_spec = specs

    # 1. Expected product absent surfaces as an unobserved gap.
    monkeypatch.setattr(verify_run, "joined_contracts", lambda: (["/machinery"], [], False))
    with _HomeFixtureServer() as srv:
        absent = verify_run.run(
            ["pages"],
            base_url=srv.base_url,
            pages_specs=[machinery_spec],
            pages_budgets=budgets,
            pages_policy=verify_pages.CoveragePolicy(
                mode="opt_in", expect_product=True, expected_product_application="learn-ukrainian", expected_product_pages=("/",)
            ),
        )
    assert absent["ok"] is False
    assert absent["areas"][0]["counts"]["unobserved"] == 1
    assert any(c["reason_code"] == "expected_product_absent" and c["page"] == "/" for c in absent["areas"][0]["checks"])

    # 2. Unregistered template fails closed.
    bad_tpl_spec = verify_pages.PageFactSpec(
        application="machinery",
        page="/machinery",
        template="nonexistent_template",
        ready_selector="body",
        facts=machinery_spec.facts,
        budgets=budgets,
    )
    bad_tpl = verify_run.run(
        ["pages"], base_url="http://127.0.0.1:8765", pages_specs=[bad_tpl_spec], pages_budgets=budgets
    )
    assert bad_tpl["ok"] is False
    assert bad_tpl["areas"][0]["checks"][0]["reason_code"] == "unregistered_template"

    # 3. Unmapped enum fails closed.
    unmapped_alerts = {
        "status": "ok",
        "meta": {"age_s": 10, "stale_after_s": 60, "stale": False},
        "alerts": [
            {"alertname": "HighLoad", "title": "High CPU load", "severity": "mystery_tier"},
            {"alertname": "DiskWarn", "title": "Disk nearing limit", "severity": "warning"},
        ],
    }
    enum_spec = verify_pages.PageFactSpec(
        application=machinery_spec.application,
        page=machinery_spec.page,
        template=machinery_spec.template,
        ready_selector=machinery_spec.ready_selector,
        facts=machinery_spec.facts,
        budgets=budgets,
    )
    with _HomeFixtureServer(alerts_payload=unmapped_alerts) as srv_enum:
        res_enum = verify_run.run(
            ["pages"], base_url=srv_enum.base_url, pages_specs=[enum_spec], pages_budgets=budgets
        )
    assert res_enum["ok"] is False
    sev_check = next(c for c in res_enum["areas"][0]["checks"] if c["row"] == "alert:HighLoad" and c["fact"] == "severity")
    assert sev_check["reason_code"] == "unmapped_enum"

    # 4. Missing budget in manifest or spec fails closed.
    no_budget_doc = {k: v for k, v in manifest_doc.items() if k != "budgets"}
    no_budget_path = tmp_path / "missing-budget.json"
    no_budget_path.write_text(json.dumps(no_budget_doc), encoding="utf-8")
    res_no_budget = verify_run.run(["pages"], base_url="http://127.0.0.1:8765", pages_manifest=no_budget_path)
    assert res_no_budget["ok"] is False
    assert res_no_budget["areas"][0]["checks"][0]["reason_code"] == "missing_budget"
    assert res_no_budget["areas"][0]["counts"]["unobserved"] == 1

    # 5. Published full-inventory coverage activation interface surfaces uncovered joined_contracts pages.
    monkeypatch.setattr(verify_run, "joined_contracts", lambda: (["/machinery", "/", "/fleet"], [], True))
    with _HomeFixtureServer() as srv_cov:
        cov_gap = verify_run.run(
            ["pages"],
            base_url=srv_cov.base_url,
            pages_specs=[machinery_spec, product_spec],
            pages_budgets=budgets,
            pages_policy=verify_pages.CoveragePolicy(mode="enforce_full_inventory", expect_product=True),
        )
        cov_exempt = verify_run.run(
            ["pages"],
            base_url=srv_cov.base_url,
            pages_specs=[machinery_spec, product_spec],
            pages_budgets=budgets,
            pages_policy=verify_pages.CoveragePolicy(
                mode="enforce_full_inventory",
                expect_product=True,
                exempt_pages={"/fleet": "covered in Monitor slice"},
            ),
        )
    assert cov_gap["ok"] is False
    assert cov_gap["areas"][0]["coverage_mode"] == "enforce_full_inventory"
    assert cov_gap["areas"][0]["counts"]["unobserved"] == 1
    assert any(c["reason_code"] == "uncovered_contract_page" and c["page"] == "/fleet" for c in cov_gap["areas"][0]["checks"])
    assert cov_exempt["ok"] is True

    # 6. Mixed matching + unmatched --page selection reports every missing requested page as an unobserved gap.
    with _HomeFixtureServer() as srv_sel:
        sel_res = verify_run.run(
            ["pages"],
            base_url=srv_sel.base_url,
            pages_specs=[machinery_spec],
            pages_budgets=budgets,
            pages_selected=["/machinery", "/nonexistent-page"],
        )
    assert sel_res["ok"] is False
    assert sel_res["areas"][0]["counts"]["unobserved"] == 1
    assert any(
        c["page"] == "/nonexistent-page" and c["reason_code"] == "missing_source" and c["outcome"] == "unobserved"
        for c in sel_res["areas"][0]["checks"]
    )

    # 7. CLI budget overrides take precedence over manifest per-page budgets and bound browser startup.
    tiny_budget_res = verify_run.run(
        ["pages"],
        base_url="http://127.0.0.1:8765",
        pages_specs=[machinery_spec],
        pages_budgets=budgets,
        page_budget_s=0.001,
        pages_total_budget_s=0.001,
    )
    assert tiny_budget_res["ok"] is False
    assert tiny_budget_res["areas"][0]["budgets"]["per_page_s"] == 0.001
    assert tiny_budget_res["areas"][0]["budgets"]["total_s"] == 0.001
    assert any(
        c["reason_code"] in ("budget_exceeded", "browser_startup_timeout", "page_timeout")
        for c in tiny_budget_res["areas"][0]["checks"]
    )

    # 8. Malformed JSON booleans ("false" string), out-of-float-range integers, and over-digit JSON fail closed.
    bad_bool_doc = json.loads(json.dumps(manifest_doc))
    bad_bool_doc["coverage"]["expect_product"] = "false"
    bad_bool_path = tmp_path / "bad-bool.json"
    bad_bool_path.write_text(json.dumps(bad_bool_doc), encoding="utf-8")
    res_bad_bool = verify_run.run(["pages"], base_url="http://127.0.0.1:8765", pages_manifest=bad_bool_path)
    assert res_bad_bool["ok"] is False
    assert res_bad_bool["areas"][0]["checks"][0]["reason_code"] == "invalid_manifest"

    huge_budget_path = tmp_path / "huge-budget.json"
    huge_doc = json.loads(json.dumps(manifest_doc))
    huge_doc["budgets"]["per_page_s"] = 10**400
    huge_budget_path.write_text(json.dumps(huge_doc), encoding="utf-8")
    res_huge = verify_run.run(["pages"], base_url="http://127.0.0.1:8765", pages_manifest=huge_budget_path)
    assert res_huge["ok"] is False
    assert res_huge["areas"][0]["checks"][0]["reason_code"] == "invalid_budget"

    huge_digits_path = tmp_path / "huge-digits.json"
    huge_digits_path.write_text('{"schema_version":"verify-pages-manifest.v1","x":' + ("9" * 5000) + "}", encoding="utf-8")
    res_digits = verify_run.run(["pages"], base_url="http://127.0.0.1:8765", pages_manifest=huge_digits_path)
    assert res_digits["ok"] is False
    assert res_digits["areas"][0]["checks"][0]["reason_code"] == "invalid_manifest"

    # 9. Oversized finite durations outside select() timeout range fail closed in both manifest/API and CLI validators.
    oversized_res = verify_run.run(
        ["pages"],
        base_url="http://127.0.0.1:8765",
        pages_specs=[machinery_spec],
        pages_budgets=verify_pages.PageBudgets(total_s=1e30, per_page_s=1e30, settle_s=3.0),
    )
    assert oversized_res["ok"] is False
    assert oversized_res["areas"][0]["checks"][0]["reason_code"] == "invalid_budget"
    with pytest.raises(SystemExit) as cli_exc:
        verify_run.main(["--area", "pages", "--page-budget-seconds", "1e30"])
    assert cli_exc.value.code == 2


def test_pages_refresh_fallback_honors_per_fact_expected_status() -> None:
    """Defect class: page-level refresh fallback rejects valid non-200 per-fact expected_status responses."""
    base_spec = verify_pages.parse_manifest(_load_fixture_manifest())[0][0]
    title_fact = next(f for f in base_spec.facts if f.row == "alert:HighLoad" and f.fact == "title")
    fact_201 = dataclasses.replace(title_fact, expected_status=201)
    spec_201 = verify_pages.PageFactSpec(
        application=base_spec.application,
        page=base_spec.page,
        template=base_spec.template,
        ready_selector=base_spec.ready_selector,
        facts=(fact_201,),
        budgets=base_spec.budgets,
        refresh=verify_pages.RefreshAction(
            click_selector="#refresh-btn",
            repeat_clicks=1,
            wait_endpoints=(title_fact.source_endpoint,),
        ),
    )
    body = json.dumps({"alerts": [{"alertname": "HighLoad", "title": "CPU load high", "severity": "critical"}]})
    cell = verify_pages.DomCellObservation(row_count=1, cell_count=1, visible=True, text="CPU load high", dataset={})

    obs_ok = verify_pages.ObservedPage(
        page="/machinery",
        final_url="http://127.0.0.1:8765/machinery",
        document_status=200,
        elapsed_s=0.1,
        responses=(
            verify_pages.ObservedResponse("r1", "http://127.0.0.1:8765/api/ops/v1/alerts", "/api/ops/v1/alerts", 201, {}, body, 1, 1, phase="initial"),
            verify_pages.ObservedResponse("r2", "http://127.0.0.1:8765/api/ops/v1/alerts", "/api/ops/v1/alerts", 201, {}, body, 2, 2, phase="refresh"),
        ),
        initial_cells=(cell,),
        refresh_cells=(cell,),
        initial_settled=True,
        refresh_clicked=True,
        refresh_settled=True,
    )
    checks_ok = verify_pages.evaluate_page(spec_201, obs_ok)
    assert all(c["ok"] is True for c in checks_ok)
    assert not any(c["fact"] == "_refresh" for c in checks_ok)

    obs_bad = verify_pages.ObservedPage(
        page="/machinery",
        final_url="http://127.0.0.1:8765/machinery",
        document_status=200,
        elapsed_s=0.1,
        responses=(
            verify_pages.ObservedResponse("r1", "http://127.0.0.1:8765/api/ops/v1/alerts", "/api/ops/v1/alerts", 201, {}, body, 1, 1, phase="initial"),
            verify_pages.ObservedResponse("r2", "http://127.0.0.1:8765/api/ops/v1/alerts", "/api/ops/v1/alerts", 200, {}, body, 2, 2, phase="refresh"),
        ),
        initial_cells=(cell,),
        refresh_cells=(cell,),
        initial_settled=True,
        refresh_clicked=True,
        refresh_settled=True,
    )
    checks_bad = verify_pages.evaluate_page(spec_201, obs_bad)
    assert any(c["reason_code"] == "failed_refresh" and c["status"] == 200 for c in checks_bad)

    # Wait-only endpoint without explicit expected_statuses keeps HTTP 200 default.
    wait_only_spec = verify_pages.PageFactSpec(
        application=base_spec.application,
        page=base_spec.page,
        template=base_spec.template,
        ready_selector=base_spec.ready_selector,
        facts=(fact_201,),
        budgets=base_spec.budgets,
        refresh=verify_pages.RefreshAction(
            click_selector="#refresh-btn",
            repeat_clicks=1,
            wait_endpoints=("/api/ops/v1/ack",),
        ),
    )
    obs_wait_200 = verify_pages.ObservedPage(
        page="/machinery",
        final_url="http://127.0.0.1:8765/machinery",
        document_status=200,
        elapsed_s=0.1,
        responses=(
            verify_pages.ObservedResponse("r1", "http://127.0.0.1:8765/api/ops/v1/alerts", "/api/ops/v1/alerts", 201, {}, body, 1, 1, phase="initial"),
            verify_pages.ObservedResponse("r2", "http://127.0.0.1:8765/api/ops/v1/ack", "/api/ops/v1/ack", 200, {}, '{"acked":true}', 2, 2, phase="refresh"),
        ),
        initial_cells=(cell,),
        refresh_cells=(cell,),
        initial_settled=True,
        refresh_clicked=True,
        refresh_settled=True,
    )
    assert all(c["ok"] is True for c in verify_pages.evaluate_page(wait_only_spec, obs_wait_200))

    obs_wait_201 = verify_pages.ObservedPage(
        page="/machinery",
        final_url="http://127.0.0.1:8765/machinery",
        document_status=200,
        elapsed_s=0.1,
        responses=(
            verify_pages.ObservedResponse("r1", "http://127.0.0.1:8765/api/ops/v1/alerts", "/api/ops/v1/alerts", 201, {}, body, 1, 1, phase="initial"),
            verify_pages.ObservedResponse("r2", "http://127.0.0.1:8765/api/ops/v1/ack", "/api/ops/v1/ack", 201, {}, '{"acked":true}', 2, 2, phase="refresh"),
        ),
        initial_cells=(cell,),
        refresh_cells=(cell,),
        initial_settled=True,
        refresh_clicked=True,
        refresh_settled=True,
    )
    assert any(
        c["fact"] == "_refresh" and c["reason_code"] == "failed_refresh" and c["status"] == 201
        for c in verify_pages.evaluate_page(wait_only_spec, obs_wait_201)
    )


def test_pages_path_only_status_override_does_not_replace_query_specific_fact() -> None:
    """Defect class: a path-only expected_statuses override replaces a query-specific fact expected_status."""
    base_spec = verify_pages.parse_manifest(_load_fixture_manifest())[0][0]
    title_fact = next(f for f in base_spec.facts if f.row == "alert:HighLoad" and f.fact == "title")
    query_fact = dataclasses.replace(
        title_fact,
        source_endpoint="/api/ops/v1/alerts?view=draft",
        expected_status=201,
    )
    spec_path_override = verify_pages.PageFactSpec(
        application=base_spec.application,
        page=base_spec.page,
        template=base_spec.template,
        ready_selector=base_spec.ready_selector,
        facts=(query_fact,),
        budgets=base_spec.budgets,
        expected_statuses={"/api/ops/v1/alerts": 200},
        refresh=verify_pages.RefreshAction(
            click_selector="#refresh-btn",
            repeat_clicks=1,
            wait_endpoints=("/api/ops/v1/alerts",),
        ),
    )
    body = json.dumps({"alerts": [{"alertname": "HighLoad", "title": "CPU load high", "severity": "critical"}]})
    cell = verify_pages.DomCellObservation(row_count=1, cell_count=1, visible=True, text="CPU load high", dataset={})

    # Query-specific fact expecting 201 passes even when page expected_statuses overrides bare path to 200.
    obs_201 = verify_pages.ObservedPage(
        page="/machinery",
        final_url="http://127.0.0.1:8765/machinery",
        document_status=200,
        elapsed_s=0.1,
        responses=(
            verify_pages.ObservedResponse("r1", "http://127.0.0.1:8765/api/ops/v1/alerts?view=draft", "/api/ops/v1/alerts", 201, {}, body, 1, 1, phase="initial"),
            verify_pages.ObservedResponse("r2", "http://127.0.0.1:8765/api/ops/v1/alerts?view=draft", "/api/ops/v1/alerts", 201, {}, body, 2, 2, phase="refresh"),
        ),
        initial_cells=(cell,),
        refresh_cells=(cell,),
        initial_settled=True,
        refresh_clicked=True,
        refresh_settled=True,
    )
    checks_201 = verify_pages.evaluate_page(spec_path_override, obs_201)
    assert all(c["ok"] is True for c in checks_201)
    assert not any(c["fact"] == "_refresh" for c in checks_201)

    # Returning the bare-path override status (200) for the query-specific fact fails refresh.
    obs_200 = verify_pages.ObservedPage(
        page="/machinery",
        final_url="http://127.0.0.1:8765/machinery",
        document_status=200,
        elapsed_s=0.1,
        responses=(
            verify_pages.ObservedResponse("r1", "http://127.0.0.1:8765/api/ops/v1/alerts?view=draft", "/api/ops/v1/alerts", 201, {}, body, 1, 1, phase="initial"),
            verify_pages.ObservedResponse("r2", "http://127.0.0.1:8765/api/ops/v1/alerts?view=draft", "/api/ops/v1/alerts", 200, {}, body, 2, 2, phase="refresh"),
        ),
        initial_cells=(cell,),
        refresh_cells=(cell,),
        initial_settled=True,
        refresh_clicked=True,
        refresh_settled=True,
    )
    checks_200 = verify_pages.evaluate_page(spec_path_override, obs_200)
    assert any(c["reason_code"] == "failed_refresh" and c["status"] == 200 for c in checks_200)

    # Another query on the same path without a matching fact still honors the path-only override (200) rather than bleeding 201.
    obs_sibling_200 = verify_pages.ObservedPage(
        page="/machinery",
        final_url="http://127.0.0.1:8765/machinery",
        document_status=200,
        elapsed_s=0.1,
        responses=(
            verify_pages.ObservedResponse("r1", "http://127.0.0.1:8765/api/ops/v1/alerts?view=draft", "/api/ops/v1/alerts", 201, {}, body, 1, 1, phase="initial"),
            verify_pages.ObservedResponse("r2", "http://127.0.0.1:8765/api/ops/v1/alerts?view=draft", "/api/ops/v1/alerts", 201, {}, body, 2, 2, phase="refresh"),
            verify_pages.ObservedResponse("r3", "http://127.0.0.1:8765/api/ops/v1/alerts?view=live", "/api/ops/v1/alerts", 200, {}, body, 3, 3, phase="refresh"),
        ),
        initial_cells=(cell,),
        refresh_cells=(cell,),
        initial_settled=True,
        refresh_clicked=True,
        refresh_settled=True,
    )
    assert all(c["ok"] is True for c in verify_pages.evaluate_page(spec_path_override, obs_sibling_200))

    obs_sibling_201 = verify_pages.ObservedPage(
        page="/machinery",
        final_url="http://127.0.0.1:8765/machinery",
        document_status=200,
        elapsed_s=0.1,
        responses=(
            verify_pages.ObservedResponse("r1", "http://127.0.0.1:8765/api/ops/v1/alerts?view=draft", "/api/ops/v1/alerts", 201, {}, body, 1, 1, phase="initial"),
            verify_pages.ObservedResponse("r2", "http://127.0.0.1:8765/api/ops/v1/alerts?view=draft", "/api/ops/v1/alerts", 201, {}, body, 2, 2, phase="refresh"),
            verify_pages.ObservedResponse("r3", "http://127.0.0.1:8765/api/ops/v1/alerts?view=live", "/api/ops/v1/alerts", 201, {}, body, 3, 3, phase="refresh"),
        ),
        initial_cells=(cell,),
        refresh_cells=(cell,),
        initial_settled=True,
        refresh_clicked=True,
        refresh_settled=True,
    )
    assert any(
        c["fact"] == "_refresh" and c["reason_code"] == "failed_refresh" and c["status"] == 201
        for c in verify_pages.evaluate_page(spec_path_override, obs_sibling_201)
    )

    # Exact query-specific override in expected_statuses still overrides the query-specific fact.
    spec_exact_override = dataclasses.replace(spec_path_override, expected_statuses={"/api/ops/v1/alerts?view=draft": 202})
    obs_202 = verify_pages.ObservedPage(
        page="/machinery",
        final_url="http://127.0.0.1:8765/machinery",
        document_status=200,
        elapsed_s=0.1,
        responses=(
            verify_pages.ObservedResponse("r1", "http://127.0.0.1:8765/api/ops/v1/alerts?view=draft", "/api/ops/v1/alerts", 202, {}, body, 1, 1, phase="initial"),
            verify_pages.ObservedResponse("r2", "http://127.0.0.1:8765/api/ops/v1/alerts?view=draft", "/api/ops/v1/alerts", 202, {}, body, 2, 2, phase="refresh"),
        ),
        initial_cells=(cell,),
        refresh_cells=(cell,),
        initial_settled=True,
        refresh_clicked=True,
        refresh_settled=True,
    )
    assert all(c["ok"] is True for c in verify_pages.evaluate_page(spec_exact_override, obs_202))
    assert any(c["reason_code"] == "unexpected_http_status" and c["status"] == 201 for c in verify_pages.evaluate_page(spec_exact_override, obs_201))

    # Path-only override does not replace a query-specific wait-only endpoint's default HTTP 200.
    spec_wait_query = verify_pages.PageFactSpec(
        application=base_spec.application,
        page=base_spec.page,
        template=base_spec.template,
        ready_selector=base_spec.ready_selector,
        facts=(query_fact,),
        budgets=base_spec.budgets,
        expected_statuses={"/api/ops/v1/ack": 204},
        refresh=verify_pages.RefreshAction(
            click_selector="#refresh-btn",
            repeat_clicks=1,
            wait_endpoints=("/api/ops/v1/ack?mode=fast",),
        ),
    )
    obs_wait_q200 = verify_pages.ObservedPage(
        page="/machinery",
        final_url="http://127.0.0.1:8765/machinery",
        document_status=200,
        elapsed_s=0.1,
        responses=(
            verify_pages.ObservedResponse("r1", "http://127.0.0.1:8765/api/ops/v1/alerts?view=draft", "/api/ops/v1/alerts", 201, {}, body, 1, 1, phase="initial"),
            verify_pages.ObservedResponse("r2", "http://127.0.0.1:8765/api/ops/v1/ack?mode=fast", "/api/ops/v1/ack", 200, {}, '{"acked":true}', 2, 2, phase="refresh"),
        ),
        initial_cells=(cell,),
        refresh_cells=(cell,),
        initial_settled=True,
        refresh_clicked=True,
        refresh_settled=True,
    )
    assert all(c["ok"] is True for c in verify_pages.evaluate_page(spec_wait_query, obs_wait_q200))
    obs_wait_q204 = dataclasses.replace(
        obs_wait_q200,
        responses=(
            obs_wait_q200.responses[0],
            verify_pages.ObservedResponse("r2", "http://127.0.0.1:8765/api/ops/v1/ack?mode=fast", "/api/ops/v1/ack", 204, {}, '{"acked":true}', 2, 2, phase="refresh"),
        ),
    )
    assert any(
        c["fact"] == "_refresh" and c["reason_code"] == "failed_refresh" and c["status"] == 204
        for c in verify_pages.evaluate_page(spec_wait_query, obs_wait_q204)
    )


def test_pages_query_specific_refresh_wait_and_ready_selector_through_adapter() -> None:
    """Defect class: query-qualified refresh wait_endpoints fail to settle in ChromeCdpAdapter or omit refreshed fact comparison, or refresh measures DOM before refresh.ready_selector appears."""
    base_spec = verify_pages.parse_manifest(_load_fixture_manifest())[0][0]
    title_fact = next(f for f in base_spec.facts if f.row == "alert:HighLoad" and f.fact == "title")
    query_fact = dataclasses.replace(title_fact, source_endpoint="/api/ops/v1/alerts?req=1", expected_status=200)
    bare_fact = dataclasses.replace(title_fact, row="alert:BareRef", source_endpoint="/api/ops/v1/alerts", expected_status=200)
    other_query_fact = dataclasses.replace(title_fact, row="alert:OtherQuery", source_endpoint="/api/ops/v1/alerts?view=other", expected_status=200)
    budgets = verify_pages.PageBudgets(total_s=10.0, per_page_s=5.0, settle_s=2.0, max_redirects=2, max_response_bytes=1_048_576)

    init_body = json.dumps({"alerts": [{"alertname": "HighLoad", "title": "Initial title", "severity": "critical"}]})
    other_body = json.dumps({"alerts": [{"alertname": "HighLoad", "title": "Other title", "severity": "critical"}]})
    ref_body = json.dumps({"alerts": [{"alertname": "HighLoad", "title": "Refreshed title", "severity": "critical"}]})

    spec = verify_pages.PageFactSpec(
        application=base_spec.application,
        page=base_spec.page,
        template=base_spec.template,
        ready_selector=base_spec.ready_selector,
        facts=(query_fact, bare_fact, other_query_fact),
        budgets=budgets,
        refresh=verify_pages.RefreshAction(
            click_selector="#refresh-retry",
            repeat_clicks=1,
            wait_endpoints=("/api/ops/v1/alerts?req=2",),
            ready_selector="body[data-alerts-done='2']",
        ),
    )

    class _ScriptedQueryRefreshAdapter(verify_pages.ChromeCdpAdapter):
        def __init__(self, *, emit_refreshed_dom: bool, delay_ready_turns: int = 1) -> None:
            super().__init__(deadline=time.monotonic() + budgets.total_s, base_url="http://127.0.0.1:8765")
            self._emit_refreshed_dom = emit_refreshed_dom
            self._delay_ready_turns = delay_ready_turns
            self._phase = "initial"
            self._refresh_ready_polls = 0
            self._emitted_refresh = False

        def _send_async(self, method: str, params: object, session_id: str | None, *, deadline: float) -> int | None:
            return None

        def _pump_once(self, *, deadline: float, on_event: object) -> bool:
            if self._phase == "refresh" and not self._emitted_refresh and callable(on_event):
                self._emitted_refresh = True
                url = "http://127.0.0.1:8765/api/ops/v1/alerts?req=2"
                on_event({"sessionId": "session-1", "method": "Network.requestWillBeSent", "params": {"requestId": "req-ref", "type": "Fetch", "request": {"url": url}}})
                on_event({"sessionId": "session-1", "method": "Network.responseReceived", "params": {"requestId": "req-ref", "type": "Fetch", "response": {"url": url, "status": 200, "headers": {"content-type": "application/json"}}}})
                on_event({"sessionId": "session-1", "method": "Network.loadingFinished", "params": {"requestId": "req-ref"}})
                return True
            return False

        def _send(
            self,
            method: str,
            params: object = None,
            *,
            session_id: str | None = None,
            deadline: float,
            on_event: object = None,
        ) -> dict[str, object]:
            if method == "Target.createTarget":
                return {"targetId": "target-1"}
            if method == "Target.attachToTarget":
                return {"sessionId": "session-1"}
            if method == "Page.navigate" and callable(on_event):
                for req_id, url, mime, req_type in (
                    ("doc-1", "http://127.0.0.1:8765/machinery", "text/html", "Document"),
                    ("req-1", "http://127.0.0.1:8765/api/ops/v1/alerts?req=1", "application/json", "Fetch"),
                    ("req-other", "http://127.0.0.1:8765/api/ops/v1/alerts?view=other", "application/json", "Fetch"),
                ):
                    on_event({"sessionId": "session-1", "method": "Network.requestWillBeSent", "params": {"requestId": req_id, "type": req_type, "request": {"url": url}}})
                    on_event({"sessionId": "session-1", "method": "Network.responseReceived", "params": {"requestId": req_id, "type": req_type, "response": {"url": url, "status": 200, "headers": {"content-type": mime}}}})
                    on_event({"sessionId": "session-1", "method": "Network.loadingFinished", "params": {"requestId": req_id}})
                on_event({"sessionId": "session-1", "method": "Page.loadEventFired", "params": {}})
                return {}
            if method == "Network.getResponseBody":
                req_id = params.get("requestId") if isinstance(params, dict) else ""
                bodies = {"req-1": init_body, "req-other": other_body, "req-ref": ref_body}
                return {"body": bodies.get(str(req_id), ""), "base64Encoded": False}
            if method == "Runtime.evaluate":
                expr = str(params.get("expression", "")) if isinstance(params, dict) else ""
                if "el.click()" in expr:
                    self._phase = "refresh"
                    return {"result": {"value": True}}
                if "data-alerts-done='2'" in expr:
                    self._refresh_ready_polls += 1
                    return {"result": {"value": self._refresh_ready_polls > self._delay_ready_turns}}
                if "document.querySelector(" in expr:
                    return {"result": {"value": True}}
                if "measureVisibility" in expr:
                    if self._phase == "initial":
                        texts = ("Initial title", "Other title", "Other title")
                    else:
                        # Only reflect refreshed DOM once refresh_ready_selector has been waited for.
                        ref_text = (
                            "Refreshed title"
                            if (self._emit_refreshed_dom and self._refresh_ready_polls > self._delay_ready_turns)
                            else "Stale unrefreshed title"
                        )
                        texts = ("Initial title", ref_text, "Other title")
                    return {
                        "result": {
                            "value": [
                                {"row_count": 1, "cell_count": 1, "visible": True, "visibility_unknown": False, "text": txt, "dataset": {}}
                                for txt in texts
                            ]
                        }
                    }
                return {"result": {"value": True}}
            return {}

    deadline = time.monotonic() + 5.0
    ok_adapter = _ScriptedQueryRefreshAdapter(emit_refreshed_dom=True, delay_ready_turns=2)
    ok_obs = ok_adapter.observe_page("http://127.0.0.1:8765", spec, budgets=budgets, deadline=deadline)
    assert ok_obs.refresh_settled is True
    assert ok_adapter._refresh_ready_polls == 3
    ok_checks = verify_pages.evaluate_page(spec, ok_obs)
    assert all(c["ok"] is True for c in ok_checks), ok_checks

    bad_adapter = _ScriptedQueryRefreshAdapter(emit_refreshed_dom=False, delay_ready_turns=1)
    bad_obs = bad_adapter.observe_page("http://127.0.0.1:8765", spec, budgets=budgets, deadline=deadline)
    assert bad_obs.refresh_settled is True
    bad_checks = verify_pages.evaluate_page(spec, bad_obs)
    bare_check = next(c for c in bad_checks if c["row"] == "alert:BareRef")
    assert bare_check["ok"] is False and bare_check["reason_code"] == "value_mismatch"
    # Unrelated query-specific facts stay passing instead of falsely failing refresh.
    assert next(c for c in bad_checks if c["row"] == "alert:OtherQuery")["ok"] is True


def test_pages_invalid_format_template_returns_typed_receipt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Defect class: an invalid or out-of-bounds manifest format_template, unpaired surrogate coordinate, or early page metadata error crashes receipt output or loses known coordinates."""
    monkeypatch.setattr(verify_run, "joined_contracts", lambda: (["/machinery"], [], False))

    # Boundary controls right at the project's width (64) and precision (32) limits are accepted.
    for ok_template in ("{value:64}", "{value:.32f}"):
        ok_doc = _load_fixture_manifest()
        ok_pages = ok_doc["pages"]
        assert isinstance(ok_pages, list)
        for fact_entry in ok_pages[0]["facts"]:
            if fact_entry["fact"] == "weekly_left":
                fact_entry["format_template"] = ok_template
        parsed_specs, _, _ = verify_pages.parse_manifest(ok_doc)
        assert any(f.format_template == ok_template for f in parsed_specs[0].facts)

    # Just-over-boundary width (65), precision (.33f), length (257), placeholder count (9), and syntax errors fail closed.
    bad_templates = (
        "{count}%",
        "{value.__class__}",
        "{value:bad}",
        "{value:{width}}",
        "{value:65}",
        "{value:.33f}",
        "x" * 257,
        "{value}" * 9,
    )
    for idx, bad_template in enumerate(bad_templates):
        manifest_doc = _load_fixture_manifest()
        pages = manifest_doc["pages"]
        assert isinstance(pages, list)
        facts = pages[0]["facts"]
        assert isinstance(facts, list)
        for fact_entry in facts:
            if fact_entry["fact"] == "weekly_left":
                fact_entry["format_template"] = bad_template
        manifest_path = tmp_path / f"bad_fmt_{idx}.json"
        manifest_path.write_text(json.dumps(manifest_doc), encoding="utf-8")
        res = verify_run.run(["pages"], base_url="http://127.0.0.1:8765", pages_manifest=manifest_path)
        assert res["schema_version"] == "verify-run.v1"
        assert res["ok"] is False
        check = res["areas"][0]["checks"][0]
        assert check["reason_code"] == "invalid_manifest"
        assert check["application"] == "machinery"
        assert check["page"] == "/machinery"
        assert check["row"] == "pool:claude-a"
        assert check["fact"] == "weekly_left"
        assert check["target"] == "machinery:/machinery:pool:claude-a:weekly_left"

    # Direct evaluator path enforces the same width (64/65) and precision (.32f/.33f) bounds and runtime format failures.
    base_spec = verify_pages.parse_manifest(_load_fixture_manifest())[0][0]
    weekly_fact = next(f for f in base_spec.facts if f.row == "pool:claude-a" and f.fact == "weekly_left")

    def _make_float_obs(shown_text: str) -> verify_pages.ObservedPage:
        return verify_pages.ObservedPage(
            page="/machinery",
            final_url="http://127.0.0.1:8765/machinery",
            document_status=200,
            elapsed_s=0.1,
            responses=(
                verify_pages.ObservedResponse(
                    "r1",
                    "http://127.0.0.1:8765/api/runtime/subscriptions",
                    "/api/runtime/subscriptions",
                    200,
                    {},
                    json.dumps({"pools": [{"account": "claude-a", "weekly_left_pct": 42.5, "blocked_count": 0}]}),
                    1,
                    1,
                    phase="initial",
                ),
            ),
            initial_cells=(verify_pages.DomCellObservation(row_count=1, cell_count=1, visible=True, text=shown_text, dataset={}),),
            initial_settled=True,
        )

    for ok_direct, expected_text in (("{value:64}", f"{42.5:64}".strip()), ("{value:.32f}", f"{42.5:.32f}")):
        ok_direct_spec = verify_pages.PageFactSpec(
            application=base_spec.application,
            page=base_spec.page,
            template=base_spec.template,
            ready_selector=base_spec.ready_selector,
            facts=(dataclasses.replace(weekly_fact, format_template=ok_direct),),
            budgets=base_spec.budgets,
        )
        ok_checks = verify_pages.evaluate_page(ok_direct_spec, _make_float_obs(expected_text))
        assert len(ok_checks) == 1 and ok_checks[0]["ok"] is True, ok_checks

    obs_float = _make_float_obs("42.5%")
    for direct_template in ("{value:d}%", "{value:65}", "{value:.33f}"):
        bad_runtime_spec = verify_pages.PageFactSpec(
            application=base_spec.application,
            page=base_spec.page,
            template=base_spec.template,
            ready_selector=base_spec.ready_selector,
            facts=(dataclasses.replace(weekly_fact, format_template=direct_template),),
            budgets=base_spec.budgets,
        )
        checks = verify_pages.evaluate_page(bad_runtime_spec, obs_float)
        assert len(checks) == 1
        assert checks[0]["outcome"] == "failed"
        assert checks[0]["reason_code"] == "invalid_manifest"
        assert checks[0]["application"] == "machinery"
        assert checks[0]["page"] == "/machinery"
        assert checks[0]["row"] == "pool:claude-a"
        assert checks[0]["fact"] == "weekly_left"

    # Early page metadata error preserves known application and page coordinates (F22).
    empty_ready_doc = _load_fixture_manifest()
    empty_ready_doc["pages"][0]["ready_selector"] = ""
    empty_ready_path = tmp_path / "empty_ready.json"
    empty_ready_path.write_text(json.dumps(empty_ready_doc), encoding="utf-8")
    empty_ready_res = verify_run.run(["pages"], base_url="http://127.0.0.1:8765", pages_manifest=empty_ready_path)
    assert empty_ready_res["ok"] is False
    er_check = empty_ready_res["areas"][0]["checks"][0]
    assert er_check["reason_code"] == "invalid_manifest"
    assert er_check["application"] == "machinery"
    assert er_check["page"] == "/machinery"
    assert er_check["row"] == "_setup"
    assert er_check["fact"] == "_contract"

    # CLI with an escaped unpaired surrogate in a fact row falls back only for the invalid coordinate and writes valid UTF-8 JSON to stdout and --receipt (F24).
    surrogate_doc = _load_fixture_manifest()
    for fact_entry in surrogate_doc["pages"][0]["facts"]:
        if fact_entry["fact"] == "weekly_left":
            fact_entry["row"] = "bad-\ud800-row"
            fact_entry["format_template"] = "{count}%"
    surrogate_manifest = tmp_path / "surrogate_manifest.json"
    surrogate_manifest.write_text(json.dumps(surrogate_doc, ensure_ascii=True), encoding="utf-8")
    receipt_path = tmp_path / "surrogate_receipt.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "lu_machinery.ops.verify_run",
            "--area",
            "pages",
            "--pages-manifest",
            str(surrogate_manifest),
            "--receipt",
            str(receipt_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONPATH": str(_REPO), "PYTHONIOENCODING": "utf-8"},
        timeout=30,
        check=False,
    )
    assert proc.returncode == 1, proc.stderr
    stdout_doc = json.loads(proc.stdout)
    file_doc = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert stdout_doc == file_doc
    assert stdout_doc["schema_version"] == "verify-run.v1"
    assert stdout_doc["ok"] is False
    s_check = stdout_doc["areas"][0]["checks"][0]
    assert s_check["reason_code"] == "invalid_manifest"
    assert s_check["application"] == "machinery"
    assert s_check["page"] == "/machinery"
    assert s_check["row"] == "_setup"
    assert s_check["fact"] == "weekly_left"


def test_api_only_behavior_requests_and_budgets_remain_unchanged() -> None:
    """Defect class: adding --area pages alters --area api requests, headers, timeouts, or receipt shape."""
    seen: list[tuple[str, str | None]] = []

    class _ApiBaselineHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append((self.path, self.headers.get("X-LU-Probe")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, fmt: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _ApiBaselineHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        receipt = verify_run.run(["api"], base_url=base, api_paths=["/machinery", "/api/health"], product_contracts=False)
    finally:
        server.shutdown()
        server.server_close()

    assert seen == [("/machinery", "verify"), ("/api/health", "verify")]
    assert receipt["schema_version"] == "verify-run.v1"
    assert receipt["ok"] is True
    assert len(receipt["areas"]) == 1
    area = receipt["areas"][0]
    assert set(area.keys()) == {
        "area",
        "ok",
        "passed",
        "failed",
        "checks",
        "base_url",
        "budget_s",
        "slow_threshold_s",
        "slow",
        "product_contracts",
    }
    assert area["area"] == "api"
    assert area["budget_s"] == verify_run.DEFAULT_API_BUDGET_S == 10.0
    assert area["slow_threshold_s"] == verify_run.DEFAULT_SLOW_THRESHOLD_S == 1.0
    assert area["passed"] == 2
    assert area["failed"] == []
    assert area["product_contracts"] is False


@pytest.mark.parametrize(("content", "detail"), [
    ('{"worktrees": {}, "artifacts": {}}', ""), (None, "absent"), ("[]", "damaged"), ("{", "damaged"),
])
def test_host_area_names_a_checkout_without_a_usable_worktree_registry(tmp_path, monkeypatch, content, detail) -> None:
    """Defect class (#3323): a server check passes on a checkout whose missing or damaged registry stops helper tasks."""
    from lu_machinery.dispatcher import git

    row = {"role": "public-content", "worktree_registry": ".agent/registry.json"}
    catalog = tmp_path / "fleet_repos.yaml"
    catalog.write_text(json.dumps({"repos": {
        "declared": {**row, "local_name": "declared", "github": "example/declared"},
        "elsewhere": {**row, "local_name": "elsewhere", "github": "example/elsewhere"},  # no checkout on this server
        "plain": {"role": "public-content", "local_name": "plain", "github": "example/plain"},
    }}), encoding="utf-8")
    for name in ("declared", "plain"):
        (tmp_path / name / ".git").mkdir(parents=True)
    if content is not None:
        (tmp_path / "declared/.agent").mkdir()
        (tmp_path / "declared/.agent/registry.json").write_text(content, encoding="utf-8")
    monkeypatch.setattr(git, "_fleet_repos_path", lambda: catalog)
    monkeypatch.setattr(git, "repos_root", lambda: tmp_path)
    monkeypatch.setattr(verify_run, "pinned_units", lambda text: [])
    receipt = verify_run.run(["host"])
    assert [(row["target"], row["detail"]) for row in receipt["areas"][0]["checks"]] == [("worktree_registry:declared", detail)]
    assert receipt["ok"] is (detail == "")


@pytest.mark.parametrize(("catalog", "target", "detail"), [
    (None, "worktree_registry:kube-dojo", "the checkout cannot be resolved; check LU_REPOS_ROOT"),
    ("[", "worktree_registry", "the fleet catalog cannot be read"),
])
def test_host_receipt_survives_a_registry_that_cannot_be_looked_up(tmp_path, monkeypatch, catalog, target, detail) -> None:
    """Defect class (#3323): the installed command, run from a shell without checkout roots, dies before any unit check."""
    from types import SimpleNamespace

    from lu_machinery.common import repo_root
    from lu_machinery.dispatcher import git
    from lu_machinery.orchestration import dispatch_isolation

    for name in (repo_root.REPOS_ROOT_ENV, repo_root.LU_PRIMARY_ROOT_ENV, repo_root.PRIMARY_ROOT_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(repo_root, "_IN_TREE_SOURCE", False)
    path = verify_run.machinery_path("config/fleet_repos.yaml")
    if catalog is not None:
        path = tmp_path / "fleet_repos.yaml"
        path.write_text(catalog, encoding="utf-8")
    monkeypatch.setattr(git, "_fleet_repos_path", lambda: path)
    monkeypatch.setattr(verify_run, "pinned_units", lambda text: ["a.service"])
    monkeypatch.setattr(dispatch_isolation, "resolve_user_bus", lambda env: SimpleNamespace(unavailable=None, env={}))
    monkeypatch.setattr(verify_run.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="active\n"))
    receipt = verify_run.run(["host"])
    assert [(row["target"], row["ok"], row["detail"]) for row in receipt["areas"][0]["checks"]] == [
        ("a.service", True, ""), (target, False, detail)]

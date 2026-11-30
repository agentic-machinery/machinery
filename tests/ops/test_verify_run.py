"""Defect class: a GET that returns 5xx is treated as a passing api verify."""

from __future__ import annotations

import json
import subprocess
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from lu_machinery.api.route_contracts import RouteContract
from lu_machinery.ops import verify_run
from tests.helpers.wheel import install_release, release_wheel

_REPO = Path(__file__).resolve().parents[2]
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
        if self.path == "/ok":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"yes")
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, fmt: str, *args: object) -> None:
        return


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
            "/api/dashboard/track/{track_id}",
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

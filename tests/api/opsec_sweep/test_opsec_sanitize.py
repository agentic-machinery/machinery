"""Prove the route-wide sanitizer strips leaked absolute paths.

Uses opaque placeholders only.  No real host paths, IPs, SSH aliases, or
occupancy maps appear in these fixtures.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lu_machinery.api.lane_health import redact_lane_health_text
from lu_machinery.api.opsec_sanitize import (
    REDACTED_ABSOLUTE_PATH,
    opsec_path_sanitizer_middleware,
    sanitize_document,
    sanitize_text,
)
from lu_machinery.api.opsec_scan import scan_body, scan_text

PLANTED_ROOT = "/tmp/opsec-canary-root"
PLANTED_PATH = f"{PLANTED_ROOT}/repo"


@pytest.mark.parametrize("filename", ["report.txt", "diagram.svg"])
def test_monitor_text_file_uses_whole_response_redaction(tmp_path: Path, filename: str) -> None:
    """Defect class: inconsistent path redaction across served text formats and range reads."""
    from lu_machinery.api.main import create_app
    from lu_machinery.api.monitor_context import fixture_context
    from lu_machinery.api.product_contribution import EMPTY

    ctx = fixture_context(tmp_path)
    ctx.roots.dashboards_dir.mkdir(exist_ok=True)
    (ctx.roots.dashboards_dir / filename).write_text(f"Report {PLANTED_PATH}\n", encoding="utf-8")
    client = TestClient(create_app(ctx, product=EMPTY), base_url="http://127.0.0.1:8765")
    response = client.get(f"/{filename}", headers={"Range": "bytes=0-4"})
    assert response.status_code == 200
    assert response.text == f"Report {REDACTED_ABSOLUTE_PATH}\n"
    assert int(response.headers["content-length"]) == len(response.content)
    assert "etag" not in response.headers


@pytest.mark.parametrize("path", ["/docs", "/metrics"])
def test_monitor_requires_loopback_listener_and_accepted_host(tmp_path: Path, path: str) -> None:
    """Defect class: inconsistent listener and Host enforcement across Monitor handlers."""
    from lu_machinery.api.main import create_app
    from lu_machinery.api.monitor_context import fixture_context
    from lu_machinery.api.product_contribution import EMPTY

    app = create_app(fixture_context(tmp_path), product=EMPTY)
    for base_url, host, reason in (
        ("http://127.0.0.1:8765", "other.example", "invalid_host"),
        ("http://monitor.example", "localhost", "invalid_listener"),
    ):
        response = TestClient(app, base_url=base_url).get(path, headers={"Host": host})
        assert response.status_code == 403
        assert response.json()["reason"] == reason
        assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("prose", ["~500K/1M", "~2/3", "~50/50", "~35/module"])
def test_numeric_tilde_prose_is_unchanged(prose):
    assert sanitize_text(f"Estimate `{prose}` today.") == f"Estimate `{prose}` today."


@pytest.mark.parametrize("path", [PLANTED_PATH, "~/.ssh/fixture-key", "~fixture/data", r"C:\Users\fixture\key.pem"])
def test_path_tokens_stop_at_backticks(path):
    assert redact_lane_health_text(f"Open `{path}`next.") == f"Open `{REDACTED_ABSOLUTE_PATH}`next."


@pytest.mark.parametrize("scope", [None, "core", "content", "task:cli", "full"])
def test_real_app_rules_json_preserves_source_bytes(scope, tmp_path, monkeypatch):
    from lu_machinery.api.main import create_app
    from lu_machinery.api.monitor_context import fixture_context
    from lu_machinery.api.rules_router import _assemble_scope
    from lu_machinery.lib import rules_core

    # Fleet rules come from the installed release; the product rules come from the configured
    # product (#126). The product here is a fixture, not a checkout: a copy of the session test
    # product (tests/api/conftest.py), which the Monitor app loads, plus the product rule files.
    root = tmp_path / "product"
    shutil.copytree(os.environ["LU_PRODUCT_ROOT"], root, ignore=shutil.ignore_patterns(".git"))
    for rel in sorted(rules_core._PRODUCT_RULES):
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"# Fixture product rule {Path(rel).name}\n\nNon-ASCII bytes: ґ є ї.\n", encoding="utf-8")
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(root))
    expected, sources, digest = _assemble_scope(root, scope or "core")
    app = create_app(fixture_context(root))
    url = "/api/rules?format=json" + (f"&scope={scope}" if scope else "")
    response = TestClient(app).get(url)

    assert response.status_code == 200
    payload = response.json()
    assert payload["markdown"].encode("utf-8") == expected.encode("utf-8")
    assert payload["bytes"] == len(payload["markdown"].encode("utf-8"))
    assert payload["hash"] == digest
    assert payload["sources"] == sources


@pytest.mark.parametrize(
    ("text", "sanitized"),
    [
        ("../api/../home/fixture-user/x", f"../api/..{REDACTED_ABSOLUTE_PATH}"),
        ("../api/home/fixture-user/x", f"../api{REDACTED_ABSOLUTE_PATH}"),
        ("/api/fixture?next=/api/fixture/{id}/home/view", f"/api/fixture?next=/api/fixture/{{id}}{REDACTED_ABSOLUTE_PATH}"),
        ("../home.md", "../home.md"),
    ],
)
def test_relative_root_segments_are_redacted_whole(text: str, sanitized: str) -> None:
    """Defect class: a scanner finding the sanitizer's root pre-check skips (#909)."""
    assert sanitize_text(text) == sanitized
    assert scan_text(sanitize_text(text)) == []


def test_sanitize_document_strips_planted_absolute_paths() -> None:
    leaked = {
        "ok": True,
        "nested": {"repo_root": PLANTED_PATH},
        "hint": f"store lives at {PLANTED_PATH}/data.sqlite",
        "uri": f"file://fixture-host{PLANTED_PATH}/data.sqlite",
        "safe_route": "/api/session-streams/v1/health",
        "sha": "0123456789abcdef" * 2 + "01234567",
    }

    before = scan_body(leaked)
    assert any(finding.kind == "filesystem-root" and PLANTED_PATH in finding.token for finding in before)

    sanitized = sanitize_document(leaked)
    encoded = json.dumps(sanitized)
    assert PLANTED_PATH not in encoded
    assert PLANTED_ROOT not in encoded
    assert "/tmp/" not in encoded
    assert sanitized["ok"] is True
    assert sanitized["safe_route"] == "/api/session-streams/v1/health"
    assert sanitized["nested"]["repo_root"] == REDACTED_ABSOLUTE_PATH
    assert REDACTED_ABSOLUTE_PATH in sanitized["hint"]
    assert sanitized["uri"] == REDACTED_ABSOLUTE_PATH
    assert scan_body(sanitized) == []
    assert scan_text(sanitized["hint"]) == []


def test_sanitize_document_strips_embedded_remote_capsule() -> None:
    """Family-5 shape: a pass-through document must not re-emit planted roots."""
    remote = {
        "primary_checkout": {"main_root": PLANTED_PATH},
        "checked_cwd": f"{PLANTED_PATH}/.worktrees/dispatch/agent/task",
    }
    leaked = {"board": {"orient": remote}}
    assert any(finding.kind == "filesystem-root" for finding in scan_body(leaked))

    sanitized = sanitize_document(leaked)
    encoded = json.dumps(sanitized)
    assert PLANTED_PATH not in encoded
    assert "/tmp/" not in encoded
    assert sanitized["board"]["orient"]["primary_checkout"]["main_root"] == REDACTED_ABSOLUTE_PATH
    assert scan_body(sanitized) == []


def test_middleware_strips_paths_that_a_bare_route_would_leak() -> None:
    encoded = "/api/fixture?path=%2F%68ome%2Ffixture%2Fx&view=1"
    public = "/api/fixture?url=https://tmp/home/guide"

    def leak() -> dict[str, str]:
        return {"repo_root": PLANTED_PATH, "encoded": encoded, "public": public}

    bare = FastAPI()
    bare.get("/synthetic")(leak)
    leaked = TestClient(bare).get("/synthetic").json()
    assert leaked["repo_root"] == PLANTED_PATH
    assert leaked["encoded"] == encoded
    assert leaked["public"] == public
    assert any(finding.kind == "filesystem-root" for finding in scan_body(leaked))

    guarded = FastAPI()
    guarded.middleware("http")(opsec_path_sanitizer_middleware)
    guarded.get("/synthetic")(leak)
    sanitized = TestClient(guarded).get("/synthetic").json()
    assert PLANTED_PATH not in json.dumps(sanitized)
    assert sanitized["repo_root"] == REDACTED_ABSOLUTE_PATH
    assert sanitized["encoded"] == f"/api/fixture?path={REDACTED_ABSOLUTE_PATH}"
    assert sanitized["public"] == public
    assert scan_body(sanitized) == []


def test_repeated_strings_scan_once_without_cross_document_cache(monkeypatch):
    """Large projections repeat values; memoization must remain request-local."""
    from lu_machinery.api import opsec_sanitize

    original = opsec_sanitize.scan_text
    calls = []

    def counted(text):
        calls.append(text)
        return original(text)

    monkeypatch.setattr(opsec_sanitize, "scan_text", counted)
    path = "/home/synthetic-private/project/file.json"
    safe_route = "/api/home/synthetic"
    row = {"title": path, "source": safe_route, "label": "public-monitor"}
    payload = {"items": [row] * 20, "attention": [row] * 20}
    sanitized = opsec_sanitize.sanitize_document(payload)
    assert calls == [path, safe_route]
    assert all(row["title"] == "[redacted-path]" for rows in sanitized.values() for row in rows)
    assert sanitized["items"][0]["source"] == safe_route
    assert sanitized["items"][0]["label"] == "public-monitor"
    assert payload["items"][0]["title"] == path
    opsec_sanitize.sanitize_document(payload)
    assert calls == [path, safe_route, path, safe_route]


def test_memo_preserves_equal_distinct_unchanged_values():
    from lu_machinery.api.opsec_sanitize import sanitize_document

    first = b"public-monitor".decode()
    second = b"public-monitor".decode()
    assert first == second and first is not second
    payload = {"list": [first, second], "tuple": (first, second)}
    assert sanitize_document(payload) is payload


def test_middleware_bounds_streams_and_redacts_non_json(monkeypatch, tmp_path):
    from starlette.responses import FileResponse, PlainTextResponse, StreamingResponse

    from lu_machinery.api import opsec_sanitize

    monkeypatch.setattr(opsec_sanitize, "MAX_SANITIZED_RESPONSE_BYTES", 128, raising=False)
    app = FastAPI()
    app.middleware("http")(opsec_path_sanitizer_middleware)

    @app.get("/api/text")
    def text():
        return PlainTextResponse(PLANTED_PATH)

    @app.get("/api/oversize")
    def oversize():
        return StreamingResponse(iter([b'["', b'x' * 128, b'"]']), media_type="application/json")

    asset = tmp_path / "asset.json"
    asset.write_text(json.dumps({"source": PLANTED_PATH}), encoding="utf-8")
    partial_asset = tmp_path / "partial.json"
    partial_asset.write_text(f'{{"source":"{PLANTED_PATH}', encoding="utf-8")

    @app.get("/files/asset.json")
    def download():
        return FileResponse(asset)

    @app.get("/files/partial.json")
    def download_partial():
        return FileResponse(partial_asset)

    client = TestClient(app)
    assert client.get("/api/oversize").status_code == 502
    assert client.get("/api/text").text == REDACTED_ABSOLUTE_PATH
    for range_value in ("bytes=2-6", "bytes=10-30", "bytes=0-3,8-30"):
        ranged = client.get("/files/asset.json", headers={"Range": range_value})
        assert ranged.status_code == 200
        assert "content-range" not in ranged.headers
        assert ranged.json() == {"source": REDACTED_ABSOLUTE_PATH}
    artifact = client.get("/files/partial.json")
    assert artifact.status_code == 200
    assert artifact.text == f'{{"source":"{REDACTED_ABSOLUTE_PATH}'


def test_a_repeated_document_is_scanned_once_and_redacted_alike(monkeypatch):
    """Defect class (#4249): each page round scans all unchanged texts again, or its memory lets a path through."""
    from lu_machinery.api import opsec_sanitize

    leaked = {"a": f"see {PLANTED_PATH} and {PLANTED_PATH}/x", "b": "100% plain", "c": ["no root"]}
    expected = opsec_sanitize.sanitize_document(leaked)
    assert PLANTED_PATH not in json.dumps(expected)
    scans = []
    scan = opsec_sanitize.scan_text
    monkeypatch.setattr(opsec_sanitize, "scan_text", lambda text: scans.append(text) or scan(text))
    known = {}
    assert opsec_sanitize.sanitize_document(leaked, known=known) == expected
    first = len(scans)
    assert opsec_sanitize.sanitize_document(leaked, known=known) == expected
    assert first == len(scans) == 2
    assert opsec_sanitize.sanitize_document({"a": f"new {PLANTED_PATH}"}, known=known) == {"a": "new [redacted-path]"}

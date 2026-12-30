"""``/artifacts`` serves only approved documentation roots and file types, by logical path."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from lu_machinery.api.docs_router import build_allowed_roots
from lu_machinery.api.main import app
from lu_machinery.api.monitor_context import fixture_context

# Every documentation root the Monitor promises to serve, and where it lies in the checkout.
ROOTS = {
    "audit": "audit",
    "session-state": "docs/session-state",
    "handoffs": "docs/handoffs",
    "reports": "docs/reports",
    "architecture": "docs/architecture",
    "best-practices": "docs/best-practices",
    "decisions": "docs/decisions",
    "references": "docs/references/external",
    "proposals": "docs/proposals",
    "poc": "docs/poc",
}


@pytest.fixture()
def controlled_docs_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    safe_root = tmp_path / "safe-root"
    outside_root = tmp_path / "outside-root"
    safe_root.mkdir()
    outside_root.mkdir()

    (safe_root / "file.html").write_text("<!doctype html><title>safe</title>", encoding="utf-8")
    (safe_root / "script.py").write_text("print('blocked')", encoding="utf-8")
    (safe_root / "deploy.sh").write_text("echo blocked", encoding="utf-8")
    (safe_root / "config.env").write_text("SECRET=blocked", encoding="utf-8")
    (safe_root / ".hidden.html").write_text("hidden", encoding="utf-8")
    (outside_root / "secret.html").write_text("secret outside root", encoding="utf-8")
    (safe_root / "escape.html").symlink_to(outside_root / "secret.html")

    dashboards = tmp_path / "dashboards"
    dashboards.mkdir()
    (dashboards / "artifacts.html").write_text("<!doctype html><title>Artifacts</title>", encoding="utf-8")

    ctx = fixture_context(tmp_path).with_roots(effective_roots={"safe": safe_root}, dashboards_dir=dashboards)
    monkeypatch.setattr(app.state, "ctx", ctx)

    return {"safe": safe_root, "outside": outside_root}


@pytest.fixture()
def client(controlled_docs_tree: dict[str, Path]) -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


def test_docs_router_serves_and_lists_every_promised_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Defect class: a documentation root is dropped or moved, so its published reports answer 404."""
    for relative in ROOTS.values():
        (tmp_path / relative).mkdir(parents=True)
        (tmp_path / relative / "page.html").write_text("<!doctype html><title>page</title>", encoding="utf-8")
    ctx = fixture_context(tmp_path).with_roots(effective_roots=build_allowed_roots(tmp_path), dashboards_dir=tmp_path)
    monkeypatch.setattr(app.state, "ctx", ctx)
    client = TestClient(app, raise_server_exceptions=False)

    listed = client.get("/files/?format=json").json()["roots"]
    assert {root["id"]: root["path"] for root in listed} == ROOTS
    for key in ROOTS:
        response = client.get(f"/artifacts/{key}/page.html")
        assert response.status_code == 200, key
        assert response.headers["content-type"].startswith("text/html")
        assert response.headers["cache-control"] == "max-age=300, must-revalidate"


def test_docs_router_serves_symlinked_root_with_logical_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Defect class: a release that links its docs lists real paths, which no artifact URL serves."""
    real_docs_root = tmp_path / "real-docs"
    reports_root = real_docs_root / "reports"
    logical_root = tmp_path / "runtime" / "release" / ("a" * 40)
    dashboards_root = logical_root / "dashboards"
    reports_root.mkdir(parents=True)
    logical_root.mkdir(parents=True)
    dashboards_root.mkdir()
    (reports_root / "report.md").write_text("# Report\n", encoding="utf-8")
    (dashboards_root / "artifacts.html").write_text(
        "<!doctype html><title>Artifacts</title>", encoding="utf-8"
    )

    (logical_root / "docs").symlink_to(real_docs_root, target_is_directory=True)

    roots = {"docs/reports": logical_root / "docs" / "reports"}
    ctx = fixture_context(logical_root).with_roots(effective_roots=roots, dashboards_dir=dashboards_root)
    monkeypatch.setattr(app.state, "ctx", ctx)

    client = TestClient(app, raise_server_exceptions=False)

    root_response = client.get("/artifacts/?format=json")
    assert root_response.status_code == 200
    assert root_response.json()["roots"] == [
        {"id": "docs/reports", "path": "docs/reports", "exists": True}
    ]

    listing_response = client.get("/artifacts/docs/reports?format=json")
    assert listing_response.status_code == 200
    listing = listing_response.json()
    assert listing["items"][0]["path"] == "docs/reports/report.md"


@pytest.mark.parametrize("step", ["..%2f", "%2e%2e/", "%2e%2e%2f"])
def test_docs_router_blocks_traversal_out_of_an_approved_root(client: TestClient, step: str):
    response = client.get(f"/artifacts/safe/{step}outside-root/secret.html")

    assert response.status_code == 403
    assert "secret outside root" not in response.text


def test_docs_router_blocks_symlink_escape(client: TestClient):
    response = client.get("/artifacts/safe/escape.html")

    assert response.status_code in {403, 404}
    assert "secret outside root" not in response.text


@pytest.mark.parametrize("filename", ["script.py", "deploy.sh", "config.env"])
def test_docs_router_blocks_forbidden_extensions(client: TestClient, filename: str):
    response = client.get(f"/artifacts/safe/{filename}")

    assert response.status_code in {403, 404}


def test_docs_router_blocks_unapproved_root(client: TestClient):
    response = client.get("/artifacts/scripts/api/main.py")

    assert response.status_code in {403, 404}


def test_docs_router_blocks_hidden_file(client: TestClient):
    response = client.get("/artifacts/safe/.hidden.html")

    assert response.status_code in {403, 404}
    assert "hidden" not in response.text

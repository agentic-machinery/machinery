"""Tests for GET /api/cto/retros and GET /api/cto/retros/{date} (retro decision delivery page)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lu_machinery.api import cto_retros_router

_VALID = """\
schema: retro-decisions.v1
retro_date: 2026-12-06
decisions:
  - id: R20261206-1
    change: "Ship the retro page"
    repo: agentic-machinery/machinery
    milestone: null
    issues: ["agentic-machinery/machinery#1"]
    owner: claude-cto
    status: done
    status_reason: "landed"
    evidence: ["https://github.com/agentic-machinery/machinery/pull/1"]
    updated: 2026-12-06
"""


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(cto_retros_router.router, prefix="/api/cto/retros")
    return TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))


def _infra(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "infra"
    retros = root / "docs" / "cto" / "retros"
    retros.mkdir(parents=True)
    monkeypatch.setenv("LEARN_UKRAINIAN_INFRA_PRIVATE_ROOT", str(root))
    return retros


@pytest.mark.parametrize(
    "decisions",
    [
        "schema: retro-decisions.v1\nretro_date: 2026-12-06\ndecisions: [\n",
        "schema: retro-decisions.v1\nretro_date: 2026-12-06\ndecisions: []\nextra: 1\n",
        _VALID.replace("status: done", "status: finished"),
        _VALID.replace("retro_date: 2026-12-06", "retro_date: 2026-12-07"),
        None,
    ],
    ids=["yaml-syntax", "unknown-top-key", "unknown-status", "date-mismatch", "missing"],
)
def test_invalid_decisions_yaml_reads_unavailable_with_reason_not_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decisions: str | None
) -> None:
    """Defect class: an invalid or missing decisions.yaml reported as an empty or all-done decision list."""
    retros = _infra(tmp_path, monkeypatch)
    folder = retros / "2026-12-06"
    folder.mkdir()
    (folder / "panel.md").write_text("panel\n", encoding="utf-8")
    if decisions is not None:
        (folder / "decisions.yaml").write_text(decisions, encoding="utf-8")
    client = _client()

    listed = client.get("/api/cto/retros")
    detail = client.get("/api/cto/retros/2026-12-06")

    assert listed.status_code == 200 and detail.status_code == 200
    summary = listed.json()["retros"][0]["decisions"]
    table = detail.json()["retro"]["decisions"]
    for reading in (summary, table):
        assert reading["status"] == "unavailable"
        assert reading["reason"] in {"decisions_invalid", "decisions_missing"}
        assert reading["detail"]
        assert reading["total"] is None and reading["summary"] is None
    assert table["rows"] is None
    assert [doc["name"] for doc in detail.json()["retro"]["documents"]] == (
        ["decisions.yaml", "panel.md"] if decisions is not None else ["panel.md"]
    )
    assert str(tmp_path) not in listed.text + detail.text


@pytest.mark.parametrize(
    "value",
    ["...", "2026-12-06x", "2026-1-06", "2026-13-01", "2026-02-30", "２０２６-12-06", "%2e%2e", "~", "2026-12-06%00"],
)
def test_non_date_retro_parameter_is_refused_before_any_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """Defect class: path traversal via the date parameter reads a file outside the dated retro folders."""
    retros = _infra(tmp_path, monkeypatch)
    # A decisions file one level up: a traversal that escaped the dated folder would read it.
    (retros / "decisions.yaml").write_text(_VALID, encoding="utf-8")
    (retros / "2026-12-06").mkdir()
    (retros / "2026-12-06" / "decisions.yaml").write_text(_VALID, encoding="utf-8")
    client = _client()

    response = client.get(f"/api/cto/retros/{value}")

    assert response.status_code == 422
    assert response.json() == {"detail": "invalid_date"}
    assert client.get("/api/cto/retros/..%2F2026-12-06").status_code in {404, 422}
    assert client.get("/api/cto/retros/2026-12-06").json()["retro"]["decisions"]["total"] == 1


def test_unreadable_retro_folder_reports_documents_none_not_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: a scandir OSError on a dated retro folder returns documents=[] instead of None, hiding read failures as empty."""
    retros = _infra(tmp_path, monkeypatch)
    unreadable = retros / "2026-12-07"
    unreadable.mkdir()
    empty_ok = retros / "2026-12-06"
    empty_ok.mkdir()
    real_scandir = cto_retros_router.os.scandir

    def fake_scandir(path):
        if Path(path) == unreadable:
            raise PermissionError("simulated unreadable retro folder")
        return real_scandir(path)

    monkeypatch.setattr(cto_retros_router.os, "scandir", fake_scandir)
    client = _client()

    listed = client.get("/api/cto/retros")
    assert listed.status_code == 200
    by_date = {row["date"]: row for row in listed.json()["retros"]}
    assert by_date["2026-12-07"]["documents"] is None
    assert by_date["2026-12-07"]["documents_truncated"] is False
    assert by_date["2026-12-06"]["documents"] == []

    detail = client.get("/api/cto/retros/2026-12-07")
    assert detail.status_code == 200
    assert detail.json()["retro"]["documents"] is None
    assert detail.json()["retro"]["documents_truncated"] is False
    assert client.get("/api/cto/retros/2026-12-06").json()["retro"]["documents"] == []

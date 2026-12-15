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


def test_retros_page_leads_with_open_decisions_names_missing_ledgers_and_never_marks_unknown_done() -> None:
    """Defect class: Retros buries open decisions behind done rows or history tables, hides missing
    decision ledgers, or marks unrecognized statuses or empty row payloads as done."""
    import subprocess

    from lu_machinery.common.repo_root import machinery_path

    html = (machinery_path("api/dashboards") / "retros.html").read_text(encoding="utf-8")
    out = subprocess.run(
        ["node", "-e", r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const machinery = require("./machinery.js");
const html = fs.readFileSync(0, "utf8");
const script = html.split('<script src="/machinery.js"></script>')[1].split("<script>")[1].split("\nconst PANELS = [")[0];
const api = new Function("Machinery", script + "\nreturn {renderRetros, renderDecisions};")(machinery);
const statuses = ["not_started", "slotted", "in_progress", "done", "rejected", "carried_over"];
const payload = {
  status: "ok",
  statuses,
  selected: "2026-12-13",
  retros: [
    {date: "2026-11-10", documents: [{name: "pack.md"}], decisions: {status: "unavailable", reason: "decisions_missing", total: null, summary: null}},
    {date: "2026-12-13", documents: [{name: "pack.md"}], decisions: {status: "ok", total: 4, summary: {not_started: 1, slotted: 0, in_progress: 1, done: 1, rejected: 0, carried_over: 1}}},
  ],
  detail: {
    status: "ok",
    retro: {
      date: "2026-12-13",
      documents: [{name: "pack.md"}],
      decisions: {
        status: "ok", total: 5,
        summary: {not_started: 1, slotted: 0, in_progress: 1, done: 1, rejected: 0, carried_over: 1},
        rows: [
          {id: "R1", change: "Already finished item", status: "done", owner: "cto", updated: "2026-12-13"},
          {id: "R2", change: "Still running item", status: "in_progress", owner: "cto", updated: "2026-12-13"},
          {id: "R3", change: "Not yet begun item", status: "not_started", owner: "cto", updated: "2026-12-13"},
          {id: "R4", change: "Unrecognized status item", status: "mystery", owner: "cto", updated: "2026-12-13"},
          {id: "R5", change: "Moved to next retro", status: "carried_over", owner: "cto", updated: "2026-12-13"},
        ],
      },
    },
  },
};
const rendered = api.renderRetros(payload);
assert.match(rendered, /Retro 2026-12-13: 2 of 5 open \(1 not started, 1 in progress\) · 1 done, 1 carried over\./);
assert.match(rendered, /Missing or unreadable decision ledger: 2026-11-10 \(no decision ledger yet\)/);
assert.match(rendered, /Open decisions still missing delivery \(3\)/);
assert.match(rendered, /Completed and closed decisions \(2\)/);
assert.ok(rendered.indexOf("Not yet begun item") < rendered.indexOf("Still running item"));
assert.ok(rendered.indexOf("Still running item") < rendered.indexOf("Unrecognized status item"));
assert.ok(rendered.indexOf("Unrecognized status item") < rendered.indexOf("Already finished item"));
assert.ok(rendered.indexOf("Already finished item") < rendered.indexOf("Moved to next retro"));
assert.ok(rendered.indexOf("Completed and closed decisions (2)") < rendered.indexOf("Moved to next retro"));
assert.ok(rendered.indexOf("Open decisions still missing delivery") < rendered.indexOf("All weekly retros"));
assert.ok(rendered.indexOf("?date=2026-12-13") < rendered.indexOf("?date=2026-11-10"));
assert.doesNotMatch(rendered, /class="ok">mystery</);
assert.match(api.renderDecisions({status: "ok", total: 2, rows: []}), /Decision rows are unavailable \(delivery status unknown\)/);
const partialHtml = api.renderDecisions({status: "ok", total: 2, rows: [{id: "R1", change: "Done item", status: "done"}]});
assert.match(partialHtml, /Some decision rows are missing; open status is unknown\./);
assert.doesNotMatch(partialHtml, /No open decisions remain/);
"""],
        cwd=machinery_path("api/dashboards"), input=html,
        capture_output=True, check=False, text=True, timeout=10,
    )
    assert out.returncode == 0, out.stderr

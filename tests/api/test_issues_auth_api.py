"""Tests for P2 follow-up endpoints (#1313 / Codex 6, 7).

Covers:
    /api/issues/map       Codex-6 — grouped open issues + supersede hints
"""

from __future__ import annotations

from fastapi.testclient import TestClient

import lu_machinery.api.issues_router as issues_router
import lu_machinery.api.main as api_main

client = TestClient(api_main.app, raise_server_exceptions=False)


# ---------------------------------------------------------------------
# /api/issues/map
# ---------------------------------------------------------------------


_FAKE_ISSUES_JSON = """[
  {"number": 1309, "title": "Monitor API audit",
   "labels": [{"name": "infrastructure"}, {"name": "priority:high"}],
   "body": "",
   "createdAt": "2026-04-15T00:00:00Z", "updatedAt": "2026-04-17T00:00:00Z",
   "assignees": [{"login": "claude"}], "url": "https://example/issues/1309"},
  {"number": 1142, "title": "V6 refactor",
   "labels": [{"name": "pipeline"}, {"name": "agent:codex"}],
   "body": "superseded-by: #1310\\n",
   "createdAt": "2026-04-10T00:00:00Z", "updatedAt": "2026-04-16T00:00:00Z",
   "assignees": [], "url": "https://example/issues/1142"},
  {"number": 1122, "title": "A2 build batch",
   "labels": [{"name": "content"}],
   "body": "merged-in PR #1200\\n",
   "createdAt": "2026-04-05T00:00:00Z", "updatedAt": "2026-04-15T00:00:00Z",
   "assignees": [{"login": "gemini"}], "url": "https://example/issues/1122"},
  {"number": 1100, "title": "Random noise",
   "labels": [],
   "body": "",
   "createdAt": "2026-04-01T00:00:00Z", "updatedAt": "2026-04-01T00:00:00Z",
   "assignees": [], "url": "https://example/issues/1100"}
]"""


def test_issues_map_buckets_by_category(monkeypatch):
    monkeypatch.setattr(
        issues_router, "_run_gh",
        lambda *_a, **_kw: (0, _FAKE_ISSUES_JSON, ""),
    )

    body = client.get("/api/issues/map").json()
    assert body["count"] == 4

    cats = body["categories"]
    # infrastructure wins over priority:high for #1309 because it comes
    # first in _CATEGORY_ORDER.
    assert cats["infrastructure"][0]["number"] == 1309
    assert cats["pipeline"][0]["number"] == 1142
    assert cats["content"][0]["number"] == 1122
    assert cats["other"][0]["number"] == 1100


def test_issues_map_extracts_supersedes_variant(monkeypatch):
    """Codex CONCERN: ``Supersedes #N`` wording was missed by the old regex."""
    fake = (
        '[{"number": 1184, "title": "Old plumbing",'
        ' "labels": [{"name": "pipeline"}],'
        ' "body": "Supersedes #1100\\nLanded in PR #1200",'
        ' "createdAt": null, "updatedAt": null, "assignees": [], "url": ""}]'
    )
    monkeypatch.setattr(
        issues_router, "_run_gh", lambda *_a, **_kw: (0, fake, ""),
    )
    body = client.get("/api/issues/map").json()
    item = body["categories"]["pipeline"][0]
    assert item["superseded_by"] == 1100
    assert item["merged_in_pr"] == 1200


def test_issues_map_extracts_supersede_and_merged_in(monkeypatch):
    monkeypatch.setattr(
        issues_router, "_run_gh",
        lambda *_a, **_kw: (0, _FAKE_ISSUES_JSON, ""),
    )

    body = client.get("/api/issues/map").json()
    by_num = {
        item["number"]: item
        for bucket in body["categories"].values()
        for item in bucket
    }
    assert by_num[1142]["superseded_by"] == 1310
    assert by_num[1122]["merged_in_pr"] == 1200
    assert "superseded_by" not in by_num[1309]


def test_issues_map_degrades_when_gh_missing(monkeypatch):
    monkeypatch.setattr(
        issues_router, "_run_gh",
        lambda *_a, **_kw: (127, "", "FileNotFoundError: gh not found"),
    )
    body = client.get("/api/issues/map").json()
    assert body["count"] == 0
    assert body["categories"] == {}
    assert "FileNotFoundError" in body["error"]


def test_issues_map_handles_invalid_json(monkeypatch):
    monkeypatch.setattr(
        issues_router, "_run_gh",
        lambda *_a, **_kw: (0, "not json{{{", ""),
    )
    body = client.get("/api/issues/map").json()
    assert body["count"] == 0
    assert "invalid gh json" in body["error"]


# ---------------------------------------------------------------------
# /api/issues/upkeep
# ---------------------------------------------------------------------


def test_issues_upkeep_refuses_remote_caller_and_serves_newest_report_with_age(monkeypatch, tmp_path):
    """Defect class: private-repository issue text served to a non-local caller, or an old report served as current."""
    import json
    from types import SimpleNamespace

    from fastapi import FastAPI

    from lu_machinery.api.monitor_context import get_ctx

    reports = tmp_path / "batch_state" / "reports"
    reports.mkdir(parents=True)
    for day in ("2026-12-04", "2026-12-05"):
        (reports / f"issue-upkeep-{day}.json").write_text(
            json.dumps({"schema": "issue-upkeep-report.v1", "generated_at": f"{day}T07:00:00Z", "stale": [{"number": 1}]})
        )
    monkeypatch.setattr(
        issues_router, "resolve_context",
        lambda _ctx: SimpleNamespace(roots=SimpleNamespace(batch_state_dir=tmp_path / "batch_state")),
    )
    app = FastAPI()
    app.include_router(issues_router.router, prefix="/api/issues")
    app.dependency_overrides[get_ctx] = lambda: None

    remote = TestClient(app, base_url="http://monitor.example:8765", client=("203.0.113.9", 50000))
    refused = remote.get("/api/issues/upkeep")
    assert refused.status_code == 403 and refused.headers["cache-control"] == "no-store"
    assert "stale" not in refused.json()

    local = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))
    served = local.get("/api/issues/upkeep")
    assert served.headers["cache-control"] == "no-store"
    body = served.json()
    assert body["status"] == "ok"
    assert body["generated_at"] == "2026-12-05T07:00:00Z"
    assert body["age_s"] > 0
    assert body["report_outdated"] is True  # written long before this test ran: the timer did not run since
    assert body["stale"] == [{"number": 1}]

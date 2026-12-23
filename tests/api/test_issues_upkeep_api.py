"""The local-only issue upkeep report."""

from __future__ import annotations

from fastapi.testclient import TestClient

import lu_machinery.api.issues_router as issues_router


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

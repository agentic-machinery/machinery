"""``GET /api/ops/v1/tool-readiness``: role by server by tool from the daily check (#3073)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.ops_router import router
from lu_machinery.ops import tool_readiness as tr

ROUTE = "/api/ops/v1/tool-readiness"


@pytest.fixture
def env(tmp_path: Path):
    ctx = fixture_context(tmp_path)
    app = FastAPI()
    app.state.ctx = ctx
    app.include_router(router, prefix="/api/ops")
    ctx.roots.batch_state_dir.mkdir(parents=True, exist_ok=True)
    return TestClient(app), ctx.roots.batch_state_dir


def _store(batch_state: Path, number: int, status: str, age: timedelta) -> None:
    result = {"status": status, "reason": "tool_failed" if status == tr.FAIL else None, "error": None}
    stamp = (datetime.now(UTC) - age).isoformat(timespec="seconds").replace("+00:00", "Z")
    tr.record_run(batch_state, {"schema": tr.RUN_SCHEMA, "run_id": f"toolcheck-{number}", "finished_at": stamp, "cells": [
        {"server": "server-2", "seat": "reviewer-codex", "role": "reviewer", "family": "openai", "mode": "read-only",
         "tools": {"tests": result}}]}, owner="claude-cto", notify=lambda *_: True)


def test_a_regression_is_served_with_its_change_and_open_case(env) -> None:
    """Defect class: a tool that worked yesterday and fails today looks the same as one that always failed."""
    client, batch_state = env
    _store(batch_state, 1, tr.PASS, timedelta(hours=25))
    _store(batch_state, 2, tr.FAIL, timedelta(hours=1))
    payload = client.get(ROUTE).json()
    assert (payload["status"], payload["open_cases"]) == ("ok", 1)
    assert payload["counts"] == {"pass": 0, "fail": 1, "not_run": 0}
    (cell,) = payload["cells"]
    assert (cell["server"], cell["role"], cell["tool"], cell["change"]) == ("server-2", "reviewer", "tests", "broke")
    assert cell["case_open_since"]


def test_no_run_and_an_overdue_run_never_read_as_healthy(env) -> None:
    """Defect class: the timer stops and the panel keeps showing the last good result as current."""
    client, batch_state = env
    missing = client.get(ROUTE)
    assert (missing.json()["status"], missing.json()["counts"]) == ("unknown", None)
    assert missing.headers["X-Snapshot-State"] == "unavailable"
    _store(batch_state, 1, tr.PASS, timedelta(hours=50))
    late = client.get(ROUTE)
    assert (late.json()["status"], late.headers["X-Snapshot-State"]) == ("stale", "stale")


def test_an_unreadable_case_store_is_unknown_not_clear(env) -> None:
    """Defect class: a damaged case event hides an open incident and the panel shows none open."""
    client, batch_state = env
    _store(batch_state, 1, tr.FAIL, timedelta(hours=1))
    with (batch_state / tr.STATE_DIR / tr.CASES_FILE).open("a", encoding="utf-8") as handle:
        handle.write("{broken\n")
    payload = client.get(ROUTE).json()
    assert (payload["status"], payload["reason_code"], payload["open_cases"]) == ("unknown", "store_unreadable", None)

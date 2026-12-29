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
         "tools": {"tests": result}}], "owner": "claude-cto"}, notify=lambda *_: True)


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


def test_a_damaged_newest_run_is_unknown_until_the_next_one(env) -> None:
    """Defect class: the newest run is cut short and the panel shows the older one, and its cases, as current."""
    client, batch_state = env
    _store(batch_state, 1, tr.PASS, timedelta(hours=1))
    with (batch_state / tr.STATE_DIR / tr.RUNS_FILE).open("a", encoding="utf-8") as handle:
        handle.write("{broken")
    payload = client.get(ROUTE).json()
    assert (payload["status"], payload["reason_code"], payload["open_cases"]) == ("unknown", "newest_run_unreadable", None)
    _store(batch_state, 2, tr.FAIL, timedelta(minutes=1))
    payload = client.get(ROUTE).json()
    assert (payload["status"], payload["open_cases"], payload["unreadable_rows"]) == ("ok", 1, 1)


def test_out_of_order_older_pass_does_not_hide_newer_failure(env) -> None:
    """Defect class: an earlier-finished pass appended after a newer failure hides the failure on Monitor."""
    client, batch_state = env
    _store(batch_state, 2, tr.FAIL, timedelta(minutes=10))
    _store(batch_state, 1, tr.PASS, timedelta(minutes=20))
    payload = client.get(ROUTE).json()
    assert (payload["status"], payload["open_cases"]) == ("ok", 1)
    assert payload["counts"] == {"pass": 0, "fail": 1, "not_run": 0}
    assert payload["run_id"] == "toolcheck-2"


def test_missing_test_runner_cannot_publish_its_bracketed_mount_name(env) -> None:
    """Defect class: the interpreter diagnostic exposes its first directory in history and on Monitor."""
    client, batch_state = env
    call = tr.Call("shell", "python -m pytest", "'/[private]/bin/python': No module named pytest", False)
    tools = tr.judge(["tests"], [call], "probe", "done")
    tr.record_run(batch_state, {
        "schema": tr.RUN_SCHEMA, "run_id": "toolcheck-1", "finished_at": datetime.now(UTC).isoformat(),
        "cells": [{"server": "main", "seat": "writer", "role": "writer", "family": "openai",
                   "mode": "workspace-write", "tools": tools}], "owner": "claude-cto",
    }, notify=lambda *_: True)
    assert "private" not in (batch_state / tr.STATE_DIR / tr.RUNS_FILE).read_text()
    (cell,) = client.get(ROUTE).json()["cells"]
    assert (cell["status"], cell["error"]) == (tr.FAIL, "<path>")


def test_unmeasured_cells_open_no_case_and_report_last_measured_day_or_none(env) -> None:
    """Defect class: unmeasured runs open bogus cases or hide when a cell was last measured."""
    client, batch_state = env
    _store(batch_state, 2, tr.NOT_RUN, timedelta(minutes=10))
    _store(batch_state, 1, tr.NOT_RUN, timedelta(minutes=20))
    payload = client.get(ROUTE).json()
    assert (payload["run_id"], payload["open_cases"]) == ("toolcheck-2", 0)
    assert payload["cells"][0]["status"] == tr.NOT_RUN
    assert payload["cells"][0]["case_open_since"] is None
    assert payload["cells"][0]["last_measured_at"] is None


def test_failure_followed_by_misses_stays_open_with_last_measured_timestamp(env) -> None:
    """Defect class: misses after a failure close its case on Monitor or drop the last measurement timestamp."""
    client, batch_state = env
    _store(batch_state, 1, tr.FAIL, timedelta(hours=50))
    _store(batch_state, 2, tr.NOT_RUN, timedelta(hours=25))
    _store(batch_state, 3, tr.NOT_RUN, timedelta(hours=1))
    payload = client.get(ROUTE).json()
    fail_stamp = tr.read_runs(batch_state).runs[0]["finished_at"]
    assert (payload["run_id"], payload["open_cases"]) == ("toolcheck-3", 1)
    (cell,) = payload["cells"]
    assert cell["status"] == tr.NOT_RUN
    assert cell["case_open_since"] == fail_stamp
    assert cell["last_measured_at"] == fail_stamp


def test_home_page_tool_summary_separates_failed_and_unmeasured_tools() -> None:
    """Defect class (AC-03): the home page conflates failed tools with unmeasured cells or drops last measured day."""
    import json
    import re
    import subprocess

    from lu_machinery.common.repo_root import machinery_path

    html = machinery_path("api/dashboards/index.html").read_text(encoding="utf-8")
    m_day = re.search(r"function toolMeasuredDay\([\s\S]*?\n\}", html)
    m_render = re.search(r"const TOOL_STATUS[\s\S]*?function renderTools\([\s\S]*?\n\}", html)
    assert m_day and m_render
    payload = {
        "status": "ok",
        "open_cases": 4,
        "counts": {"fail": 4, "not_run": 40, "pass": 32},
        "cells": [
            {"server": "main", "seat": "writer-codex", "role": "writer", "tool": "tests", "status": "fail",
             "change": "broke", "case_open_since": "2026-12-26T05:00:00Z", "last_measured_at": "2026-12-29T05:00:00Z",
             "reason": "tool_failed", "error": "boom"},
            {"server": "main", "seat": "reviewer-claude", "role": "reviewer", "tool": "github", "status": "not_run",
             "change": "not_measured", "case_open_since": None, "last_measured_at": None,
             "reason": "not_checked:MODEL_HEADROOM", "error": "held"},
            {"server": "peer-1", "seat": "reviewer-codex", "role": "reviewer", "tool": "tests", "status": "not_run",
             "change": "not_measured", "case_open_since": None, "last_measured_at": "2026-12-27T05:00:00Z",
             "reason": "not_checked:load_above_aim", "error": "busy"},
        ],
    }
    script = (
        "const escapeHtml = s => String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/\"/g,'&quot;');\n"
        "const toDate = v => { if (!v) return null; const d = new Date(v); return Number.isNaN(d.getTime()) ? null : d; };\n"
        "const utc = v => v;\n"
        "const unknown = r => `<p>unknown: ${r}</p>`;\n"
        + m_render.group(0) + "\n"
        + f"process.stdout.write(renderTools({json.dumps(payload)}));\n"
    )
    rendered = subprocess.check_output(["node", "-e", script], text=True, timeout=30)
    assert "4 failed tools (4 open cases)" in rendered
    assert "40 unmeasured (not a pass)" in rendered
    assert "32 working" in rendered
    assert "last measured: never" in rendered
    assert "last measured: 2026-12-27" in rendered

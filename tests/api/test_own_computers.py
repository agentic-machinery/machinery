"""Owner-computer reports as observed through the Fleet seats route."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lu_machinery.api import fleet_router, own_computers
from lu_machinery.api.main import create_app
from lu_machinery.api.monitor_context import fixture_context
from lu_machinery.api.product_contribution import EMPTY


def _report(session: str, now: datetime, **fields: Any) -> dict[str, Any]:
    return {
        "schema": "own-report.v1", "computer": "own-mac", "received": now.isoformat(),
        "tool": "claude", "session": session, "state": "open", "model": "claude-opus-5-6",
        "account": "a", "project": "shop", "start": now.isoformat(), "end": now.isoformat(),
        "input": 11, "output": 44, "cache_read": 33, "cache_write": 22, "tool_calls": 2, "errors": 1,
        **fields,
    }


def _write(path: Path, *reports: dict[str, Any]) -> None:
    with path.open("ab") as output:
        for report in reports:
            output.write(json.dumps(report).encode() + b"\n")


@pytest.fixture
def reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, Path]:
    app = create_app(fixture_context(tmp_path), product=EMPTY, snapshot_mode="snapshot")
    monkeypatch.setattr(fleet_router, "_plane_root", lambda _ctx: tmp_path)
    directory = tmp_path / "external-reports"
    directory.mkdir()
    return TestClient(app), directory


def _snapshot(client: TestClient) -> dict[str, Any]:
    response = client.get("/api/fleet/seats?view=own-computers")
    assert response.status_code == 200
    return response.json()["own_computers"]


def test_last_session_report_wins_across_rotation_and_usage_stays_attributed(reports: tuple[TestClient, Path]) -> None:
    """Defect class: periodic totals are added twice, or usage crosses a computer, tool, project or window boundary."""
    client, directory = reports
    now = datetime.now(UTC)
    older = now - timedelta(days=1)
    _write(directory / "own-mac.1.jsonl",
           _report("shared", older, input=4),
           _report("closed", older, project="infra", account="unknown", state="ended"),
           _report("outside-window", now - timedelta(days=8), input=900))
    _write(directory / "own-mac.jsonl",
           _report("shared", now - timedelta(seconds=2), input=8),
           _report("shared", now, state="ended"),
           _report("shared", now, tool="codex", model="gpt-6.2-sol", input=17))
    _write(directory / "own-windows.jsonl",
           _report("shared", now, computer="own-windows", project="docs", input=19))

    snapshot = _snapshot(client)
    mac, windows = snapshot["computers"]
    groups = {(row["tool"], row["project"]): row for row in mac["usage"]}
    assert groups.keys() == {("claude", "shop"), ("claude", "infra"), ("codex", "shop")}
    assert groups["claude", "shop"] == {
        "tool": "claude", "model": "claude-opus-5-6", "account": "a", "project": "shop", "sessions": 1,
        "input": 11, "output": 44, "cache_read": 33, "cache_write": 22, "tool_calls": 2, "errors": 1,
    }
    assert windows["usage"][0]["project"] == "docs"
    assert windows["usage"][0]["input"] == 19
    assert snapshot["accounts"]["claude:a"] == {"input": 30, "output": 88, "cache_read": 66, "cache_write": 44}
    assert snapshot["accounts"]["codex:a"]["input"] == 17
    assert "claude:unknown" not in snapshot["accounts"]


def test_start_and_end_are_visible_and_silence_uses_server_receipt(reports: tuple[TestClient, Path]) -> None:
    """Defect class: a new report waits for a new snapshot process, an ended session stays open, or client clock drives liveness."""
    client, directory = reports
    now = datetime.now(UTC)
    path = directory / "own-mac.jsonl"
    _write(path, _report("sleeping", now - timedelta(hours=1), project="sleeping", end=now.isoformat()))
    assert _snapshot(client)["computers"][0]["sessions"][0]["state"] == "no_news"
    _write(path, _report("new", now, project="new", end=(now - timedelta(days=2)).isoformat()))
    sessions = _snapshot(client)["computers"][0]["sessions"]
    assert [(row["project"], row["state"]) for row in sessions] == [("new", "open"), ("sleeping", "no_news")]
    _write(path, _report("new", now, project="new", state="ended"))
    assert {row["project"]: row["state"] for row in _snapshot(client)["computers"][0]["sessions"]} == {
        "new": "ended", "sleeping": "no_news",
    }


def test_missing_unreadable_and_broken_reports_do_not_become_zero_usage(reports: tuple[TestClient, Path]) -> None:
    """Defect class: a failed computer hides valid peer data or fabricates zero usage."""
    client, directory = reports
    assert [row["availability"] for row in _snapshot(client)["computers"]] == ["missing", "missing"]
    (directory / "own-windows.jsonl").mkdir()
    mac = directory / "own-mac.jsonl"
    mac.write_bytes(b"{broken\n")
    _write(mac, _report("invalid", datetime.now(UTC), input=True),
           _report("valid", datetime.now(UTC), tool="codex"))
    snapshot = _snapshot(client)
    assert [row["availability"] for row in snapshot["computers"]] == ["partial", "unavailable"]
    assert snapshot["accounts"] == {"codex:a": {"input": 11, "output": 44, "cache_read": 33, "cache_write": 22}}


def test_report_caps_keep_the_newest_tail_and_aggregate_beyond_display_rows(
    reports: tuple[TestClient, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: clipping takes the oldest reports or display clipping drops known account tokens."""
    client, directory = reports
    now = datetime.now(UTC)
    mac = directory / "own-mac.jsonl"
    _write(mac, _report("clipped", now, input=900))
    prefix_size = mac.stat().st_size
    _write(mac, _report("first", now - timedelta(seconds=1), project="infra"), _report("last", now))
    monkeypatch.setattr(own_computers, "_MAX_FILE_BYTES", mac.stat().st_size - prefix_size + 1)
    monkeypatch.setattr(fleet_router, "MAX_DETAIL_ROWS", 1)

    snapshot = _snapshot(client)
    computer = snapshot["computers"][0]
    assert computer["availability"] == "partial"
    assert computer["usage_truncated"] and computer["sessions_truncated"]
    assert [row["project"] for row in computer["sessions"]] == ["shop"]
    assert len(computer["usage"]) == 1
    assert snapshot["accounts"]["claude:a"]["input"] == 22

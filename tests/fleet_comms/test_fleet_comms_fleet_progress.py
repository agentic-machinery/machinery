"""Tests for fleet progress (private #670 AC-PROGRESS)."""

from __future__ import annotations

import io
import json
import urllib.request
from pathlib import Path

import pytest

from lu_machinery.fleet_comms import cli


def test_fleet_progress_payload_surfaces_idle_and_dispatch_exceptions(tmp_path: Path) -> None:
    store = tmp_path / "idle_settle" / "events.jsonl"
    store.parent.mkdir(parents=True)
    idle_events = [
        {
            "schema": "fleet-idle-settle-event.v1",
            "outcome": "missing_action",
            "eligible": True,
        },
        {
            "schema": "fleet-idle-settle-event.v1",
            "outcome": "disposed",
            "eligible": True,
            "disposition": "no_ready_work",
            "disposition_honest": False,
        },
        {
            "schema": "fleet-idle-settle-event.v1",
            "outcome": "invalid_disposition",
            "eligible": True,
        },
    ]
    # /active never returns terminal statuses — inject stale running instead.
    delegate_active = {
        "available": True,
        "payload": {
            "total": 2,
            "tasks": [
                {
                    "task_id": "hung-review",
                    "agent": "agy",
                    "status": "running",
                    "age_s": 7200,
                },
                {
                    "task_id": "fresh",
                    "agent": "codex",
                    "status": "running",
                    "age_s": 30,
                },
            ]
        },
    }
    delegate_failed = {
        "available": True,
        "payload": {
            "total": 1,
            "tasks": [
                {"task_id": "review-x", "agent": "agy", "status": "failed"},
            ]
        },
    }

    payload = cli.fleet_progress_payload(
        repo_root=tmp_path,
        idle_store=store,
        idle_events=idle_events,
        delegate_active=delegate_active,
        delegate_failed=delegate_failed,
        stale_active_age_s=3600,
    )

    assert payload["ac"] == "AC-PROGRESS"
    assert payload["idle_settle"]["missing_action"] == 1
    assert payload["idle_settle"]["dishonest"] == 1
    assert payload["idle_settle"]["invalid_disposition"] == 1
    assert "work_next" not in payload
    assert payload["delegate"]["failed_tasks"] == [
        {"task_id": "review-x", "agent": "agy", "status": "failed"}
    ]
    assert payload["delegate"]["stale_active"] == [
        {
            "task_id": "hung-review",
            "agent": "agy",
            "status": "running",
            "age_s": 7200.0,
        }
    ]
    kinds = {e["kind"] for e in payload["exceptions"]}
    assert "idle_settle_missing_action" in kinds
    assert "idle_settle_dishonest" in kinds
    assert "idle_settle_invalid_disposition" in kinds
    assert "work_queue" not in kinds
    assert "delegate_failed" in kinds
    assert "delegate_stale_active" in kinds
    assert payload["exception_count"] == 5


def test_fleet_progress_fail_open_when_monitor_down(tmp_path: Path) -> None:
    payload = cli.fleet_progress_payload(
        repo_root=tmp_path,
        idle_store=tmp_path / "missing.jsonl",
        idle_events=[],
        delegate_active={"available": False, "reason": "TimeoutError"},
        delegate_failed={"available": False, "reason": "TimeoutError"},
    )
    assert payload["delegate"]["active_available"] is False
    assert payload["delegate"]["failed_available"] is False
    assert payload["delegate"]["active_reason"] == payload["delegate"]["failed_reason"] == "TimeoutError"
    assert payload["exceptions"] == [
        {"kind": "delegate_active_unavailable", "reason": "TimeoutError"},
        {"kind": "delegate_failed_unavailable", "reason": "TimeoutError"},
    ]
    assert payload["exception_count"] == 2


def test_progress_cli_only_reads_delegates_and_keeps_partial_failures(tmp_path, monkeypatch, capsys):
    """The normal path must not silently fetch a ranked queue or hide stale or truncated input."""
    calls = []

    def fetch(request, timeout):
        calls.append(request.full_url)
        active = request.full_url.endswith("/active")
        data = {"total": 1 if active else 23, "tasks": [
            {"task_id": "hung" if active else "broken", "age_s": 3700, "status": "running" if active else "failed"}
        ]}
        response = io.BytesIO(json.dumps(data).encode())
        response.headers = {"X-Snapshot-State": "stale" if active else "fresh"}
        return response

    monkeypatch.setattr(urllib.request, "urlopen", fetch)
    store = tmp_path / "events.jsonl"
    store.write_text('{"outcome":"missing_action"}\n')
    assert cli.main(["fleet", "progress", "--idle-store", str(store), "--monitor-url", "http://monitor.test"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert calls == [
        "http://monitor.test/api/delegate/active",
        "http://monitor.test/api/delegate/tasks?status=failed&limit=20",
    ]
    assert "work_next" not in payload
    assert payload["delegate"]["active_reason"] == "stale"
    assert payload["delegate"]["failed_reason"] == "truncated"
    assert payload["delegate"]["active_available"] is payload["delegate"]["failed_available"] is False
    assert {row["kind"] for row in payload["exceptions"]} == {
        "delegate_active_unavailable", "delegate_failed_unavailable", "delegate_failed",
        "delegate_stale_active", "idle_settle_missing_action",
    }


@pytest.mark.parametrize(("data", "reason"), [
    (b"", "JSONDecodeError"),
    (b"[]", "non_object_json"),
    (b'{"tasks": null}', "missing_tasks"),
    (b'{"tasks":[]}', "invalid_total"),
    (b'{"total":1,"tasks":[{}]}', "invalid_task"),
    (b"\xff", "UnicodeDecodeError"),
])
def test_progress_cli_unreadable_delegate_is_unknown_not_empty(tmp_path, monkeypatch, capsys, data, reason):
    def fetch(request, timeout):
        if request.full_url.endswith("/active"):
            raise TimeoutError
        response = io.BytesIO(data)
        response.headers = {"X-Snapshot-State": "fresh"}
        return response

    monkeypatch.setattr(urllib.request, "urlopen", fetch)
    assert cli.main(["fleet", "progress", "--repo-root", str(tmp_path), "--monitor-url", "http://monitor.test"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["delegate"]["active_reason"] == "TimeoutError"
    assert payload["delegate"]["failed_available"] is False
    assert payload["delegate"]["failed_reason"] == reason
    assert any(row["kind"] == "delegate_failed_unavailable" for row in payload["exceptions"])


@pytest.mark.parametrize("reason", ["missing", "unreadable", "malformed", None])
def test_idle_store_coverage_distinguishes_empty_from_missing_unreadable_and_partial(tmp_path, reason):
    store = tmp_path / "events.jsonl"
    if reason == "unreadable":
        store.mkdir()
    elif reason == "malformed":
        store.write_bytes(b'\xff\n{"outcome":"missing_action"}\n{"opportunity_seconds_since_prev":[],"outcome":"silent"}\n')
    elif reason is None:
        store.touch()
    empty = {"available": True, "payload": {"tasks": [], "total": 0}}
    payload = cli.fleet_progress_payload(idle_store=store, delegate_active=empty, delegate_failed=empty)
    assert payload["idle_settle"]["available"] is (reason is None)
    assert payload["idle_settle"]["reason"] == reason
    if reason == "malformed":
        assert payload["idle_settle"]["missing_action"] == 1
    if reason:
        assert {"kind": "idle_settle_unavailable", "reason": reason} in payload["exceptions"]
    else:
        assert payload["exception_count"] == 0


def test_invalid_active_age_does_not_hide_other_stale_tasks(tmp_path):
    payload = cli.fleet_progress_payload(
        repo_root=tmp_path, idle_events=[],
        delegate_active={"available": True, "payload": {"total": 3, "tasks": [
            {"task_id": "missing"}, {"task_id": "broken", "age_s": "unknown"}, {"task_id": "old", "age_s": 3600},
        ]}},
        delegate_failed={"available": True, "payload": {"total": 0, "tasks": []}},
    )
    assert payload["delegate"]["active_reason"] == "invalid_age"
    assert [task["task_id"] for task in payload["delegate"]["stale_active"]] == ["old"]

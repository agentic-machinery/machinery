"""Tests for GET /api/state/seat/v1?seat=<name> (Part A PR 2, AC-02, #3584)."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lu_machinery.api import (
    delegate_router,
    fleet_router,
    fleet_workers_router,
    git_hygiene_router,
    journal_router,
    orient_steering,
    page_life_router,
    seat_view,
    snapshot_store,
    subscriptions,
    telemetry_router,
)
from lu_machinery.api.main import create_app
from lu_machinery.api.monitor_context import MonitorContext, fixture_context
from lu_machinery.api.state_helpers import cache_set, ctx_scoped_ttl_key
from lu_machinery.control_plane import storage

_NOW = datetime(2026, 12, 25, 17, 39, tzinfo=UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _seed_comms_db(root: Path) -> Path:
    db = root / "comms.sqlite3"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "CREATE TABLE authority_deliveries "
            "(delivery_id TEXT, message_id TEXT, recipient TEXT, state TEXT, created_at TEXT)"
        )
        conn.execute("CREATE TABLE comms_messages (message_id TEXT, sender TEXT, kind TEXT)")
        conn.executemany(
            "INSERT INTO authority_deliveries VALUES (?, ?, ?, ?, ?)",
            [
                ("d1", "message_" + "a" * 32, "claude-cto", "queued", _iso(_NOW - timedelta(minutes=8))),
                ("d2", "message_" + "b" * 32, "claude-cto", "running", _iso(_NOW - timedelta(minutes=3))),
                ("d3", "message_" + "c" * 32, "claude-cto", "acknowledged", _iso(_NOW - timedelta(minutes=20))),
                ("d4", "message_" + "d" * 32, "codex-infra", "queued", _iso(_NOW - timedelta(minutes=5))),
            ],
        )
        conn.executemany(
            "INSERT INTO comms_messages VALUES (?, ?, ?)",
            [
                ("message_" + "a" * 32, "cto-central1", "question"),
                ("message_" + "b" * 32, "codex-infra", "message"),
                ("message_" + "c" * 32, "old-sender", "question"),
                ("message_" + "d" * 32, "claude-cto", "message"),
            ],
        )
        conn.commit()
    return db


def _seed_all_sources(ctx: MonitorContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Populate every stored Monitor reader for deterministic, sub-second seat-view tests."""
    # 1. Accounts (unified verdicts at 25 Dec 2026 17:39 UTC)
    from tests.dispatcher.test_pool_pace import _dec25_snapshot_and_readings

    monkeypatch.setattr(seat_view, "_utc_now", lambda: _NOW)
    monkeypatch.setattr(subscriptions, "agy_accounts_configured", lambda: True)
    snap, readings = _dec25_snapshot_and_readings()
    monkeypatch.setattr(subscriptions, "subscriptions_snapshot", lambda now=None: snap)
    monkeypatch.setattr(subscriptions, "READINGS", readings)

    # 2. Inbox (read-only SQLite)
    comms_root = tmp_path / "batch_state" / "fleet-comms" / "v1"
    comms_root.mkdir(parents=True, exist_ok=True)
    _seed_comms_db(comms_root)
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(comms_root))
    monkeypatch.setattr(storage, "resolve_authority", lambda _store: storage.Authority.SQLITE)

    # 3. Tasks (running, queued, just_ended)
    running_payload = {
        "readable": True,
        "complete": True,
        "queue_readable": True,
        "unseen_servers": [],
        "server_reports": [],
        "total": 2,
        "waiting": 1,
        "items": [
            {
                "task_id": "cto-central1",
                "state": "working",
                "agent": "agy",
                "model": "gemini-4-neon-high",
                "repository": "machinery",
                "title": "Seat view",
                "server": "host-peer",
                "started_at": _iso(_NOW - timedelta(minutes=20)),
                "limits": [],
                "depth": 0,
            },
            {
                "task_id": "codex-infra-1",
                "state": "working",
                "agent": "codex",
                "model": "gpt-6.2-sol",
                "repository": "machinery",
                "title": "Infra job",
                "server": "main",
                "started_at": _iso(_NOW - timedelta(minutes=10)),
                "limits": [],
                "depth": 0,
            },
            {
                "task_id": "cto-queued-1",
                "state": "waiting",
                "agent": "claude",
                "model": "claude-opus-5-6",
                "repository": "machinery",
                "title": "Queued job",
                "server": None,
                "started_at": _iso(_NOW - timedelta(minutes=2)),
                "limits": ["load"],
                "depth": 0,
            },
        ],
    }
    ended_payload = {
        "readable": True,
        "complete": True,
        "read_at": _iso(_NOW),
        "window_hours": 12,
        "other_servers": [],
        "total": 1,
        "failed": 1,
        "items": [
            {
                "task_id": "cto-ended-1",
                "result": "failed",
                "code": "timeout",
                "agent": "codex",
                "model": "gpt-6.2-sol",
                "repository": "machinery",
                "title": "Ended failure",
                "ended_at": _iso(_NOW - timedelta(minutes=15)),
            },
            {
                "task_id": "codex-infra-0",
                "result": "finished",
                "code": None,
                "agent": "codex",
                "model": "gpt-6.2-sol",
                "repository": "machinery",
                "title": "Infra done",
                "ended_at": _iso(_NOW - timedelta(minutes=30)),
            },
        ],
    }

    def fake_stored_work(_ctx: MonitorContext, which: tuple[str]) -> tuple[dict[str, Any], float] | None:
        if which == fleet_workers_router.RUNNING_WORK:
            return running_payload, 5.0
        if which == fleet_workers_router.ENDED_WORK:
            return ended_payload, 5.0
        return None

    monkeypatch.setattr(fleet_workers_router, "stored_work", fake_stored_work)

    class _FakeActive:
        def read_stored(self, *, wake: bool = False) -> tuple[dict[str, Any], float]:
            del wake
            return (
                {
                    "tasks": [
                        {"task_id": "cto-central1", "agent": "agy", "parent_task_id": "claude-cto"},
                        {"task_id": "codex-infra-1", "agent": "codex", "parent_task_id": "codex-infra"},
                    ],
                },
                3.0,
            )

    monkeypatch.setattr(delegate_router, "active_snapshot", lambda _ctx: _FakeActive())

    # 4. Pull requests
    pr_payload = {
        "status": "ok",
        "observed_at": _iso(_NOW - timedelta(seconds=20)),
        "repositories": [
            {
                "key": "machinery",
                "repository": "agentic-machinery/machinery",
                "private": False,
                "status": "ok",
                "pull_requests": [
                    {
                        "number": 3590,
                        "title": "Unify account verdicts",
                        "url": "https://github.com/agentic-machinery/machinery/pull/3590",
                        "task_reference": "cto-central1",
                        "draft": False,
                        "created_at": _iso(_NOW - timedelta(minutes=40)),
                        "ci": "success",
                        "review": "success",
                        "merge_state": "clean",
                        "queue": {"position": 2, "state": "queued"},
                    },
                    {
                        "number": 3599,
                        "title": "Infra fix",
                        "url": "https://github.com/agentic-machinery/machinery/pull/3599",
                        "task_reference": "codex-infra-1",
                        "draft": False,
                        "created_at": _iso(_NOW - timedelta(minutes=25)),
                        "ci": "failure",
                        "review": "pending",
                        "merge_state": "blocked",
                        "queue": None,
                    },
                ],
            }
        ],
    }
    monkeypatch.setattr(
        git_hygiene_router,
        "stored_pull_requests",
        lambda _ctx, schedule_refresh=False: (pr_payload, 20.0),
    )

    # 5. Pages with missing steps
    pages_snapshot = {
        "availability": "ok",
        "generated_at": _iso(_NOW - timedelta(seconds=30)),
        "pages": {
            "a1/lesson-01": {
                "kind": "a1",
                "kind_title": "A1 Course",
                "slug": "lesson-01",
                "title": "Lesson 1",
                "url": "/a1/lesson-01",
                "published": True,
                "missing_steps": ["audio_check"],
                "invalid_steps": [],
                "attention_steps": ["audio_check"],
                "missing_count": 1,
                "invalid_count": 0,
                "done_count": 3,
                "total_steps": 4,
                "next_action": "Record audio check",
                "waiting_for": "owner",
                "steps": [],
            },
            "a1/lesson-02": {
                "kind": "a1",
                "kind_title": "A1 Course",
                "slug": "lesson-02",
                "title": "Lesson 2",
                "url": "/a1/lesson-02",
                "published": True,
                "missing_steps": [],
                "invalid_steps": [],
                "attention_steps": [],
                "missing_count": 0,
                "invalid_count": 0,
                "done_count": 4,
                "total_steps": 4,
                "next_action": None,
                "waiting_for": None,
                "steps": [],
            },
        },
    }
    monkeypatch.setattr(
        page_life_router,
        "stored_snapshot",
        lambda _ctx, schedule_refresh=False: (pages_snapshot, 30.0),
    )

    # 6. Owner questions
    owner_payload = {
        "availability": "available",
        "observed_at": _iso(_NOW - timedelta(seconds=10)),
        "as_of": _iso(_NOW - timedelta(seconds=10)),
        "total": 1,
        "items": [
            {
                "id": "ow-1",
                "lane": "cto",
                "what": "Approve rollout",
                "since": _iso(_NOW - timedelta(hours=2)),
                "blocks": {"public": [], "withheld_count": 0},
                "links": [],
            }
        ],
    }
    monkeypatch.setattr(journal_router, "stored_owner_waits", lambda _ctx: owner_payload)

    # 7. Servers (load and disk of both servers)
    servers_payload = {
        "availability": "ok",
        "reason": None,
        "generated_at": _iso(_NOW),
        "result": {
            "servers": [
                {
                    "server_key": "main",
                    "label": "Main server",
                    "source_job": "node",
                    "host_id": "host-teacher",
                    "scrape_state": "up",
                    "observed_at": _iso(_NOW - timedelta(seconds=10)),
                    "load_1m": 3.2,
                    "load_5m": 2.8,
                    "cpus": 16,
                    "memory": {"total_bytes": 64_000_000_000, "avail_bytes": 32_000_000_000, "used_pct": 50.0},
                    "disk_root": {"total_bytes": 500_000_000_000, "avail_bytes": 250_000_000_000, "used_pct": 50.0},
                },
                {
                    "server_key": "second",
                    "label": "Second server",
                    "source_job": "node_remote",
                    "host_id": "host-peer",
                    "scrape_state": "up",
                    "observed_at": _iso(_NOW - timedelta(seconds=12)),
                    "load_1m": 1.6,
                    "load_5m": 1.4,
                    "cpus": 16,
                    "memory": {"total_bytes": 64_000_000_000, "avail_bytes": 48_000_000_000, "used_pct": 25.0},
                    "disk_root": {"total_bytes": 500_000_000_000, "avail_bytes": 350_000_000_000, "used_pct": 30.0},
                },
            ]
        },
    }
    cache_set(ctx_scoped_ttl_key(ctx, "seat-view", "servers"), servers_payload)


def test_seat_view_returns_all_seven_sections_under_one_second(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (AC-02, #3584): /api/state/seat/v1 omits a required section, disagrees with
    pool_pace.account_verdict, or exceeds the 1-second latency budget."""
    ctx = fixture_context(tmp_path)
    _seed_all_sources(ctx, tmp_path, monkeypatch)
    app = create_app(ctx, disable_background_loops=True)

    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        t0 = time.monotonic()
        resp = client.get("/api/state/seat/v1?seat=claude-cto")
        elapsed = time.monotonic() - t0

    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    assert elapsed < 1.0, f"seat view took {elapsed:.3f}s (>= 1s)"

    data = resp.json()
    assert data["schema"] == "state-seat.v1"
    assert data["seat"] == "claude-cto"
    assert data["elapsed_ms"] < 1000.0
    assert data["unknown"] == []

    # 1. Accounts: unified verdicts match 25 Dec 17:39 UTC replay.
    accts = {row["pool"]: row for row in data["accounts"]["items"]}
    assert accts["claude:b"]["verdict"] == "too_slow"
    assert round(accts["claude:b"]["projected_expire_pct"]) == 31
    assert accts["codex:b"]["verdict"] == "too_slow"
    assert round(accts["codex:b"]["projected_expire_pct"]) == 13
    assert accts["agy:gemini"]["verdict"] == "ok"
    assert accts["agy:gemini"]["full_speed"] is True
    assert accts["agy:gemini"]["held_by_line"] is False

    # 2. Inbox: 2 unread (1 question from cto-central1, 1 message from codex-infra); acknowledged excluded.
    assert data["inbox"]["state"] == "fresh"
    assert data["inbox"]["unread_count"] == 2
    assert data["inbox"]["questions_waiting"] == 1
    assert data["inbox"]["waiting_senders"] == ["cto-central1", "codex-infra"]

    # 3. Tasks: CTO sees fleet scope (2 running, 1 queued, 2 ended with 1 failed).
    assert data["tasks"]["scope"] == "fleet"
    assert data["tasks"]["counts"] == {
        "running": 2, "queued": 1, "gone": 0, "unknown": 0, "just_ended": 2, "just_ended_failed": 1,
    }

    # 4. Pull requests: classified by waits_for, failing CI sorted before merge_queue.
    prs = data["pull_requests"]["items"]
    assert len(prs) == 2
    assert prs[0]["number"] == 3599 and prs[0]["waits_for"] == "ci_fix"
    assert prs[1]["number"] == 3590 and prs[1]["waits_for"] == "merge_queue"

    # 5. Pages: only the page with missing steps is included.
    assert data["pages"]["total_with_missing"] == 1
    assert data["pages"]["items"][0]["slug"] == "lesson-01"
    assert data["pages"]["items"][0]["missing_steps"] == ["audio_check"]

    # 6. Owner questions
    assert data["owner_questions"]["total"] == 1
    assert data["owner_questions"]["items"][0]["id"] == "ow-1"

    # 7. Servers: both main and second with load, disk, and live workers.
    srvs = {s["server_key"]: s for s in data["servers"]["items"]}
    assert set(srvs) == {"main", "second"}
    assert srvs["main"]["load_1m"] == 3.2 and srvs["main"]["load_per_cpu"] == 0.2
    assert srvs["main"]["disk_root"]["used_pct"] == 50.0 and srvs["main"]["live_workers"] == 1
    assert srvs["second"]["load_1m"] == 1.6 and srvs["second"]["disk_root"]["used_pct"] == 30.0
    assert srvs["second"]["live_workers"] == 1


def test_gone_and_unrecognized_workers_never_count_as_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing process or a new worker state must not inflate the seat or server workload."""
    ctx = fixture_context(tmp_path)
    _seed_all_sources(ctx, tmp_path, monkeypatch)
    # PeerWork states plus the parent's in_review state added by the fleet collector.
    groups = {
        "running": ("starting", "working", "in_review"),
        "queued": ("waiting", "waiting_gone"),
        "gone": ("gone",),
        "unknown": ("future", None),
    }
    work = fleet_workers_router.stored_work(ctx, fleet_workers_router.RUNNING_WORK)
    assert work is not None
    work[0]["items"] = [
        {"task_id": f"job-{state}", "state": state, "server": "main"}
        for states in groups.values() for state in states
    ]
    view = seat_view.build_seat_view(ctx, seat="claude-cto", now=_NOW)
    tasks = view["tasks"]
    for group, states in groups.items():
        assert [row["task_id"] for row in tasks[group]] == [f"job-{state}" for state in states]
        assert tasks["counts"][group] == len(states)
    assert all(row["state"] == "unknown" for row in tasks["unknown"])
    assert tasks["state"] == "partial"
    assert all(row["live_workers"] is None for row in view["servers"]["items"])

    work[0]["items"] = [row for row in work[0]["items"] if row["state"] not in groups["unknown"]]
    assert seat_view._live_workers_by_server(ctx, _NOW) == {"main": 3}


def test_clean_pr_cannot_enqueue_without_both_successes() -> None:
    """A clean merge alone cannot stand in for CI or a review, even on older stored rows."""
    checks = (None, "expected", "pending", "error", "failure", "success", "future")
    merges = (None, "clean", "behind", "blocked", "dirty", "draft", "has_hooks", "unknown", "unstable")
    for ci, review, merge in product(checks, checks, merges):
        pr = {"ci": ci, "review": review, "merge_state": merge}
        action = seat_view._pr_waits_for(pr)
        assert (action == "enqueue") == (ci == review == "success" and merge == "clean"), pr
        if ci is None:
            assert action in ("ci", "unknown"), pr
        if review is None:
            assert action in ("review", "unknown"), pr
    assert seat_view._pr_waits_for({"merge_state": "clean"}) == "unknown"


def test_seat_view_scopes_inbox_tasks_and_prs_to_non_cto_seat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (#3584): a non-CTO seat leaks other seats' tasks, PRs, or unread mail."""
    ctx = fixture_context(tmp_path)
    _seed_all_sources(ctx, tmp_path, monkeypatch)

    data = seat_view.build_seat_view(ctx, seat="codex-infra", now=_NOW)
    assert data["inbox"]["unread_count"] == 1
    assert data["inbox"]["waiting_senders"] == ["claude-cto"]
    assert data["tasks"]["scope"] == "seat"
    assert [t["task_id"] for t in data["tasks"]["running"]] == ["codex-infra-1"]
    assert data["tasks"]["queued"] == []
    assert [t["task_id"] for t in data["tasks"]["just_ended"]] == ["codex-infra-0"]
    assert data["pull_requests"]["scope"] == "seat"
    assert [pr["number"] for pr in data["pull_requests"]["items"]] == [3599]


def test_seat_view_marks_missing_and_failing_sources_unknown_without_breaking_other_sections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (#3584): a missing, unreadable, or crashing reader fabricates empty/zero
    counts or crashes the whole seat-view response instead of marking only that section unknown."""
    ctx = fixture_context(tmp_path)
    monkeypatch.setattr(fleet_workers_router, "stored_work", lambda _ctx, _which: None)
    monkeypatch.setattr(git_hygiene_router, "stored_pull_requests", lambda _ctx, schedule_refresh=False: None)
    monkeypatch.setattr(page_life_router, "stored_snapshot", lambda _ctx, schedule_refresh=False: None)
    monkeypatch.setattr(journal_router, "stored_owner_waits", lambda _ctx: None)
    monkeypatch.setattr(telemetry_router, "_server_health_reading", lambda _ctx: {
        "availability": "unknown", "reason": "prometheus_unreachable", "generated_at": _iso(_NOW), "result": {"servers": []},
    })

    def boom(_ctx: MonitorContext, **_kwargs: Any) -> Any:
        raise RuntimeError("simulated db outage")

    monkeypatch.setattr(fleet_router, "_read_connection", boom)

    data = seat_view.build_seat_view(ctx, seat="claude-cto", now=_NOW)
    assert data["inbox"]["state"] == "unknown"
    assert "inbox_reader_failed:RuntimeError" in data["inbox"]["reason"]
    assert data["tasks"]["state"] == "unknown" and data["tasks"]["counts"]["running"] is None
    assert data["pull_requests"]["state"] == "unknown" and data["pull_requests"]["total"] is None
    assert data["pages"]["state"] == "unknown" and data["pages"]["total_with_missing"] is None
    assert data["owner_questions"]["state"] == "unknown" and data["owner_questions"]["total"] is None
    assert data["servers"]["state"] == "unknown" and data["servers"]["reason"] == "prometheus_unreachable"
    assert set(data["unknown"]) >= {"inbox", "tasks", "pull_requests", "pages", "owner_questions", "servers"}


def test_seat_view_validates_seat_and_enforces_loopback_guard(tmp_path: Path) -> None:
    """Defect class (#3584): missing/invalid seat returns 500 or forwarded remote request bypasses loopback guard."""
    ctx = fixture_context(tmp_path)
    app = create_app(ctx, disable_background_loops=True)

    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        assert client.get("/api/state/seat/v1").status_code == 400
        assert client.get("/api/state/seat/v1?seat=../bad").status_code == 400
        forwarded = client.get(
            "/api/state/seat/v1?seat=claude-cto",
            headers={"X-Forwarded-For": "203.0.113.10"},
        )
        assert forwarded.status_code == 403


def test_seat_view_serves_populated_sections_in_production_snapshot_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (F1, #3584): in default snapshot mode seat_view reads empty in-process caches
    instead of the SQLite snapshot store, returning unknown for accounts, tasks, PRs, pages, owner_questions, and servers."""
    ctx = fixture_context(tmp_path)
    monkeypatch.setattr(seat_view, "_utc_now", lambda: _NOW)
    comms_root = tmp_path / "batch_state" / "fleet-comms" / "v1"
    comms_root.mkdir(parents=True, exist_ok=True)
    _seed_comms_db(comms_root)
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(comms_root))
    monkeypatch.setattr(storage, "resolve_authority", lambda _store: storage.Authority.SQLITE)

    writer = snapshot_store.SnapshotStoreWriter(snapshot_store.snapshot_db_path(ctx))
    now_ts = _NOW.timestamp()

    def write(
        key: str, payload: dict[str, Any], *, stale_after_s: float = 300.0, age_s: float = 5.0,
    ) -> None:
        writer.write_snapshot(
            key=key,
            status_code=200,
            content_type="application/json",
            body=json.dumps(payload).encode("utf-8"),
            collected_at=now_ts - age_s,
            observed_at=now_ts - age_s,
            stale_after_s=stale_after_s,
        )

    write(
        "routing-budget:dispatch",
        {
            "generated_at": _iso(_NOW),
            "pools": {
                "claude:b": {
                    "status": "cool",
                    "used_pct": 18.0,
                    "used_pct_exact": 18.0,
                    "burn_3h_pct_per_hour": 0.67,
                    "weekly_resets_at": "2026-12-28T22:00:00Z",
                    "window_started_at": "2026-12-21T22:00:00Z",
                    "meter_read_at": _iso(_NOW),
                    "stale": False,
                    "in_flight": 1,
                }
            },
        },
    )
    # Use the real HTTP /active projection (which omits live_by_server, R2-F1).
    write(
        "delegate:active",
        delegate_router._panel_tasks(
            {
                "total": 1,
                "tasks": [{"task_id": "fix-queue-3601", "agent": "codex", "owner": "codex-infra", "status": "running"}],
            }
        ),
    )
    write(
        "delegate:tasks:all:500",
        delegate_router._panel_tasks(
            {
                "total": 1,
                "tasks": [{"task_id": "fix-queue-3602", "agent": "codex", "owner": "codex-infra", "status": "failed"}],
            }
        ),
    )
    # Write monitor:brief:v1 aged 100 s (< bound_s=180 s, R2-F2) with an unconfirmed title (R2-F3).
    write(
        "monitor:brief:v1",
        {
            "running": {
                "state": "fresh",
                "age_s": 5.0,
                "bound_s": 180,
                "waiting": 1,
                "items": [
                    {
                        "task_id": "fix-queue-3601",
                        "state": "working",
                        "agent": "codex",
                        "model": "gpt-6.2-sol",
                        "repository": "machinery",
                        "title": "Fix queue",
                        "server": "main",
                        "started_at": _iso(_NOW - timedelta(minutes=5)),
                        "limits": [],
                    }
                ],
            },
            "ended": {
                "state": "fresh",
                "age_s": 5.0,
                "bound_s": 180,
                "window_hours": 12,
                "items": [
                    {
                        "task_id": "fix-queue-3602",
                        "result": "failed",
                        "code": "timeout",
                        "agent": "codex",
                        "model": "gpt-6.2-sol",
                        "repository": "machinery",
                        "title": "Ended queue fix",
                        "ended_at": _iso(_NOW - timedelta(minutes=10)),
                    }
                ],
            },
        },
        stale_after_s=180.0,
        age_s=100.0,
    )
    write(
        "git:pull-requests",
        {
            "status": "ok",
            "observed_at": _iso(_NOW - timedelta(seconds=10)),
            "repositories": [
                {
                    "key": "machinery",
                    "repository": "agentic-machinery/machinery",
                    "private": False,
                    "status": "ok",
                    "pull_requests": [
                        {
                            "number": 3604,
                            "title": "Seat view",
                            "url": "https://github.com/agentic-machinery/machinery/pull/3604",
                            "task_reference": "fix-queue-3601",
                            "draft": False,
                            "created_at": _iso(_NOW - timedelta(minutes=15)),
                            "ci": "success",
                            "review": "success",
                            "merge_state": "clean",
                            "queue": None,
                        }
                    ],
                }
            ],
        },
    )
    write(
        "state:pages:v1",
        {
            "availability": "ok",
            "generated_at": _iso(_NOW - timedelta(seconds=10)),
            "pages": {
                "a1/lesson-01": {
                    "kind": "a1",
                    "slug": "lesson-01",
                    "title": "Lesson 1",
                    "url": "/a1/lesson-01",
                    "missing_steps": ["audio_check"],
                    "invalid_steps": [],
                    "attention_steps": ["audio_check"],
                    "steps": [],
                }
            },
        },
    )
    write(
        "owner-waits:default",
        {
            "availability": "available",
            "observed_at": _iso(_NOW - timedelta(seconds=10)),
            "as_of": _iso(_NOW - timedelta(seconds=10)),
            "total": 1,
            "items": [
                {
                    "id": "ow-9",
                    "lane": "cto",
                    "what": "Decide rollout",
                    "since": _iso(_NOW - timedelta(hours=1)),
                    "blocks": {"public": [], "withheld_count": 0},
                    "links": [],
                }
            ],
        },
    )
    # Write telemetry:servers:trusted aged 118 s with samples 25 s older (total 143 s < stale_after_s=360 s, R2-F2).
    write(
        "telemetry:servers:trusted",
        {
            "availability": "ok",
            "reason": None,
            "generated_at": _iso(_NOW - timedelta(seconds=118)),
            "result": {
                "servers": [
                    {
                        "server_key": "main",
                        "label": "Main server",
                        "host_id": "host-teacher",
                        "scrape_state": "up",
                        "observed_at": _iso(_NOW - timedelta(seconds=143)),
                        "load_1m": 2.0,
                        "load_5m": 1.8,
                        "cpus": 16,
                        "memory": {"total_bytes": 100, "avail_bytes": 50, "used_pct": 50.0},
                        "disk_root": {"total_bytes": 100, "avail_bytes": 60, "used_pct": 40.0},
                    },
                    {
                        "server_key": "second",
                        "label": "Second server",
                        "host_id": "host-peer",
                        "scrape_state": "up",
                        "observed_at": _iso(_NOW - timedelta(seconds=140)),
                        "load_1m": 1.0,
                        "load_5m": 1.0,
                        "cpus": 16,
                        "memory": {"total_bytes": 100, "avail_bytes": 70, "used_pct": 30.0},
                        "disk_root": {"total_bytes": 100, "avail_bytes": 75, "used_pct": 25.0},
                    },
                ]
            },
        },
        stale_after_s=360.0,
        age_s=118.0,
    )
    write(
        "ops:disk",
        {
            "status": "ok",
            "servers": [
                {
                    "server": "host-teacher",
                    "status": "ok",
                    "census_at": _iso(_NOW - timedelta(minutes=5)),
                    "filesystems": [{"filesystem": "root", "used_bytes": 40, "size_bytes": 100, "complete": True}],
                }
            ],
        },
    )

    app = create_app(ctx, snapshot_mode="snapshot", collector_mode="external", disable_background_loops=True)
    with TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as client:
        resp = client.get("/api/state/seat/v1?seat=claude-cto")
        assert resp.status_code == 200
        data = resp.json()
        assert data["unknown"] == []
        assert data["stale"] == []
        assert data["accounts"]["items"][0]["verdict"] == "too_slow"
        assert round(data["accounts"]["items"][0]["projected_expire_pct"]) == 31
        assert data["tasks"]["state"] == "fresh"
        assert data["tasks"]["counts"]["running"] == 1
        assert data["tasks"]["counts"]["just_ended_failed"] == 1
        # R2-F3: without a visibility proof, task title and repository from stored brief are withheld.
        assert data["tasks"]["running"][0]["title"] is None
        assert data["tasks"]["running"][0]["repository"] is None
        assert data["pull_requests"]["total"] == 1
        assert data["pull_requests"]["items"][0]["waits_for"] == "enqueue"
        assert data["pages"]["total_with_missing"] == 1
        assert data["owner_questions"]["total"] == 1
        assert data["servers"]["state"] == "fresh"
        srvs = {s["server_key"]: s for s in data["servers"]["items"]}
        assert srvs["main"]["disk_census"] is not None
        assert srvs["main"]["live_workers"] == 1
        assert srvs["second"]["live_workers"] == 0

        # Non-CTO seat (codex-infra) matches non-prefixed task IDs via delegate:active + delegate:tasks:all:500 owners (F3).
        resp_infra = client.get("/api/state/seat/v1?seat=codex-infra")
        infra = resp_infra.json()
        assert [t["task_id"] for t in infra["tasks"]["running"]] == ["fix-queue-3601"]
        assert [t["task_id"] for t in infra["tasks"]["just_ended"]] == ["fix-queue-3602"]
        assert infra["tasks"]["state"] == "fresh"
        assert infra["tasks"]["unattributed_count"] == 0


def test_seat_view_refreshes_expired_server_cache_and_never_caches_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (F2, #3584): _cached_server_health returns stale readings from an earlier cycle
    or caches a transient Prometheus failure."""
    ctx = fixture_context(tmp_path)
    calls: list[int] = []
    readings = [
        {
            "availability": "ok",
            "reason": None,
            "generated_at": _iso(_NOW),
            "result": {
                "servers": [
                    {
                        "server_key": "main",
                        "label": "Main server",
                        "host_id": "host-teacher",
                        "scrape_state": "up",
                        "observed_at": _iso(_NOW),
                        "load_1m": 1.0,
                        "load_5m": 1.0,
                        "cpus": 16,
                    }
                ]
            },
        },
        {
            "availability": "unknown",
            "reason": "prometheus_unreachable",
            "generated_at": _iso(_NOW + timedelta(minutes=30)),
            "result": {"servers": []},
        },
        {
            "availability": "ok",
            "reason": None,
            "generated_at": _iso(_NOW + timedelta(minutes=31)),
            "result": {
                "servers": [
                    {
                        "server_key": "main",
                        "label": "Main server",
                        "host_id": "host-teacher",
                        "scrape_state": "up",
                        "observed_at": _iso(_NOW + timedelta(minutes=31)),
                        "load_1m": 4.0,
                        "load_5m": 3.5,
                        "cpus": 16,
                    }
                ]
            },
        },
    ]

    def fake_health(_ctx: MonitorContext) -> dict[str, Any]:
        idx = len(calls)
        calls.append(idx)
        return readings[idx]

    monkeypatch.setattr(telemetry_router, "_server_health_reading", fake_health)

    # First read caches ok (load 1.0); without active worker counts, state is partial (R2-F1).
    s0 = seat_view._servers_section(ctx, _NOW)
    assert s0["state"] == "partial" and s0["reason"] == "live_workers_unavailable"
    assert s0["items"][0]["load_1m"] == 1.0
    assert len(calls) == 1

    # Simulate expiry (> 15 s) by making cache_get_stored report age 1800 s: must NOT return old load 1.0.
    key = ctx_scoped_ttl_key(ctx, "seat-view", "servers")
    monkeypatch.setattr(seat_view, "cache_get_stored", lambda k: (readings[0], 1800.0) if k == key else None)
    s1 = seat_view._servers_section(ctx, _NOW + timedelta(minutes=30))
    assert s1["state"] == "unknown" and s1["reason"] == "prometheus_unreachable"
    assert len(calls) == 2

    # Next read after recovery succeeds immediately (failure was never cached).
    s2 = seat_view._servers_section(ctx, _NOW + timedelta(minutes=31))
    assert s2["state"] == "partial" and s2["reason"] == "live_workers_unavailable"
    assert s2["items"][0]["load_1m"] == 4.0
    assert len(calls) == 3


def test_seat_view_reports_partial_on_unattributed_tasks_missing_accounts_and_unknown_server_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect classes (F3, F5, F6, #3584): unattributed tasks for a non-CTO seat report fresh 0 instead
    of partial; accounts report fresh when one pool has no reading; servers report 0 live workers when
    unattributed workers exist."""
    ctx = fixture_context(tmp_path)
    _seed_all_sources(ctx, tmp_path, monkeypatch)

    # F3: ended task with non-prefixed ID and no owner metadata -> partial with unattributed_count=1.
    monkeypatch.setattr(
        fleet_workers_router,
        "stored_work",
        lambda _ctx, which: (
            # F6: two workers without a recorded server -> the second server (0 assigned) gets None.
            {"readable": True, "complete": True, "queue_readable": True, "items": [
                {"task_id": f"codex-infra-{n}", "state": "working", "server": server}
                for n, server in enumerate(("main", None, None))
            ]},
            2.0,
        )
        if which == fleet_workers_router.RUNNING_WORK
        else (
            {
                "readable": True,
                "complete": True,
                "window_hours": 12,
                "items": [{"task_id": "fix-queue-9999", "result": "failed", "code": "timeout", "ended_at": _iso(_NOW)}],
            },
            2.0,
        ),
    )

    # F5: drop burn readings on one account -> accounts section reports partial (some_pool_readings_missing).
    monkeypatch.setattr(subscriptions, "READINGS", subscriptions.PaceReadings(lambda _pool: []))

    data = seat_view.build_seat_view(ctx, seat="codex-infra", now=_NOW)
    assert data["tasks"]["state"] == "partial"
    assert "some_task_owners_unknown" in (data["tasks"]["reason"] or "")
    assert data["tasks"]["unattributed_count"] == 1
    assert data["accounts"]["state"] == "partial"
    assert data["accounts"]["reason"] == "some_pool_readings_missing"
    srvs = {s["server_key"]: s for s in data["servers"]["items"]}
    assert data["servers"]["unattributed_workers"] == 2
    assert srvs["main"]["live_workers"] == 1
    assert srvs["second"]["live_workers"] is None


def test_legacy_seat_view_withholds_a_title_whose_public_confirmation_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (#3584): a stored worker reading outlives GitHub's word that a repository is public,
    and the seat view still gives the task's title and repository away."""
    ctx = fixture_context(tmp_path)
    _seed_all_sources(ctx, tmp_path, monkeypatch)
    confirmed = frozenset({("machinery", "agentic-machinery/machinery")})
    monkeypatch.setattr(git_hygiene_router, "confirmed_public_by_key", lambda _ctx: confirmed)

    def shown() -> set[tuple[str | None, str | None]]:
        tasks = seat_view.build_seat_view(ctx, seat="claude-cto", now=_NOW)["tasks"]
        return {(row["repository"], row["title"]) for name in ("running", "queued", "just_ended") for row in tasks[name]}

    assert ("machinery", "Seat view") in shown() and ("machinery", "Ended failure") in shown()
    confirmed = frozenset()
    assert shown() == {(None, None)}
    confirmed = frozenset({("machinery", "agentic-machinery/machinery")})
    assert ("machinery", "Seat view") in shown(), "the check must not change the stored reading"


@pytest.mark.parametrize("gap", [
    {"unseen_servers": ["host-peer"]},
    {"server_reports": [{"server": "host-peer", "age_s": 5.0, "complete": False}]},
])
@pytest.mark.parametrize("mode", ["legacy", "snapshot"])
def test_seat_view_counts_no_workers_while_a_server_has_not_reported_its_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gap: dict[str, Any], mode: str,
) -> None:
    """Defect class (#3584): a server whose worker report is missing or incomplete, while its load is still
    measured, is shown with a fresh count of zero workers, so a coordinator starts work on a full server."""
    ctx = fixture_context(tmp_path)
    _seed_all_sources(ctx, tmp_path, monkeypatch)
    work = {
        "readable": True, "complete": True, "queue_readable": True, "total": 0, "waiting": 0,
        "unseen_servers": [], "server_reports": [], "items": [],
    }
    reading = {**work, **gap}
    monkeypatch.setattr(
        fleet_workers_router, "stored_work",
        lambda _ctx, which: (reading, 2.0) if which == fleet_workers_router.RUNNING_WORK else None,
    )
    if mode == "snapshot":
        health = seat_view._cached_server_health(ctx, _NOW)
        monkeypatch.setattr(seat_view, "_cached_server_health", lambda _ctx, _now: health)
        monkeypatch.setattr(snapshot_store, "is_snapshot_serve_mode", lambda _ctx: True)

        def brief(_ctx: MonitorContext, key: str, _now: datetime) -> tuple[dict[str, Any], float, Any] | None:
            if key != "monitor:brief:v1":
                return None
            running = orient_steering._brief_running(ctx, orient_steering._readers(), frozenset(), _NOW)
            return {"running": running}, 0.0, SimpleNamespace(stale_after_s=180.0)

        monkeypatch.setattr(seat_view, "_read_snapshot_json", brief)
        monkeypatch.setattr(snapshot_store, "get_snapshot_reader", lambda _ctx: SimpleNamespace(current_visibility=lambda: None))

    servers = seat_view._servers_section(ctx, _NOW)
    assert (servers["state"], servers["reason"]) == ("partial", "live_workers_unavailable")
    assert [row["live_workers"] for row in servers["items"]] == [None, None]

    reading = work
    servers = seat_view._servers_section(ctx, _NOW)
    assert servers["state"] == "fresh"
    assert [row["live_workers"] for row in servers["items"]] == [0, 0]

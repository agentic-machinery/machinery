"""PR-K Monitor surfaces for session streams (read-only)."""

from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lu_machinery.api import main as api_main
from lu_machinery.api import session_streams_router as coordinators
from lu_machinery.api.fleet_router import _DELIVERY_STATES
from lu_machinery.api.monitor_context import (
    MonitorContext,
    fixture_context,
    production_context,
)
from lu_machinery.api.session_streams_router import router
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.lib.session_record import write_record
from lu_machinery.orchestration.fleet_repos import FleetRepo
from lu_machinery.session_streams.db import SessionStreamDatabase


def _client(ctx: MonitorContext | None = None) -> TestClient:
    app = FastAPI()
    app.state.ctx = ctx or production_context()
    app.include_router(router, prefix="/api/session-streams")
    return TestClient(app)


def test_fleet_shows_the_videos_coordinator_and_its_report(monkeypatch, tmp_path):
    """Detect a missing films area or a reporting row that fails to join its active turn."""
    stream = f"epic:{coordinators.load_registry(repo='public')['videos'][0]}"
    now = datetime.now(UTC)
    turn = {"task_id": "turn-videos", "run_nonce": "test-run", "status": "running",
            "started_at": now.isoformat(), "orchestrator": {"stream": stream}}
    lease = {"stream_id": stream, "state": "active", "holder_harness": "dispatch-turn", "holder_agent": "codex",
             "holder_task_id": turn["task_id"], "expires_at": (now + timedelta(minutes=20)).isoformat()}
    monkeypatch.setattr(coordinators, "_store", lambda ctx: SimpleNamespace(list_remote_projections=lambda: [lease]))
    monkeypatch.setattr(coordinators, "_coordinator_tasks", lambda ctx: ({turn["task_id"]: turn}, 0.0))
    monkeypatch.setattr(coordinators, "_turn_for_lease", lambda ctx, stream_id, lease: turn)
    monkeypatch.setattr(coordinators, "_last_report",
                        lambda ctx, turn, now: (now.isoformat(), {"moving": "Preparing the first film.", "stuck": ""}))
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda ctx: (
        {"public": "learn-ukrainian/learn-ukrainian.github.io"}, [], True,
    ))

    app = _client(fixture_context(tmp_path)).app
    local = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    response = local.get("/api/session-streams/v1/coordinators")
    assert response.status_code == 200
    assert response.json()["reporting_policy_available"] is True
    films = next(row for row in response.json()["coordinators"] if row["id"] == stream)
    assert films["name"] == "Our films"
    assert films["milestone"]["url"].endswith(f"/issues/{stream.removeprefix('epic:')}")
    assert (films["owner_label"], films["task"], films["state"]) == ("codex", "Preparing the first film.", "running")


def test_fleet_shows_the_t3_code_coordinator_and_its_report(monkeypatch, tmp_path):
    """Detect a missing t3-code area or a reporting row that fails to join its active turn."""
    stream = f"epic:{coordinators.load_registry(repo='public')['t3-code'][0]}"
    now = datetime.now(UTC)
    turn = {"task_id": "turn-t3-code", "run_nonce": "test-run", "status": "running",
            "started_at": now.isoformat(), "orchestrator": {"stream": stream}}
    lease = {"stream_id": stream, "state": "active", "holder_harness": "dispatch-turn", "holder_agent": "codex",
             "holder_task_id": turn["task_id"], "expires_at": (now + timedelta(minutes=20)).isoformat()}
    monkeypatch.setattr(coordinators, "_store", lambda ctx: SimpleNamespace(list_remote_projections=lambda: [lease]))
    monkeypatch.setattr(coordinators, "_coordinator_tasks", lambda ctx: ({turn["task_id"]: turn}, 0.0))
    monkeypatch.setattr(coordinators, "_turn_for_lease", lambda ctx, stream_id, lease: turn)
    monkeypatch.setattr(coordinators, "_last_report",
                        lambda ctx, turn, now: (now.isoformat(), {"moving": "Standing up the T3 Code centre.", "stuck": ""}))
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda ctx: (
        {"public": "learn-ukrainian/learn-ukrainian.github.io"}, [], True,
    ))

    app = _client(fixture_context(tmp_path)).app
    local = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    response = local.get("/api/session-streams/v1/coordinators")
    assert response.status_code == 200
    assert response.json()["reporting_policy_available"] is True
    t3_code = next(row for row in response.json()["coordinators"] if row["id"] == stream)
    assert t3_code["name"] == "T3 Code"
    assert t3_code["milestone"]["name"] == "Agents and coordinators work in T3 Code"
    assert t3_code["milestone"]["url"].endswith(f"/issues/{stream.removeprefix('epic:')}")
    assert (t3_code["owner_label"], t3_code["task"], t3_code["state"]) == (
        "codex", "Standing up the T3 Code centre.", "running",
    )


def test_coordinator_status_joins_only_the_current_run_and_orders_missing_and_overdue_first(monkeypatch, tmp_path):
    """Defect class: the dashboard loses empty seats, mixes workers from a reused task, or serves lease identity."""
    now = datetime.now(UTC)
    started = (now - timedelta(hours=2)).isoformat()
    expires = (now + timedelta(hours=1)).isoformat()
    specs = {
        "epic:1": {"name": "Present", "milestone": "Launch", "repository": "machinery", "stream_ids": ["epic:1"], "silence_minutes": 60},
        "epic:2": {"name": "Complete", "stream_ids": ["epic:2"]},
        "epic:3": {"name": "Expected", "stream_ids": ["epic:3"], "silence_minutes": 60},
        "epic:4": {"name": "Unassigned", "stream_ids": ["epic:4"]},
    }
    turns = {
        "current": {"task_id": "current", "run_nonce": "current-private-nonce", "orchestrator": {"stream": "epic:1"}, "status": "running", "started_at": started, "model": "gpt-6.2-sol"},
        "complete": {"task_id": "complete", "run_nonce": "complete-private-nonce", "orchestrator": {"stream": "epic:2"}, "status": "done", "started_at": started},
    }

    class Leases:
        def list_remote_projections(self):
            return [
                {"stream_id": turn["orchestrator"]["stream"], "holder_harness": "dispatch-turn", "holder_agent": "codex",
                 "holder_task_id": task_id, "holder_instance_id": turn["run_nonce"], "expires_at": expires,
                 "state": "active" if turn["status"] == "running" else "released"}
                for task_id, turn in turns.items()
            ]

    workers = {"current": turns["current"]}
    for task_id, nonce in (("new-worker", "current-private-nonce"), ("previous-worker", "old-run")):
        workers[task_id] = {"task_id": task_id, "agent": "claude", "status": "running", "parent_task_id": "current",
                            "parent_run_nonce": nonce, "parent_stream": "epic:1"}

    ctx = fixture_context(tmp_path)
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: specs)
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_store", lambda ctx: Leases())
    monkeypatch.setattr(coordinators, "_seat_streams", lambda seats, ctx: {"cto": "epic:9"})
    monkeypatch.setattr(coordinators, "_coordinator_tasks", lambda ctx: (workers, 8.0))
    monkeypatch.setattr(coordinators, "_last_report", lambda ctx, turn, now: (started, {"moving": "Waiting on CI.", "stuck": ""}))
    monkeypatch.setattr(coordinators.task_store, "read", lambda task_id, nonce, **kwargs: turns.get(task_id))
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda ctx: (
        {"machinery": "agentic-machinery/machinery"},
        [(workers["new-worker"], {"name": "PR #7", "url": "https://github.com/agentic-machinery/machinery/pull/7"})],
        True,
    ))
    app = _client(ctx).app
    local = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    response = local.get("/api/session-streams/v1/coordinators")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-snapshot-age-s"] == "8.000"
    assert float(response.headers["x-snapshot-stale-after-s"]) == 60
    assert response.headers["x-snapshot-state"] == "fresh"
    assert "private-nonce" not in response.text and "new-worker" not in response.text
    rows = response.json()["coordinators"]
    assert [row["name"] for row in rows] == ["CTO", "Present", "Complete", "Expected", "Unassigned"]
    assert [(row["state"], row["attention"]) for row in rows] == [
        ("missing", True), ("waiting", True), ("finished", False), ("missing", False), ("missing", False),
    ]
    present = rows[1]
    assert present["model"] == "gpt-6.2-sol"
    assert present["task"] == "Waiting on CI."
    assert present["report_state"] == "overdue"
    assert [(w["agent"], w["state"]) for w in present["workers"]] == [("claude", "running")]
    assert present["pull_requests"][0]["url"].endswith("/pull/7")
    assert present["pull_requests_complete"] is True
    assert present["milestone"]["url"].endswith("/issues/1")

    untrusted_rows = _client(ctx).get("/api/session-streams/v1/coordinators").json()["coordinators"]
    assert all(set(row) == {"name", "state"} for row in untrusted_rows)
    assert untrusted_rows == [
        {"name": "Complete", "state": "resting"},
        {"name": "CTO", "state": "resting"},
        {"name": "Expected", "state": "resting"},
        {"name": "Present", "state": "live"},
        {"name": "Unassigned", "state": "resting"},
    ]

    def unavailable(ctx):
        raise FileNotFoundError("private lease path")

    monkeypatch.setattr(coordinators, "_store", unavailable)
    response = local.get("/api/session-streams/v1/coordinators")
    assert response.headers["x-snapshot-state"] == "unavailable"
    assert "private lease path" not in response.text
    assert all(row["state"] == "unknown" and not row["attention"] for row in response.json()["coordinators"])
    untrusted_unavail = _client(ctx).get("/api/session-streams/v1/coordinators").json()["coordinators"]
    assert untrusted_unavail == []


@pytest.mark.parametrize(("status", "lease_state", "fresh", "report_at", "state", "attention"), [
    ("done", "released", True, None, "finished", False),
    ("done", "released", False, None, "finished", False),
    ("done", "released", False, "unknown", "finished", False),
    ("failed", "released", True, None, "missing", False),
    ("timeout", "active", True, None, "missing", False),
    ("crashed", "released", True, None, "missing", False),
    ("cancelled", "released", True, None, "missing", False),
    ("rate_limited", "released", True, None, "missing", False),
    ("no_deliverable", "released", True, None, "missing", False),
    ("dry_run", "released", True, None, "missing", False),
    ("running", "released", True, None, "missing", True),
    ("running", "expired", False, None, "missing", True),
    ("running", "active", True, None, "running", True),
    ("running", "active", True, "unknown", "running", False),
    ("running", "active", False, None, "missing", True),
    (None, "active", True, None, "unknown", False),
    (None, "active", False, None, "unknown", False),
    (None, "released", False, None, "missing", False),
    ("unreadable", "released", False, None, "unknown", False),
])
@pytest.mark.parametrize("policy", [True, False])
def test_expected_coordinator_needs_attention_only_while_its_turn_should_run(
    monkeypatch, tmp_path, status, lease_state, fresh, report_at, state, attention, policy,
):
    """Defect class: a turn that ended is called missing or late, or a silent turn, or one whose lease is gone while its
    record says that it runs, disappears among healthy rows, also on a stream without a reporting policy, or a lease
    that is still held without a readable turn, or a released one whose turn cannot be read, passes for a seat at rest."""
    now = datetime.now(UTC)
    current_time = now + (timedelta(minutes=20) if fresh else -timedelta(hours=2))
    turn = {"task_id": "turn", "run_nonce": "nonce", "status": status,
            "started_at": (now - timedelta(hours=4)).isoformat(),
            "finished_at": (min(current_time, now) - timedelta(minutes=5)).isoformat()}
    lease = {"stream_id": "epic:1", "state": lease_state, "expires_at": current_time.isoformat(),
             "holder_harness": "dispatch-turn", "holder_task_id": "turn"}
    legacy = {"stream_id": "epic:2", "state": "active", "expires_at": (now + timedelta(minutes=20)).isoformat(),
              "holder_harness": "native", "holder_agent": "claude"}
    attention = attention and (policy or state == "missing")  # only a policy makes a report late
    roster = {"epic:1": {"name": "Expected", "stream_ids": ["epic:1"], **({"silence_minutes": 60} if policy else {})},
              "epic:2": {"name": "Legacy", "stream_ids": ["epic:2"], "silence_minutes": 60},
              "epic:9": {"name": "Duplicate CTO", "stream_ids": ["epic:9"]}}
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: roster)
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_store",
                        lambda ctx: SimpleNamespace(list_remote_projections=lambda: [lease, legacy, {**legacy, "stream_id": "epic:9"}]))
    monkeypatch.setattr(coordinators, "_seat_streams", lambda seats, ctx: {"cto": "epic:9"})

    def turn_for_lease(ctx, stream, lease):
        if status == "unreadable":
            raise coordinators.task_store.TaskRecordError("TASK_RECORD_UNREADABLE")
        return turn if status is not None else None

    monkeypatch.setattr(coordinators, "_turn_for_lease", turn_for_lease)
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda ctx: ({}, [], False))
    monkeypatch.setattr(coordinators, "_coordinator_tasks", lambda ctx: ({"turn": turn}, 0.0))
    monkeypatch.setattr(coordinators, "_last_report", lambda ctx, turn, now: (report_at, None))

    app = _client(fixture_context(tmp_path)).app
    local = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    response = local.get("/api/session-streams/v1/coordinators")
    rows = response.json()["coordinators"]
    assert [row["name"] for row in rows] == (["Expected", "CTO", "Legacy"] if attention else ["CTO", "Expected", "Legacy"])
    by_name = {row["name"]: row for row in rows}
    assert (by_name["Expected"]["state"], by_name["Expected"]["attention"]) == (state, attention)
    assert (by_name["Expected"]["roster_state"] == "unreadable") == (state == "unknown")
    assert by_name["CTO"]["state"] == by_name["Legacy"]["state"] == "running"
    assert by_name["Legacy"]["task"] is None and by_name["Legacy"]["report_state"] == "unknown"

    pub_rows = TestClient(app).get("/api/session-streams/v1/coordinators").json()["coordinators"]
    expected_pub = "live" if state in {"running", "waiting"} else "resting" if state in {"finished", "missing"} else None
    assert all(set(r) == {"name", "state"} and r["state"] in {"live", "resting"} for r in pub_rows)
    assert pub_rows == [
        {"name": "CTO", "state": "live"},
        *([{"name": "Expected", "state": expected_pub}] if expected_pub is not None else []),
        {"name": "Legacy", "state": "live"},
    ]


@pytest.mark.parametrize(("age", "partition_available", "state"), [
    (None, True, "unavailable"), (77.0, True, "stale"), (10.0, False, "unavailable"), (10.0, True, "fresh"),
])
def test_coordinator_freshness_uses_active_snapshot_age(monkeypatch, tmp_path, age, partition_available, state):
    """Defect class: a missing, stale or degraded source appears freshly observed."""
    snapshot = {"live_by_repository": {} if partition_available else None, "tasks": []}
    reading = (snapshot, age) if age is not None else None
    monkeypatch.setattr(coordinators, "active_snapshot", lambda ctx: SimpleNamespace(read_stored=lambda: reading))
    monkeypatch.setattr(coordinators, "_store", lambda ctx: SimpleNamespace(list_remote_projections=list))
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda ctx: ({}, [], False))

    response = _client(fixture_context(tmp_path)).get("/api/session-streams/v1/coordinators")
    assert response.headers["x-snapshot-state"] == state
    assert response.headers["x-snapshot-age-s"] == ("unknown" if age is None or not partition_available else f"{age:.3f}")


@pytest.mark.parametrize("other_read", ["ok", "missing", "error", "unconfirmed", "malformed"])
def test_coordinator_pr_coverage_keeps_public_links_but_reports_partial_reads(monkeypatch, tmp_path, other_read):
    """Defect class: an absent, failed or unconfirmed public repository read becomes a complete empty list."""
    catalog = {key: FleetRepo(key, f"example/{key}", key, f"{privacy}-primary", visibility=privacy)
               for key, privacy in (("primary", "public"), ("other", "public"), ("private", "private"))}
    first = {"key": "primary", "repository": "example/primary", "private": False, "status": "ok",
             "pull_requests": [{"number": 7, "task_reference": "worker", "url": "https://github.com/example/primary/pull/7"}]}
    other = {"key": "other", "repository": "example/other", "private": False, "status": "ok", "pull_requests": []}
    if other_read == "error":
        other["status"] = "error"
    if other_read == "malformed":
        other["pull_requests"] = None
    private = {**first, "key": "private", "repository": "example/private", "status": "error", "private": True}
    rows = [first, private] if other_read == "missing" else [first, other, private]
    confirmed = {("primary", "example/primary")}
    if other_read in {"ok", "malformed"}:
        confirmed.add(("other", "example/other"))
    monkeypatch.setattr(coordinators, "load_fleet_repos", lambda: catalog)
    monkeypatch.setattr(coordinators, "confirmed_public_by_key", lambda ctx: confirmed)
    monkeypatch.setattr(coordinators, "stored_pull_requests",
                        lambda ctx, schedule_refresh: ({"status": "ok", "repositories": rows}, 4.0))
    monkeypatch.setattr(coordinators.task_store, "read", lambda task_id, **kwargs: {"task_id": task_id})

    _, links, complete = coordinators._coordinator_links(fixture_context(tmp_path))
    assert complete is (other_read == "ok")
    assert [link["url"] for _, link in links] == ["https://github.com/example/primary/pull/7"]


def test_a_turn_that_just_ended_is_not_told_as_lost_from_an_older_reading(monkeypatch, tmp_path):
    """Defect class: the stored reading still says running after the turn wrote its end, with its lease given back or not."""
    now = datetime.now(UTC)
    old = {"task_id": "turn", "run_nonce": "nonce", "status": "running"}
    record = {**old, "status": "done"}
    lease = {"state": "released", "expires_at": (now + timedelta(minutes=5)).isoformat(), "holder_task_id": "turn", "holder_instance_id": "nonce"}
    ctx = fixture_context(tmp_path)
    monkeypatch.setattr(coordinators, "_stored_task_lookup", lambda *_args: old)
    monkeypatch.setattr(coordinators, "orchestrator_stream", lambda _turn: "epic:1")
    monkeypatch.setattr(coordinators.task_store, "read", lambda *_args, **_kwargs: record)
    assert coordinators._turn_for_lease(ctx, "epic:1", lease) == record
    assert coordinators._turn_for_lease(ctx, "epic:1", {**lease, "state": "active"}) == record  # its lease can outlive it

    def unreadable(*_args, **_kwargs):
        raise OSError("unreadable")

    monkeypatch.setattr(coordinators.task_store, "read", unreadable)
    assert coordinators._turn_for_lease(ctx, "epic:1", lease) == old  # still told, not dropped


def test_a_turn_whose_record_cannot_be_read_is_not_taken_for_one_without_a_record(tmp_path):
    """Defect class: a damaged or unreadable record of a turn looks like no record, so its seat is told as ended."""
    ctx = fixture_context(tmp_path)
    tasks = ctx.roots.resolved_tasks_dir
    tasks.mkdir(parents=True, exist_ok=True)
    lease = {"state": "released", "holder_task_id": "turn", "holder_instance_id": "nonce"}
    assert coordinators._turn_for_lease(ctx, "epic:1", lease) is None
    (tasks / "turn.json").write_text('{"task_id": "turn", "run_no', encoding="utf-8")
    with pytest.raises(coordinators.task_store.TaskRecordError, match="TASK_RECORD_DAMAGED"):
        coordinators._turn_for_lease(ctx, "epic:1", lease)


@pytest.mark.parametrize(("text", "visible"), [
    ("81 %", True), ("Disk 81%, done.", True), ("2 of 3 and/or later", True),
    ("/home/example", False), ("name@example.org", False), ("%2Fhome%2Fexample", False),
    ("81%2fhome", False), ("81 %40example", False), ("81 % and/or /private", False),
    ("brand/or", False), ("and/or/file", False), (r"folder\file", False),
    ("example.org", False), ("192.0.2.1", False), ("lease-" + "c" * 32, False),
])
def test_fixed_report_keeps_prose_and_withholds_only_unsafe_fields(text, visible):
    """A rejected value must neither leak nor suppress safe sibling fields."""
    fields = {"landed": "Finished", "moving": text, "stuck": "", "need": "Review"}
    raw = json.dumps({"schema": "coordinator-report.v1", **fields}).encode()
    result = coordinators._parse_report_payload(raw)
    assert result is not None
    displayed, supplied = result
    assert supplied == set(fields)  # A withheld field still supersedes an older value.
    assert displayed == (fields if visible else {"landed": "Finished", "stuck": "", "need": "Review"})


def test_coordinator_report_uses_latest_valid_status_for_same_turn(monkeypatch, tmp_path):
    """Sensitive status still dates the report without revealing text or reviving older work."""
    ctx = fixture_context(tmp_path)
    plane = tmp_path / "comms"
    monkeypatch.setattr(coordinators, "_plane_root", lambda ctx: plane)
    read_connection = coordinators._read_connection
    monkeypatch.setattr(coordinators, "_read_connection", lambda ctx: read_connection(ctx, plane_root=plane))
    now = datetime.now(UTC).replace(microsecond=0)
    report = {"schema": "coordinator-report.v1", "landed": "", "moving": "Checking the queue.", "stuck": "", "need": ""}
    with AuthorityService(root=plane) as service:
        for seconds, sender, kind, body in (
            (180, "turn-fixture", "status", json.dumps({**report, "moving": "Previous turn."})),
            (30, "turn-fixture", "status", json.dumps(report)),
            (20, "turn-fixture", "message", json.dumps({**report, "moving": "A generic message."})),
            (15, "other-turn", "status", json.dumps({**report, "moving": "A different turn."})),
            (10, "turn-fixture", "status", json.dumps({**report, "moving": "Private path /home/example."})),
            (8, "turn-fixture", "status", json.dumps({**report, "moving": f"Lease lease-{'c' * 32}."})),
            (5, "turn-fixture", "status", '{"schema":"coordinator-report.v1","moving":null}'),
        ):
            service.publish_message(sender=sender, recipients=["claude-cto"], kind=kind, body=body,
                                    created_at=(now - timedelta(seconds=seconds)).isoformat())
    turn = {"task_id": "turn-fixture", "started_at": (now - timedelta(minutes=1)).isoformat()}
    at, payload = coordinators._last_report(ctx, turn, now)
    assert at == (now - timedelta(seconds=8)).isoformat().replace("+00:00", "Z")
    assert payload == {"landed": "", "stuck": "", "need": "", "partial_at": at}
    assert coordinators._last_report(
        ctx, {**turn, "started_at": (now - timedelta(seconds=12)).isoformat()}, now,
    ) == (at, payload)
    assert coordinators._last_report(ctx, turn, now - timedelta(seconds=11))[1] == {
        key: value for key, value in report.items() if key != "schema"
    }
    assert coordinators._last_report(ctx, {**turn, "started_at": now.isoformat()}, now) == (None, None)


def test_coordinator_report_uses_delivery_time_range_in_every_schema_state(monkeypatch, tmp_path):
    """A recipient-wide scan is slow, but skipping a delivery state can hide a report at turn start."""
    ctx = fixture_context(tmp_path)
    plane = tmp_path / "comms"
    monkeypatch.setattr(coordinators, "_plane_root", lambda ctx: plane)
    turn = {"task_id": "turn-fixture", "started_at": "2026-01-02T03:00:00.000000+03:00"}
    now = datetime(2026, 1, 2, 1, tzinfo=UTC)
    fields = {"landed": "", "moving": "Checking the queue.", "stuck": "", "need": ""}
    with AuthorityService(root=plane) as service:
        service.publish_message(sender=turn["task_id"], recipients=["claude-cto"], kind="status",
                                body=json.dumps({"schema": "coordinator-report.v1", **fields}),
                                created_at="2026-01-02T00:00:00Z")
        conn = service._conn
        ddl = conn.execute("SELECT sql FROM sqlite_master WHERE name='authority_deliveries'").fetchone()[0]
        check = re.search(r"state\s+IN\s*\(([^)]+)\)", ddl, re.IGNORECASE)
        assert check and set(re.findall(r"'([^']+)'", check[1])) == _DELIVERY_STATES
        monkeypatch.setattr(coordinators, "_read_connection", lambda ctx: nullcontext((conn, "available")))
        queries = []
        for state in _DELIVERY_STATES:
            conn.execute("UPDATE authority_deliveries SET state = ?", (state,))
            conn.set_trace_callback(queries.append)
            assert coordinators._last_report(ctx, turn, now) == ("2026-01-02T00:00:00Z", fields)
            conn.set_trace_callback(None)
        plan = conn.execute("EXPLAIN QUERY PLAN " + queries[0]).fetchall()
        assert any("idx_authority_delivery_order" in row[3] and "created_at>?" in row[3] for row in plan), [
            row[3] for row in plan
        ]


def test_an_ended_turn_reads_no_mail_from_after_its_end(monkeypatch, tmp_path):
    """Catch each ended turn reading all later mail again, or losing a report from the second in which it ended."""
    ctx = fixture_context(tmp_path)
    plane = tmp_path / "comms"
    monkeypatch.setattr(coordinators, "_plane_root", lambda ctx: plane)
    turn = {"task_id": "turn-fixture", "started_at": "2026-01-02T00:00:00.250000Z", "finished_at": "2026-01-02T01:00:00.750000Z"}
    fields = {"landed": "", "moving": "Handing over.", "stuck": "", "need": ""}
    with AuthorityService(root=plane) as service:
        for sent, moving in (("01:00:00", fields["moving"]), ("01:00:01", "Mail of the next turn.")):
            service.publish_message(sender=turn["task_id"], recipients=["claude-cto"], kind="status",
                                    body=json.dumps({"schema": "coordinator-report.v1", **fields, "moving": moving}),
                                    created_at=f"2026-01-02T{sent}Z")
        conn, queries = service._conn, []
        monkeypatch.setattr(coordinators, "_read_connection", lambda ctx: nullcontext((conn, "available")))
        conn.set_trace_callback(queries.append)
        assert coordinators._last_report(ctx, turn, datetime(2026, 1, 9, tzinfo=UTC)) == ("2026-01-02T01:00:00Z", fields)
        conn.set_trace_callback(None)
        plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + queries[0])]
    assert any("idx_authority_delivery_order" in step and "created_at>? AND created_at<?" in step for step in plan), plan


def test_coordinator_context_requires_a_fresh_exact_session_record(tmp_path):
    """Defect class: coordinator context is borrowed from a different session or treats stale usage as current."""
    ctx = fixture_context(tmp_path)
    now = datetime.now(UTC)
    session = "caef40e1-f7ab-473a-a0dc-dd95e83bcb28"
    write_record(session, {"schema_version": 1, "session_id": session, "observed_model_id": "gpt-6.2-sol",
                           "observed_context_used_tokens": 30_000, "actual_context_window_tokens": 100_000,
                           "observed_context_used_at_epoch": int(now.timestamp()), "model_mismatch": False,
                           "window_mismatch": False}, state_root=ctx.roots.state_root)
    assert coordinators._context_for_session(ctx, session, now) == ("gpt-6.2-sol", 30.0)
    assert coordinators._context_for_session(ctx, None, now) == (None, None)
    assert coordinators._context_for_session(ctx, session, now + timedelta(minutes=10)) == ("gpt-6.2-sol", None)


def test_a_running_codex_turn_shows_its_rollout_context(monkeypatch, tmp_path):
    """Defect class: a live Sol turn shows unknown because its record names no provider session (#2952)."""
    ctx = fixture_context(tmp_path)
    now = datetime.now(UTC)
    tasks = ctx.roots.resolved_tasks_dir
    thread = "019b2f00-1111-7222-8333-444455556666"
    rollout = tmp_path / "home/.codex/sessions/2026/12/18" / f"rollout-2026-12-18T00-00-00-{thread}.jsonl"
    stdout = tasks / "logs/turn-sol.stdout.log"
    for path in (rollout, stdout):
        path.parent.mkdir(parents=True, exist_ok=True)
    stdout.write_text(json.dumps({"type": "thread.started", "thread_id": thread}) + "\n")
    rollout.write_text("".join(json.dumps(row) + "\n" for row in [
        {"type": "session_meta", "payload": {"id": thread}},
        {"type": "event_msg", "timestamp": now.isoformat(), "payload": {"type": "token_count", "info": {
            "last_token_usage": {"input_tokens": 425_043}, "model_context_window": 500_000}}}]))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    turn = {"schema_version": 2, "task_id": "turn-sol", "run_nonce": "a" * 32, "status": "running", "agent": "codex",
            "model": "gpt-6.2-sol", "log_paths": {"stdout": str(stdout)}}
    (tasks / "turn-sol.json").write_text(json.dumps(turn))
    projected = {key: turn[key] for key in ("task_id", "run_nonce", "status")}  # a snapshot row omits the log path

    assert coordinators._context_for_turn(ctx, projected, now) == 85.0
    # Waiting on a long tool call changes nothing: the last measurement stands (#3195).
    assert coordinators._context_for_turn(ctx, projected, now + timedelta(minutes=10)) == 85.0
    assert coordinators._context_for_turn(ctx, {**projected, "status": "done"}, now) is None


def test_session_stream_status_and_digest_for_harness() -> None:
    client = _client()
    s = client.get("/api/session-streams/v1/status/epic:4707")
    assert s.status_code in {200, 404}
    if s.status_code == 200:
        assert s.json()["stream_id"] == "epic:4707"  # allow-hardcoded-epic: session stream status api probe

    dig = client.get("/api/session-streams/v1/digest/epic:4707", params={"limit": 5})
    assert dig.status_code in {200, 404}
    if dig.status_code == 200:
        assert dig.json()["limit"] == 5
        assert "pinned" in dig.json()
        assert "recent" in dig.json()


def test_session_stream_status_and_digest_withhold_holder_identity(tmp_path: Path) -> None:
    """Defect class: lease takeover by an unauthorized local caller. Any loopback process reads these routes; they
    served the live holder's session id, instance id and pid beside the epics status (machinery-infra#1659)."""
    from lu_machinery.session_streams.model import EntryType, LeaseHolder

    ctx = fixture_context(tmp_path)
    store = ctx.stores.session_streams_store
    holder = LeaseHolder("codex", "codex-cli", "inst-hidden", process_id=48151, task_id="task-hidden")
    lease, _ = store.claim_remote_session(
        stream_id="epic:4707", holder=holder, lineage_id="lineage-1", ttl_seconds=900,
        session_id="session-hidden", lease_id="lease-hidden",
    )
    store.append_entry(lease, entry_type=EntryType.STATE, body="working", idempotency_key="state-1")
    client = _client(ctx)

    status = client.get("/api/session-streams/v1/status/epic:4707")
    digest = client.get("/api/session-streams/v1/digest/epic:4707")
    assert status.status_code == 200 and digest.status_code == 200
    assert status.json()["holder_agent"] == "codex" and digest.json()["recent"][-1]["body"] == "working"
    for body in (status.text, digest.text):
        assert not any(value in body for value in ("session-hidden", "lease-hidden", "inst-hidden", "48151")), body


def test_session_stream_status_rejects_bad_id() -> None:
    client = _client()
    r = client.get("/api/session-streams/v1/status/not-an-epic")
    assert r.status_code == 400


def test_session_streams_repo_root_uses_live_primary_under_release(
    tmp_path: Path, monkeypatch
) -> None:
    """PR-K residual: release code root must not own .agent/session-streams."""
    live = tmp_path / "live"
    live.mkdir()
    db_dir = live / ".agent" / "session-streams" / "v1"
    db_dir.mkdir(parents=True)
    db = db_dir / "session-streams.sqlite3"
    connection = SessionStreamDatabase(db).connect()
    connection.close()

    # Synthetic release path shape: .runtime/api/releases/<40-hex>
    release = tmp_path / ".runtime" / "api" / "releases" / ("a" * 40)
    release.mkdir(parents=True)

    from lu_machinery.api import config
    monkeypatch.setattr(config, "PROJECT_ROOT", release)
    monkeypatch.setattr(config, "LIVE_REPO_ROOT", live)
    monkeypatch.setattr(
        "lu_machinery.session_streams.db.canonical_state_root",
        lambda root=None: live,
    )

    ctx = production_context()
    client = _client(ctx)
    # The live store is read: it exists and is empty, so only the stream is missing.
    resp = client.get("/api/session-streams/v1/status/epic:4707")
    assert "session-stream database is unavailable" not in resp.text
    assert resp.status_code == 404, resp.text


def test_session_streams_missing_db_returns_404(tmp_path: Path) -> None:
    """When the SQLite DB does not exist, status and digest return 404 cleanly."""
    ctx = fixture_context(tmp_path)
    client = _client(ctx)

    s = client.get("/api/session-streams/v1/status/epic:4707")
    assert s.status_code == 404
    assert "session-stream database is unavailable" in s.json()["detail"]

    d = client.get("/api/session-streams/v1/digest/epic:4707")
    assert d.status_code == 404
    assert "session-stream database is unavailable" in d.json()["detail"]

    # Full app factory regression probe (mirrors reviewer live probe)
    @asynccontextmanager
    async def no_lifespan(_app):
        yield

    app = api_main.create_app(ctx, lifespan=no_lifespan)
    with TestClient(app) as factory_client:
        s = factory_client.get("/api/session-streams/v1/status/epic:4707")
        assert s.status_code == 404
        assert "session-stream database is unavailable" in s.json()["detail"]

        d = factory_client.get("/api/session-streams/v1/digest/epic:4707")
        assert d.status_code == 404
        assert "session-stream database is unavailable" in d.json()["detail"]


def test_status_and_digest_serve_the_epics_safe_projection(monkeypatch) -> None:
    """Defect class: raw session-stream entries and holder fields served past the epics API's safe projection."""
    from types import SimpleNamespace  # lazy-ok: only this test builds fakes

    from lu_machinery.api import session_streams_router as module  # lazy-ok: monkeypatch target
    from lu_machinery.session_streams.handoff import HandoffStatus  # lazy-ok: fake status

    private = "/Users/alice/private"
    entry = {
        "entry_id": 1,
        "stream": "epic:7178",  # allow-hardcoded-epic: projection fixture
        "session_id": "session",
        "agent": "codex",
        "harness": "codex-cli",
        "idempotency_key": "key",
        "body": "safe",
        "refs": [{"kind": "source", "uri": f"{private}.txt", "target_entry_id": None}],
    }
    digest = SimpleNamespace(pinned=[entry], recent=[{**entry, "entry_id": 2, "agent": private}])
    store = SimpleNamespace(load_digest=lambda stream_id, *, limit: digest)
    status = HandoffStatus(
        stream_id="epic:7178",  # allow-hardcoded-epic: projection fixture
        session_id="session",
        session_state="open",
        lease_state="active",
        lease_expired=False,
        holder_agent=private,
        holder_harness="codex-cli",
        holder_instance_id="instance",
        holder_kind="process",
        holder_process_id=1,
        holder_process_alive=True,
        expires_at="2099-01-01T00:00:00Z",
        heartbeat_at="2099-01-01T00:00:00Z",
        claimable_force_close=False,
        reason=f"remote lease held by {private}/codex-cli",
    )
    monkeypatch.setattr(module, "_store", lambda ctx: store)
    monkeypatch.setattr(module, "entry_as_dict", lambda value: dict(value))
    monkeypatch.setattr(module, "diagnose_handoff", lambda store, stream_id: status)
    client = _client()

    digest_body = client.get("/api/session-streams/v1/digest/epic:7178").json()
    assert private not in json.dumps(digest_body)
    assert digest_body["pinned"][0]["refs"] == []
    assert digest_body["recent"][0]["agent"] == "[redacted]"
    status_body = client.get("/api/session-streams/v1/status/epic:7178").json()
    assert private not in json.dumps(status_body)
    assert (status_body["holder_agent"], status_body["reason"]) == ("[redacted]", "[redacted]")
    assert status_body["holder_harness"] == "codex-cli"

    # The canonical stream-ID rule, not a prefix check, admits the path.
    for bad in ("epic:abc", "epic:7178x", "epic:"):
        assert client.get(f"/api/session-streams/v1/status/{bad}").status_code == 400, bad
        assert client.get(f"/api/session-streams/v1/digest/{bad}").status_code == 400, bad


def test_trusted_coordinator_roster_and_detail_lineage_succession_waits_and_usage(monkeypatch, tmp_path: Path) -> None:
    """Defect class: B-01/#2811/#2812 — lost nested reviewers, forged lineage, missing dead-supervisor flag, lost succession PRs, or wrong usage/wait denominators."""
    now = datetime.now(UTC).replace(microsecond=0)
    t_prev_start = (now - timedelta(hours=5)).isoformat().replace("+00:00", "Z")
    t_prev_end = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    t_curr_start = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    expires = (now + timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    pub_repo = "synth-org/synth-pub"
    specs = {
        "epic:1": {"name": "LiveStream", "milestone": "M1", "repository": "pub", "stream_ids": ["epic:1", "epic:10"], "silence_minutes": 60},
        "epic:2": {"name": "DeadLocal", "milestone": "M2", "repository": "pub", "stream_ids": ["epic:2"], "silence_minutes": 60},
        "epic:3": {"name": "RemoteUnknown", "milestone": "M3", "repository": "pub", "stream_ids": ["epic:3"], "silence_minutes": 60},
        "epic:4": {"name": "FailedTurn", "milestone": "M4", "repository": "pub", "stream_ids": ["epic:4"], "silence_minutes": 60},
        "epic:5": {"name": "Superseded", "milestone": "M5", "repository": "pub", "stream_ids": ["epic:5"], "silence_minutes": 60},
        "epic:6": {"name": "Resting", "stream_ids": ["epic:6"]},
    }
    prev_turn = {"task_id": "turn-1a", "run_nonce": "nonce-1a", "orchestrator": {"stream": "epic:1"}, "status": "done", "agent": "codex", "codex_account": "a", "model": "gpt-6.2-sol", "started_at": t_prev_start, "finished_at": t_prev_end, "duration_s": 10800.0, "repository": pub_repo, "ticket": f"{pub_repo}#1"}
    curr_turn = {"task_id": "turn-1b", "run_nonce": "nonce-1b", "orchestrator": {"stream": "epic:1"}, "status": "running", "agent": "codex", "codex_account": "b", "model": "gpt-6.2-sol", "started_at": t_curr_start, "hard_timeout": 7200, "last_output_at": (now - timedelta(minutes=2)).isoformat().replace("+00:00", "Z"), "repository": pub_repo, "ticket": f"{pub_repo}#1", "liveness": "alive"}
    dead_turn = {"task_id": "turn-2", "run_nonce": "nonce-2", "orchestrator": {"stream": "epic:2"}, "status": "running", "agent": "agy", "agy_account": "a", "model": "gemini-4-neon-high", "started_at": t_curr_start, "repository": pub_repo, "liveness": "dead"}
    remote_turn = {"task_id": "turn-3", "run_nonce": "nonce-3", "orchestrator": {"stream": "epic:3"}, "status": "running", "agent": "claude", "claude_account": "a", "model": "claude-sonnet-5-5", "started_at": t_curr_start, "repository": pub_repo, "liveness": "unknown"}
    failed_turn = {"task_id": "turn-4", "run_nonce": "nonce-4", "orchestrator": {"stream": "epic:4"}, "status": "failed", "agent": "codex", "model": "gpt-6.2-sol", "started_at": t_prev_start, "finished_at": t_prev_end, "repository": pub_repo}
    sup_turn = {"task_id": "turn-5a", "run_nonce": "nonce-5a", "orchestrator": {"stream": "epic:5"}, "status": "done", "agent": "codex", "model": "gpt-6.2-sol", "started_at": t_prev_start, "finished_at": t_prev_end, "orchestrator_handoff_receipt": {"outcome": "handoff"}, "repository": pub_repo}
    sup_next = {"task_id": "turn-5b", "run_nonce": "nonce-5b", "orchestrator": {"stream": "epic:5"}, "status": "done", "agent": "codex", "model": "gpt-6.2-sol", "started_at": t_curr_start, "finished_at": (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z"), "repository": pub_repo}

    worker = {"task_id": "w-1", "run_nonce": "wn-1", "agent": "agy", "agy_account": "b", "model": "gemini-4-neon-high", "mode": "workspace-write", "status": "running", "started_at": (now - timedelta(minutes=12)).isoformat().replace("+00:00", "Z"), "parent_task_id": "turn-1b", "parent_run_nonce": "nonce-1b", "parent_stream": "epic:1", "repository": pub_repo, "repo": "pub", "ticket": f"{pub_repo}#1", "publish_branch": "agy/w-1", "liveness": "alive"}
    reviewer = {"task_id": "rev-1", "run_nonce": "rn-1", "agent": "codex", "codex_account": "b", "model": "gpt-6.2-sol", "mode": "read-only", "status": "running", "started_at": (now - timedelta(minutes=4)).isoformat().replace("+00:00", "Z"), "parent_task_id": "w-1", "parent_run_nonce": "wn-1", "parent_stream": "epic:1", "review_profile": "infra", "review_risk": "critical", "require_review_verdict": True, "repository": pub_repo, "liveness": "alive"}
    forged = {"task_id": "forged-cto", "run_nonce": "fn-1", "agent": "codex", "status": "running", "initiator": "claude-cto", "repository": pub_repo, "liveness": "alive"}
    wrong_nonce = {"task_id": "bad-nonce", "run_nonce": "bn-1", "agent": "claude", "status": "running", "parent_task_id": "turn-1b", "parent_run_nonce": "stale-nonce", "parent_stream": "epic:1", "liveness": "alive"}
    cycle_a = {"task_id": "cyc-a", "run_nonce": "cn-a", "agent": "claude", "status": "running", "parent_task_id": "cyc-b", "parent_run_nonce": "cn-b", "parent_stream": "epic:1", "liveness": "alive"}
    cycle_b = {"task_id": "cyc-b", "run_nonce": "cn-b", "agent": "claude", "status": "running", "parent_task_id": "cyc-a", "parent_run_nonce": "cn-a", "parent_stream": "epic:1", "liveness": "alive"}
    prev_worker = {"task_id": "prev-w", "run_nonce": "pwn-1", "agent": "claude", "model": "claude-sonnet-5-5", "mode": "workspace-write", "status": "done", "started_at": (now - timedelta(hours=4)).isoformat().replace("+00:00", "Z"), "finished_at": (now - timedelta(hours=3)).isoformat().replace("+00:00", "Z"), "duration_s": 3600.0, "parent_task_id": "turn-1a", "parent_run_nonce": "nonce-1a", "parent_stream": "epic:1", "repository": pub_repo, "publish_branch": "claude/prev-w", "usage": {"input_tokens": 1000, "output_tokens": 500}}
    failed_worker = {"task_id": "fail-w", "run_nonce": "fwn-1", "agent": "codex", "model": "gpt-6.2-sol", "mode": "workspace-write", "status": "failed", "started_at": (now - timedelta(minutes=40)).isoformat().replace("+00:00", "Z"), "finished_at": (now - timedelta(minutes=20)).isoformat().replace("+00:00", "Z"), "duration_s": 1200.0, "parent_task_id": "turn-1b", "parent_run_nonce": "nonce-1b", "parent_stream": "epic:1", "repository": pub_repo}

    active_list = [curr_turn, dead_turn, remote_turn, worker, reviewer, forged, wrong_nonce, cycle_a, cycle_b]
    history_list = [prev_turn, curr_turn, failed_turn, sup_turn, sup_next, prev_worker, failed_worker]
    leases = [
        {"stream_id": "epic:1", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "turn-1b", "holder_instance_id": "nonce-1b", "expires_at": expires, "state": "active"},
        {"stream_id": "epic:2", "holder_harness": "dispatch-turn", "holder_agent": "agy", "holder_task_id": "turn-2", "holder_instance_id": "nonce-2", "expires_at": expires, "state": "active"},
        {"stream_id": "epic:3", "holder_harness": "dispatch-turn", "holder_agent": "claude", "holder_task_id": "turn-3", "holder_instance_id": "nonce-3", "expires_at": expires, "state": "active"},
        {"stream_id": "epic:4", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "turn-4", "holder_instance_id": "nonce-4", "expires_at": expires, "state": "released"},
        {"stream_id": "epic:5", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "turn-5a", "holder_instance_id": "nonce-5a", "expires_at": expires, "state": "released"},
    ]

    ctx = fixture_context(tmp_path)
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: specs)
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_store", lambda ctx: SimpleNamespace(list_remote_projections=lambda: leases))
    monkeypatch.setattr(coordinators, "_seat_streams", lambda seats, ctx: {"cto": "epic:99"})
    monkeypatch.setattr(coordinators, "active_snapshot", lambda ctx: SimpleNamespace(read_stored=lambda wake=False: ({"live_by_repository": {pub_repo: 2}, "tasks": [], "coordinator_active": active_list, "coordinator_incomplete": False, "coordinator_unreadable": 0}, 3.0)))
    monkeypatch.setattr(coordinators, "recent_snapshot", lambda ctx: SimpleNamespace(read_stored=lambda wake=False: ({"coordinator_inventory": {"records": history_list, "incomplete": False, "unreadable": 0, "landed_prs": [], "landed_coverage_ok": True}}, 5.0)))
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda ctx: (
        {"pub": pub_repo},
        [(prev_worker, {"name": "PR #11", "url": f"https://github.com/{pub_repo}/pull/11", "ci": "pending", "review": None, "queue": None, "created_at": t_prev_end, "head_branch": "claude/prev-w", "_dedupe": (pub_repo, 11)})],
        True,
    ))
    monkeypatch.setattr(coordinators, "_last_report", lambda ctx, turn, now: (t_curr_start, {"moving": "Waiting on CTO review.", "stuck": "", "need": "Need CTO decision", "landed": "PR #11"} if turn["task_id"] == "turn-1b" else None))
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda ctx: {"availability": "available", "items": [
        {"lane": "machinery", "since": t_curr_start, "what": "Owner go-ahead", "blocks": {"public": [{"repo": "pub", "number": 1}]}},
        {"lane": "machinery", "since": t_curr_start, "what": "Other repo collision", "blocks": {"public": [{"repo": "other-repo", "number": 1}]}},
    ]})

    app = _client(ctx).app
    local = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    roster_resp = local.get("/api/session-streams/v1/coordinators")
    assert roster_resp.status_code == 200
    body = roster_resp.json()
    assert body["attribution_summary"]["ambiguous_live_tasks"] == 4
    assert body["attribution_summary"]["complete"] is False
    by_id = {row["id"]: row for row in body["coordinators"]}

    live_row = by_id["epic:1"]
    assert live_row["roster_state"] == "assigned" and live_row["liveness"] == "alive"
    assert live_row["goal"]["ticket"] == f"{pub_repo}#1"
    assert [(w["role"], w["depth"], w["liveness"]) for w in live_row["workers"]] == [("worker", 1, "alive"), ("reviewer", 2, "alive")]
    assert live_row["pull_requests"] == [{"name": "PR #11", "url": f"https://github.com/{pub_repo}/pull/11"}]
    assert live_row["results_24h"]["finished_jobs"] == 1 and live_row["results_24h"]["failed_jobs"] == 1
    assert {w["on"] for w in live_row["waits"]} == {"owner", "cto"}
    assert [w["summary"] for w in live_row["waits"] if w["source"] == "owner_wait"] == ["Owner go-ahead"]
    assert live_row["waits_state"] == "waiting"

    assert by_id["epic:2"]["state"] == "missing" and by_id["epic:2"]["liveness"] == "dead"
    assert by_id["epic:2"]["attention"] is True and by_id["epic:2"]["attention_reason"] == "supervisor_dead"
    assert by_id["epic:3"]["state"] == "unknown" and by_id["epic:3"]["liveness"] == "unknown" and by_id["epic:3"]["attention"] is False
    assert by_id["epic:4"]["state"] == "missing" and by_id["epic:4"]["roster_state"] == "ended"
    assert by_id["epic:5"]["roster_state"] == "succeeded_by"
    assert by_id["epic:6"]["roster_state"] == "resting"

    detail = local.get("/api/session-streams/v1/coordinators/epic:1")
    alias = local.get("/api/session-streams/v1/coordinators/epic:10")
    assert detail.status_code == 200 and alias.status_code == 200
    assert alias.json()["coordinator"]["id"] == detail.json()["coordinator"]["id"] == "epic:1"
    assert alias.json()["history_24h"] == detail.json()["history_24h"]
    assert local.get("/api/session-streams/v1/coordinators/bad-id").status_code == 400
    assert local.get("/api/session-streams/v1/coordinators/epic:99999").status_code == 404

    untrusted = TestClient(app)
    assert untrusted.get("/api/session-streams/v1/coordinators/epic:1").status_code == 403
    assert untrusted.get("/api/session-streams/v1/coordinators/bad-id").status_code == 403
    assert untrusted.get("/api/session-streams/v1/coordinators?view=details").status_code == 403
    pub_rows = untrusted.get("/api/session-streams/v1/coordinators").json()["coordinators"]
    assert all(set(r) == {"name", "state"} and r["state"] in {"live", "resting"} for r in pub_rows)
    # RemoteUnknown has uncertain liveness: trusted exposes unknown, public omits fail-closed.
    assert "RemoteUnknown" not in {r["name"] for r in pub_rows}


def test_24h_landings_per_pr_forge_timestamps_verified_writer_partial_projection_and_malformed_status(monkeypatch, tmp_path: Path) -> None:
    """Defect class: B-02/API-R2-04/API-R3-LANDING-OWNER/A-COLLECTOR-STATUS-TYPE — wrong merge window, reviewer stealing credit, partial projection leakage, or TypeError on malformed status."""
    now = datetime.now(UTC).replace(microsecond=0)
    in_win = (now - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    out_win = (now - timedelta(hours=30)).isoformat().replace("+00:00", "Z")
    expires = (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    pub_repo = "synth-org/synth-pub"
    sha_landed, sha_split, sha_old, sha_partial = "a" * 40, "b" * 40, "c" * 40, "d" * 40
    specs = {
        "epic:1": {"name": "WriterStream", "repository": "pub", "stream_ids": ["epic:1"]},
        "epic:2": {"name": "ReviewerStream", "repository": "pub", "stream_ids": ["epic:2"]},
    }
    t1 = {"task_id": "t1", "run_nonce": "n1", "orchestrator": {"stream": "epic:1"}, "status": "running", "started_at": out_win, "repository": pub_repo, "liveness": "alive"}
    t2 = {"task_id": "t2", "run_nonce": "n2", "orchestrator": {"stream": "epic:2"}, "status": "running", "started_at": out_win, "repository": pub_repo, "liveness": "alive"}
    # Read-only reviewer listed FIRST referring to PR #42 with delivery metadata must NOT steal credit from the real writer.
    review_lookalike = {"task_id": "rev-42", "run_nonce": "rn-42", "status": "done", "mode": "read-only", "pr": 42, "review_profile": "infra", "delivery_pr": f"{pub_repo}#42", "delivery_merge_sha": sha_landed, "delivery_pr_merged_at": {f"{pub_repo}#42": in_win}, "finished_at": in_win, "parent_task_id": "t2", "parent_run_nonce": "n2", "parent_stream": "epic:2", "repository": pub_repo}
    real_writer = {"task_id": "w-42", "run_nonce": "wn-42", "status": "done", "mode": "workspace-write", "delivery_pr": f"{pub_repo}#42", "delivery_merge_sha": sha_landed, "delivery_pr_merged_at": {f"{pub_repo}#42": in_win}, "finished_at": in_win, "parent_task_id": "t1", "parent_run_nonce": "n1", "parent_stream": "epic:1", "repository": pub_repo}
    # Split delivery with per-PR Forge timestamps: #50 in-window, #51 out-of-window, #52 missing (None).
    split_writer = {"task_id": "w-split", "run_nonce": "wn-split", "status": "done", "mode": "workspace-write", "delivery_pr": f"{pub_repo}#50", "delivery_prs": [f"{pub_repo}#50", f"{pub_repo}#51", f"{pub_repo}#52"], "delivery_merge_sha": sha_split, "delivery_merged_at": in_win, "delivery_pr_merged_at": {f"{pub_repo}#50": in_win, f"{pub_repo}#51": out_win, f"{pub_repo}#52": None}, "finished_at": in_win, "parent_task_id": "t1", "parent_run_nonce": "n1", "parent_stream": "epic:1", "repository": pub_repo}
    # Partial collector projection (missing delivery_pr_merged_at on multi-PR delivery): #60 uses delivery_merged_at, #61 fails closed as unverifiable.
    partial_proj = {"task_id": "w-partial", "run_nonce": "wn-partial", "status": "done", "mode": "workspace-write", "delivery_pr": f"{pub_repo}#60", "delivery_prs": [f"{pub_repo}#60", f"{pub_repo}#61"], "delivery_merge_sha": sha_partial, "delivery_merged_at": in_win, "finished_at": in_win, "parent_task_id": "t1", "parent_run_nonce": "n1", "parent_stream": "epic:1", "repository": pub_repo}
    # Older record settled >24h ago with no timestamp fields (provably out-of-window, must not mark unverifiable).
    old_settled = {"task_id": "w-old", "run_nonce": "wn-old", "status": "done", "mode": "workspace-write", "delivery_pr": f"{pub_repo}#10", "delivery_merge_sha": sha_old, "finished_at": out_win, "parent_task_id": "t1", "parent_run_nonce": "n1", "parent_stream": "epic:1", "repository": pub_repo}
    # Stacked delivery settled on a non-main worktree base must still credit its verified Forge merge timestamp (B02-STACKED-DELIVERY).
    stacked_writer = {"task_id": "w-stacked", "run_nonce": "wn-stacked", "status": "done", "mode": "workspace-write", "worktree_base_ref": "feature/parent", "delivery_pr": f"{pub_repo}#70", "delivery_prs": [f"{pub_repo}#70"], "delivery_merge_sha": "e" * 40, "delivery_pr_merged_at": {f"{pub_repo}#70": in_win}, "finished_at": in_win, "parent_task_id": "t1", "parent_run_nonce": "n1", "parent_stream": "epic:1", "repository": pub_repo}
    # Malformed non-string status (unhashable list) must never raise TypeError.
    malformed_rec = {"task_id": "bad-status", "run_nonce": "bs-1", "status": ["running"], "repository": pub_repo}

    leases = [
        {"stream_id": "epic:1", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "t1", "holder_instance_id": "n1", "expires_at": expires, "state": "active"},
        {"stream_id": "epic:2", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "t2", "holder_instance_id": "n2", "expires_at": expires, "state": "active"},
    ]
    landed = [{"repo": pub_repo, "pr": 42, "head_sha": sha_landed, "merged_at": in_win, "visibility": "public"}]

    ctx = fixture_context(tmp_path)
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: specs)
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_store", lambda ctx: SimpleNamespace(list_remote_projections=lambda: leases))
    monkeypatch.setattr(coordinators, "_seat_streams", lambda seats, ctx: {"cto": "epic:99"})
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda ctx: ({"pub": pub_repo}, [], True))
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda ctx: {"availability": "available", "items": []})
    monkeypatch.setattr(coordinators, "active_snapshot", lambda ctx: SimpleNamespace(read_stored=lambda wake=False: ({"live_by_repository": {pub_repo: 0}, "tasks": [], "coordinator_active": [t1, t2], "coordinator_incomplete": False, "coordinator_unreadable": 0}, 2.0)))
    monkeypatch.setattr(coordinators, "recent_snapshot", lambda ctx: SimpleNamespace(read_stored=lambda wake=False: ({"coordinator_inventory": {"records": [t1, t2, review_lookalike, real_writer, split_writer, partial_proj, old_settled, stacked_writer, malformed_rec], "incomplete": False, "unreadable": 0, "landed_prs": landed, "landed_coverage_ok": True}}, 2.0)))

    local = TestClient(_client(ctx).app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    resp = local.get("/api/session-streams/v1/coordinators")
    assert resp.status_code == 200
    data = resp.json()
    assert data["attribution_summary"]["unreadable_tasks"] == 1 and data["attribution_summary"]["complete"] is False
    by_id = {row["id"]: row for row in data["coordinators"]}
    w_res = by_id["epic:1"]["results_24h"]
    assert w_res["merged_prs_count"] == 4
    assert {pr["name"] for pr in w_res["merged_prs"]} == {"PR #42", "PR #50", "PR #60", "PR #70"}
    assert w_res["unverifiable_merged_prs"] == 2 and w_res["status"] == "partial"
    assert by_id["epic:2"]["results_24h"]["merged_prs_count"] == 0


def test_public_coordinators_only_expose_name_and_live_resting_with_synthetic_confidential_input(monkeypatch, tmp_path: Path) -> None:
    """Defect class: B-03/R2-01/AC-05 — public coordinator response leaks timing, counts, waits, private text, or unregistered streams."""
    now = datetime.now(UTC).replace(microsecond=0)
    started = (now - timedelta(minutes=20)).isoformat().replace("+00:00", "Z")
    expires = (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    priv_repo = "synth-org/synth-secret-repo"
    specs = {
        "epic:1": {"name": "Alpha", "milestone": "SecretGoal", "repository": "priv", "stream_ids": ["epic:1"], "silence_minutes": 60},
        "epic:2": {"name": "Beta", "stream_ids": ["epic:2"]},
    }
    priv_turn = {"task_id": "priv-turn-id", "run_nonce": "priv-secret-nonce", "orchestrator": {"stream": "epic:1"}, "status": "running", "agent": "codex", "codex_account": "b", "model": "gpt-6.2-sol", "started_at": started, "hard_timeout": 3600, "last_output_at": started, "repository": priv_repo, "ticket": f"{priv_repo}#99", "ticket_source_private": True, "data_class": "private", "options": {"data_class": "private"}, "record_visibility": "private", "liveness": "alive"}
    unreg_turn = {"task_id": "adhoc-priv", "run_nonce": "adhoc-nonce", "orchestrator": {"stream": "epic:777"}, "status": "running", "started_at": started, "repository": priv_repo, "liveness": "alive"}
    leases = [
        {"stream_id": "epic:1", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "priv-turn-id", "holder_instance_id": "priv-secret-nonce", "expires_at": expires, "state": "active"},
        {"stream_id": "epic:777", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "adhoc-priv", "holder_instance_id": "adhoc-nonce", "expires_at": expires, "state": "active"},
    ]

    ctx = fixture_context(tmp_path)
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: specs)
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_store", lambda ctx: SimpleNamespace(list_remote_projections=lambda: leases))
    monkeypatch.setattr(coordinators, "_seat_streams", lambda seats, ctx: {"cto": "epic:99"})
    monkeypatch.setattr(coordinators, "active_snapshot", lambda ctx: SimpleNamespace(read_stored=lambda wake=False: ({"live_by_repository": {}, "tasks": [], "coordinator_active": [priv_turn, unreg_turn], "coordinator_incomplete": False, "coordinator_unreadable": 0}, 2.0)))
    monkeypatch.setattr(coordinators, "recent_snapshot", lambda ctx: SimpleNamespace(read_stored=lambda wake=False: ({"coordinator_inventory": {"records": [priv_turn], "incomplete": False, "unreadable": 0, "landed_prs": [], "landed_coverage_ok": True}}, 2.0)))
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda ctx: ({}, [], True))
    monkeypatch.setattr(coordinators, "_last_report", lambda ctx, turn, now: (started, {"moving": "Waiting on CONFIDENTIAL_TOKEN", "stuck": "CONFIDENTIAL_STUCK", "need": "CONFIDENTIAL_NEED", "landed": "CONFIDENTIAL_LANDED"}))
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda ctx: {"availability": "available", "items": [{"lane": "machinery", "since": started, "what": "CONFIDENTIAL_OWNER_WAIT", "blocks": {"public": [{"number": 1}]}}]})

    app = _client(ctx).app
    pub_resp = TestClient(app).get("/api/session-streams/v1/coordinators")
    assert pub_resp.status_code == 200
    pub_body = pub_resp.json()
    assert set(pub_body) == {"schema_version", "registry_available", "reporting_policy_available", "coordinators"}
    assert pub_body["coordinators"] == [
        {"name": "Alpha", "state": "live"},
        {"name": "Beta", "state": "resting"},
        {"name": "CTO", "state": "resting"},
    ]
    for secret in ("CONFIDENTIAL", "priv-secret", "synth-secret-repo", "SecretGoal", "Coordination stream", started, "gpt-6.2-sol", "results_24h", "waits", "workers"):
        assert secret not in pub_resp.text

    trusted_resp = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152)).get("/api/session-streams/v1/coordinators")
    assert trusted_resp.status_code == 200
    alpha = next(r for r in trusted_resp.json()["coordinators"] if r["id"] == "epic:1")
    assert alpha["task"] == "Waiting on CONFIDENTIAL_TOKEN"
    assert alpha["goal"]["ticket"] is None and alpha["goal"]["url"] is None


def test_r1_same_stream_succession_and_unknown_worker_liveness(monkeypatch, tmp_path: Path) -> None:
    """Defect class: B01-SUCCESSION-STREAM / B01-WORKER-LIVENESS — cross-epic turn claims succession or unknown-liveness worker hides in complete team."""
    now = datetime.now(UTC).replace(microsecond=0)
    t_early = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    t_late = (now - timedelta(minutes=30)).isoformat().replace("+00:00", "Z")
    expires = (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    pub_repo = "synth-org/synth-pub"
    specs = {"epic:1": {"name": "Grouped", "repository": "pub", "stream_ids": ["epic:1", "epic:2"], "silence_minutes": 60}}
    t1 = {"task_id": "t1", "run_nonce": "n1", "orchestrator": {"stream": "epic:1"}, "status": "running", "started_at": t_early, "repository": pub_repo, "liveness": "alive"}
    t2 = {"task_id": "t2", "run_nonce": "n2", "orchestrator": {"stream": "epic:2"}, "status": "running", "started_at": t_late, "repository": pub_repo, "liveness": "alive"}
    remote_w = {"task_id": "rw-1", "run_nonce": "rwn-1", "agent": "codex", "mode": "workspace-write", "status": "running", "started_at": t_late, "parent_task_id": "t1", "parent_run_nonce": "n1", "parent_stream": "epic:1", "repository": pub_repo, "liveness": "unknown"}
    leases = [
        {"stream_id": "epic:1", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "t1", "holder_instance_id": "n1", "expires_at": expires, "heartbeat_at": t_late, "state": "active"},
        {"stream_id": "epic:2", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "t2", "holder_instance_id": "n2", "expires_at": expires, "heartbeat_at": t_early, "state": "active"},
    ]
    ctx = fixture_context(tmp_path)
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: specs)
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_store", lambda ctx: SimpleNamespace(list_remote_projections=lambda: leases))
    monkeypatch.setattr(coordinators, "_seat_streams", lambda seats, ctx: {"cto": "epic:99"})
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda ctx: ({"pub": pub_repo}, [], True))
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda ctx: {"availability": "available", "items": []})
    monkeypatch.setattr(coordinators, "active_snapshot", lambda ctx: SimpleNamespace(read_stored=lambda wake=False: ({"live_by_repository": {pub_repo: 1}, "tasks": [], "coordinator_active": [t1, t2, remote_w], "coordinator_incomplete": False, "coordinator_unreadable": 0}, 2.0)))
    monkeypatch.setattr(coordinators, "recent_snapshot", lambda ctx: SimpleNamespace(read_stored=lambda wake=False: ({"coordinator_inventory": {"records": [t1, t2], "incomplete": False, "unreadable": 0, "landed_prs": [], "landed_coverage_ok": True}}, 2.0)))

    local = TestClient(_client(ctx).app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    row = next(r for r in local.get("/api/session-streams/v1/coordinators").json()["coordinators"] if r["id"] == "epic:1")
    assert row["roster_state"] == "assigned"
    assert row["workers_complete"] is False
    assert len(row["workers"]) == 1 and row["workers"][0]["liveness"] == "unknown"
    # Even when epic:1's turn finishes, a later turn on grouped epic:2 must NOT mark epic:1 succeeded_by (B01-SUCCESSION-STREAM).
    t1["status"] = t2["status"] = "done"
    leases[0]["state"] = leases[1]["state"] = "released"
    row_done = next(r for r in local.get("/api/session-streams/v1/coordinators").json()["coordinators"] if r["id"] == "epic:1")
    assert row_done["roster_state"] == "ended"


def test_r2_parent_recovery_succession_team_reused_pr_id_and_cto_unknown(monkeypatch, tmp_path: Path) -> None:
    """Defect class: B01-LINEAGE-ITERATION / B01-SUCCESSION-TEAM / B01-OPEN-PR-REUSED-ID / CTO-UNKNOWN — dict-mutation crash on out-of-window parent recovery, dropped predecessor nested reviewer, retried task_id PR mismatch, or fabricated CTO zero-completeness."""
    now = datetime.now(UTC).replace(microsecond=0)
    t_old = (now - timedelta(hours=60)).isoformat().replace("+00:00", "Z")
    t_prev = (now - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    t_curr = (now - timedelta(minutes=20)).isoformat().replace("+00:00", "Z")
    expires = (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    pub_repo = "synth-org/synth-pub"
    catalog = {"pub": FleetRepo("pub", pub_repo, "pub", "public-pub", visibility="public")}
    specs = {
        "epic:1": {"name": "StreamOne", "repository": "pub", "stream_ids": ["epic:1"], "silence_minutes": 60},
        "epic:2": {"name": "StreamTwo", "repository": "pub", "stream_ids": ["epic:2"], "silence_minutes": 60},
    }
    t1a = {"task_id": "t1a", "run_nonce": "n1a", "orchestrator": {"stream": "epic:1"}, "status": "done", "started_at": t_old, "finished_at": t_prev, "repository": pub_repo}
    t1b = {"task_id": "t1b", "run_nonce": "n1b", "orchestrator": {"stream": "epic:1"}, "status": "running", "started_at": t_curr, "repository": pub_repo, "liveness": "alive"}
    t2 = {"task_id": "t2", "run_nonce": "n2", "orchestrator": {"stream": "epic:2"}, "status": "running", "started_at": t_curr, "repository": pub_repo, "liveness": "alive"}
    # Parent settled >48h ago is absent from history_records and recovered via task_store.read during the by_identity loop.
    aged_parent = {"task_id": "aged-parent", "run_nonce": "ap-1", "status": "done", "mode": "workspace-write", "started_at": t_old, "finished_at": t_old, "parent_task_id": "t1a", "parent_run_nonce": "n1a", "parent_stream": "epic:1", "repository": pub_repo}
    recent_child = {"task_id": "recent-child", "run_nonce": "rc-1", "status": "done", "mode": "workspace-write", "started_at": t_curr, "finished_at": t_curr, "parent_task_id": "aged-parent", "parent_run_nonce": "ap-1", "parent_stream": "epic:1", "repository": pub_repo}
    # Predecessor nested reviewer (depth 2 under settled aged_parent -> settled t1a) still running after succession to t1b.
    pred_reviewer = {"task_id": "pred-rev", "run_nonce": "pr-1", "agent": "codex", "model": "gpt-6.2-sol", "mode": "read-only", "review_profile": "infra", "status": "running", "started_at": t_curr, "parent_task_id": "aged-parent", "parent_run_nonce": "ap-1", "parent_stream": "epic:1", "repository": pub_repo, "liveness": "alive"}
    other_worker = {"task_id": "other-w", "run_nonce": "ow-1", "agent": "claude", "mode": "workspace-write", "status": "running", "started_at": t_curr, "parent_task_id": "t2", "parent_run_nonce": "n2", "parent_stream": "epic:2", "repository": pub_repo, "liveness": "alive"}
    # Reused task_id: archived older attempt appears BEFORE canonical hot run in inventory.
    retry_old = {"task_id": "reused-w", "run_nonce": "rw-old", "status": "failed", "mode": "workspace-write", "publish_branch": "agy/old-branch", "started_at": t_prev, "finished_at": t_prev, "parent_task_id": "t1a", "parent_run_nonce": "n1a", "parent_stream": "epic:1", "repository": pub_repo}
    retry_hot = {"task_id": "reused-w", "run_nonce": "rw-new", "status": "done", "mode": "workspace-write", "publish_branch": "agy/new-branch", "started_at": t_curr, "finished_at": t_curr, "parent_task_id": "t1b", "parent_run_nonce": "n1b", "parent_stream": "epic:1", "repository": pub_repo}
    disk_tasks = {("aged-parent", "ap-1"): aged_parent, ("reused-w", None): retry_hot}
    leases = [
        {"stream_id": "epic:99", "holder_harness": "native", "holder_agent": "claude", "expires_at": expires, "state": "active"},
        {"stream_id": "epic:1", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "t1b", "holder_instance_id": "n1b", "expires_at": expires, "state": "active"},
        {"stream_id": "epic:2", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "t2", "holder_instance_id": "n2", "expires_at": expires, "state": "active"},
    ]
    pr_payload = {"status": "ok", "repositories": [{"key": "pub", "repository": pub_repo, "private": False, "status": "ok", "pull_requests": [
        {"number": 88, "state": "open", "task_reference": "reused-w", "url": f"https://github.com/{pub_repo}/pull/88", "_head_branch": "agy/new-branch"},
    ]}]}

    ctx = fixture_context(tmp_path)
    monkeypatch.setattr(coordinators, "load_fleet_repos", lambda: catalog)
    monkeypatch.setattr(coordinators, "confirmed_public_by_key", lambda _c: {("pub", pub_repo)})
    monkeypatch.setattr(coordinators, "stored_pull_requests", lambda _c, schedule_refresh=False: (pr_payload, 2.0))
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: specs)
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_store", lambda _c: SimpleNamespace(list_remote_projections=lambda: leases))
    monkeypatch.setattr(coordinators, "_seat_streams", lambda _s, _c: {"cto": "epic:99"})
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda _c: {"availability": "available", "items": []})
    monkeypatch.setattr(coordinators, "_last_report", lambda _c, _t, _n: (None, None))
    monkeypatch.setattr(coordinators.task_store, "read", lambda tid, nonce=None, **kwargs: disk_tasks.get((tid, nonce)))
    monkeypatch.setattr(coordinators, "active_snapshot", lambda _c: SimpleNamespace(read_stored=lambda wake=False: ({"live_by_repository": {pub_repo: 2}, "tasks": [], "coordinator_active": [t1b, t2, pred_reviewer, other_worker], "coordinator_incomplete": False, "coordinator_unreadable": 0}, 2.0)))
    monkeypatch.setattr(coordinators, "recent_snapshot", lambda _c: SimpleNamespace(read_stored=lambda wake=False: ({"coordinator_inventory": {"records": [t1a, t1b, t2, recent_child, retry_old, retry_hot], "incomplete": False, "unreadable": 0}}, 2.0)))

    local = TestClient(_client(ctx).app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    roster = local.get("/api/session-streams/v1/coordinators")
    details_all = local.get("/api/session-streams/v1/coordinators?view=details")
    detail1 = local.get("/api/session-streams/v1/coordinators/epic:1")
    detail_cto = local.get("/api/session-streams/v1/coordinators/cto")
    assert roster.status_code == details_all.status_code == detail1.status_code == detail_cto.status_code == 200

    by_id = {row["id"]: row for row in roster.json()["coordinators"]}
    s1 = by_id["epic:1"]
    # B01-LINEAGE-ITERATION: out-of-window parent recovered without RuntimeError and attributed cleanly.
    assert s1["results_24h"]["finished_jobs"] == 2 and s1["results_24h"]["failed_jobs"] == 1
    assert details_all.json()["details"]["epic:1"]["coordinator"]["results_24h"] == s1["results_24h"]
    # B01-SUCCESSION-TEAM: predecessor nested reviewer stays visible on same-stream successor, epic:2 worker excluded.
    assert [(w["role"], w["depth"], w["agent"]) for w in s1["workers"]] == [("reviewer", 2, "codex")]
    assert [{k: v for k, v in w.items() if k != "running_s"} for w in detail1.json()["team"]] == [{k: v for k, v in w.items() if k != "running_s"} for w in s1["workers"]]
    assert detail1.json()["team"][0]["running_s"] >= s1["workers"][0]["running_s"] and s1["workers_complete"] is True
    assert [(w["role"], w["depth"], w["agent"]) for w in by_id["epic:2"]["workers"]] == [("worker", 1, "claude")]
    # B01-OPEN-PR-REUSED-ID: PR #88 joins canonical hot run despite archived older attempt listed first.
    assert s1["pull_requests"] == [{"name": "PR #88", "url": f"https://github.com/{pub_repo}/pull/88"}]
    assert s1["pull_requests_complete"] is True
    # CTO unknown-custody row: never fabricates complete zero team/PRs/24h results.
    cto = by_id["cto"]
    assert cto["state"] == "running" and cto["workers"] is None and cto["workers_complete"] is False
    assert cto["pull_requests"] is None and cto["pull_requests_complete"] is False
    assert cto["results_24h"]["status"] == "unknown" and cto["results_24h"]["complete"] is False
    assert detail_cto.json()["team"] is None and detail_cto.json()["history_24h"]["status"] == "unknown"

    # Unverifiable non-review PR branch mismatch must mark pull_requests_complete False rather than silently dropping.
    pr_payload["repositories"][0]["pull_requests"].append(
        {"number": 89, "state": "open", "task_reference": "reused-w", "url": f"https://github.com/{pub_repo}/pull/89", "_head_branch": "agy/unrelated-branch"}
    )
    s1_mismatch = next(r for r in local.get("/api/session-streams/v1/coordinators").json()["coordinators"] if r["id"] == "epic:1")
    assert s1_mismatch["pull_requests"] == [{"name": "PR #88", "url": f"https://github.com/{pub_repo}/pull/88"}]
    assert s1_mismatch["pull_requests_complete"] is False


def test_open_pr_same_branch_retry_verifies_canonical_run_and_preserves_current_older_and_incomplete(
    monkeypatch, tmp_path: Path,
) -> None:
    """Defect class: B01-OPEN-PR-REUSED-ID — stale retired same-branch attempt steals open PR credit or unverified run relationship reports complete."""
    import asyncio  # lazy-ok: collector end-to-end test
    import os  # lazy-ok: collector end-to-end test

    from lu_machinery.api import (  # lazy-ok: collector end-to-end test
        delegate_router,
        git_hygiene_router,
        state_helpers,
    )
    from lu_machinery.api.snapshot_collector import SnapshotCollector  # lazy-ok: collector end-to-end test
    from lu_machinery.api.snapshot_store import SNAPSHOT_SPECS_BY_KEY  # lazy-ok: collector end-to-end test

    state_helpers.cache_invalidate()
    pub_repo = "synth-org/synth-pub"
    catalog = {"pub": FleetRepo("pub", pub_repo, "pub", "public-pub", visibility="public")}
    monkeypatch.setattr(delegate_router, "load_fleet_repos", lambda: catalog)
    monkeypatch.setattr(git_hygiene_router, "load_fleet_repos", lambda: catalog)
    monkeypatch.setattr(git_hygiene_router, "_UNKNOWN_SINCE", {})
    monkeypatch.setattr(coordinators, "load_fleet_repos", lambda: catalog)
    monkeypatch.setattr("lu_machinery.api.snapshot_store.load_fleet_repos", lambda: catalog)

    ctx = fixture_context(tmp_path)
    tasks_dir = ctx.roots.batch_state_dir / "tasks"
    archive_dir = tasks_dir / "archive"
    archive_dir.mkdir(parents=True)
    now = datetime.now(UTC).replace(microsecond=0)
    t_aged = (now - timedelta(hours=60)).isoformat().replace("+00:00", "Z")
    t_prev = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    t_curr = (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    expires = (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z")

    # Archived earlier turn and genuine older settled writer (>48h old, archived canonical record across turn succession).
    aged_ts = (now - timedelta(hours=60)).timestamp()
    older_turn_path = archive_dir / "turn-1a.json"
    older_turn_path.write_text(json.dumps({
        "schema_version": 2, "task_id": "turn-1a", "run_nonce": "n1a", "status": "done",
        "agent": "codex", "model": "gpt-6.2-sol", "orchestrator": {"stream": "epic:1"},
        "started_at": t_aged, "finished_at": t_aged, "repository": pub_repo,
    }))
    older_writer_path = archive_dir / "older-w.json"
    older_writer_path.write_text(json.dumps({
        "schema_version": 2, "task_id": "older-w", "run_nonce": "ow-1", "status": "done", "mode": "workspace-write",
        "agent": "agy", "model": "gemini-4-neon-high", "publish_branch": "agy/older-w", "worktree_branch": "agy/older-w",
        "started_at": t_aged, "finished_at": t_aged, "parent_task_id": "turn-1a", "parent_run_nonce": "n1a",
        "parent_stream": "epic:1", "repository": pub_repo,
    }))
    os.utime(older_turn_path, (aged_ts, aged_ts))
    os.utime(older_writer_path, (aged_ts, aged_ts))

    # Active coordinator turns for epic:1 (successor) and epic:2, plus a valid current canonical writer on epic:1.
    (tasks_dir / "turn-1b.json").write_text(json.dumps({
        "schema_version": 2, "task_id": "turn-1b", "run_nonce": "n1b", "status": "running", "pid": os.getpid(),
        "agent": "codex", "model": "gpt-6.2-sol", "orchestrator": {"stream": "epic:1"},
        "started_at": t_prev, "repository": pub_repo,
    }))
    (tasks_dir / "turn-2.json").write_text(json.dumps({
        "schema_version": 2, "task_id": "turn-2", "run_nonce": "n2", "status": "running", "pid": os.getpid(),
        "agent": "codex", "model": "gpt-6.2-sol", "orchestrator": {"stream": "epic:2"},
        "started_at": t_curr, "repository": pub_repo,
    }))
    (tasks_dir / "curr-w.json").write_text(json.dumps({
        "schema_version": 2, "task_id": "curr-w", "run_nonce": "cw-1", "status": "running", "pid": os.getpid(),
        "mode": "workspace-write", "agent": "agy", "model": "gemini-4-neon-high",
        "publish_branch": "agy/curr-w", "worktree_branch": "agy/curr-w",
        "started_at": t_curr, "parent_task_id": "turn-1b", "parent_run_nonce": "n1b",
        "parent_stream": "epic:1", "repository": pub_repo,
    }))
    # Initial never-started attempt under epic:1 on branch agy/reused-71.
    retired_rec = {
        "schema_version": 2, "task_id": "reused-71", "requested_task_id": "reused-71", "run_nonce": "old-nonce",
        "status": "failed", "never_started_reason": "setup_refusal", "pid": None, "mode": "workspace-write",
        "agent": "agy", "model": "gemini-4-neon-high", "publish_branch": "agy/reused-71", "worktree_branch": "agy/reused-71",
        "started_at": t_prev, "finished_at": t_prev, "parent_task_id": "turn-1b", "parent_run_nonce": "n1b",
        "parent_stream": "epic:1", "repository": pub_repo,
    }
    (tasks_dir / "reused-71.json").write_text(json.dumps(retired_rec))

    # Warm active and recent task snapshots BEFORE the same-branch relaunch so inventory still holds only the retired attempt.
    monkeypatch.setattr(delegate_router, "_coordinator_task_liveness", lambda _t, now: "alive")
    delegate_router._TASK_STATE_CACHE.clear()
    monkeypatch.setattr(delegate_router, "_LAST_TASKS_DIR_STR", "")
    delegate_router.active_snapshot(ctx).refresh()
    delegate_router.recent_snapshot(ctx).refresh()

    # Supported retry moves the unspawned record aside as superseded and writes the new canonical run on the SAME branch under epic:2.
    (tasks_dir / "reused-71.json").rename(tasks_dir / "reused-71.20261217T060000000000Z.archived.json")
    current_retry_rec = {
        "schema_version": 2, "task_id": "reused-71", "run_nonce": "new-nonce", "status": "running", "pid": os.getpid(),
        "mode": "workspace-write", "agent": "agy", "model": "gemini-4-neon-high",
        "publish_branch": "agy/reused-71", "worktree_branch": "agy/reused-71",
        "started_at": t_curr, "parent_task_id": "turn-2", "parent_run_nonce": "n2",
        "parent_stream": "epic:2", "repository": pub_repo,
    }
    (tasks_dir / "reused-71.json").write_text(json.dumps(current_retry_rec))

    specs_map = {
        "epic:1": {"name": "PrevEpic", "milestone": "M1", "repository": "pub", "stream_ids": ["epic:1"]},
        "epic:2": {"name": "CurrEpic", "milestone": "M2", "repository": "pub", "stream_ids": ["epic:2"]},
    }
    leases = [
        {"stream_id": "epic:1", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "turn-1b", "holder_instance_id": "n1b", "expires_at": expires, "state": "active"},
        {"stream_id": "epic:2", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "turn-2", "holder_instance_id": "n2", "expires_at": expires, "state": "active"},
    ]
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: specs_map)
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_store", lambda _c: SimpleNamespace(list_remote_projections=lambda: leases))
    monkeypatch.setattr(coordinators, "_seat_streams", lambda _s, _c: {"cto": "epic:99"})
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda _c: {"availability": "available", "items": []})

    pr_nodes = [
        {"number": 71, "title": "Retried same-branch PR", "isDraft": False, "createdAt": t_curr, "headRefName": "agy/reused-71", "isCrossRepository": False, "mergeStateStatus": "CLEAN", "mergeQueueEntry": None, "headRefOid": "abc", "headRef": None},
        {"number": 72, "title": "Valid current PR", "isDraft": False, "createdAt": t_curr, "headRefName": "agy/curr-w", "isCrossRepository": False, "mergeStateStatus": "CLEAN", "mergeQueueEntry": None, "headRefOid": "abc", "headRef": None},
        {"number": 73, "title": "Genuine older PR", "isDraft": False, "createdAt": t_aged, "headRefName": "agy/older-w", "isCrossRepository": False, "mergeStateStatus": "CLEAN", "mergeQueueEntry": None, "headRefOid": "abc", "headRef": None},
    ]
    monkeypatch.setattr(
        git_hygiene_router.github_client,
        "run",
        lambda *_a, **_k: SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"data": {"r0": {"nameWithOwner": pub_repo, "isPrivate": False, "pullRequests": {"totalCount": len(pr_nodes), "nodes": pr_nodes}}}}),
            stderr="",
        ),
    )

    async def _noop() -> None:
        return None

    all_specs = [
        SNAPSHOT_SPECS_BY_KEY["git:pull-requests"],
        SNAPSHOT_SPECS_BY_KEY["coordinators:trusted"],
        SNAPSHOT_SPECS_BY_KEY["coordinators:details:trusted"],
        SNAPSHOT_SPECS_BY_KEY["coordinators:public"],
    ]
    coord_only_specs = [
        SNAPSHOT_SPECS_BY_KEY["coordinators:trusted"],
        SNAPSHOT_SPECS_BY_KEY["coordinators:details:trusted"],
    ]
    collector = SnapshotCollector(ctx, specs=all_specs, include_metrics=False)
    monkeypatch.setattr(collector, "_run_repo_leftovers_refresh", _noop)
    monkeypatch.setattr(collector, "_run_host_load_sample", _noop)
    try:
        assert asyncio.run(collector.run_once()) == {s.key: True for s in all_specs}
        app = api_main.create_app(ctx, snapshot_mode="snapshot", collector_mode="external")
        with (
            TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000)) as trusted,
            TestClient(app, base_url="http://127.0.0.1:8765", client=("198.51.100.1", 50000)) as public,
        ):
            roster = trusted.get("/api/session-streams/v1/coordinators")
            d1 = trusted.get("/api/session-streams/v1/coordinators/epic:1")
            d2 = trusted.get("/api/session-streams/v1/coordinators/epic:2")
            pub = public.get("/api/session-streams/v1/coordinators")
            assert roster.status_code == d1.status_code == d2.status_code == pub.status_code == 200
            assert roster.headers.get("X-Snapshot-Source") == "store"
            assert d1.headers.get("X-Snapshot-Source") == "store"
            assert pub.json()["coordinators"] == [
                {"name": "CTO", "state": "resting"},
                {"name": "CurrEpic", "state": "live"},
                {"name": "PrevEpic", "state": "live"},
            ]
            by_id = {row["id"]: row for row in roster.json()["coordinators"]}
            # Valid current (#72) + genuine older archived (#73) stay on epic:1; retried same-branch (#71) goes ONLY to epic:2.
            assert {pr["name"] for pr in by_id["epic:1"]["pull_requests"]} == {"PR #72", "PR #73"}
            assert by_id["epic:1"]["pull_requests_complete"] is True
            assert [pr["name"] for pr in by_id["epic:2"]["pull_requests"]] == ["PR #71"]
            assert by_id["epic:2"]["pull_requests_complete"] is True
            assert d1.json()["coordinator"]["pull_requests"] == by_id["epic:1"]["pull_requests"]
            assert d2.json()["coordinator"]["pull_requests"] == by_id["epic:2"]["pull_requests"]

            # Incomplete fallbacks (keeping cached Forge PR #71 + stale retired attempt in inventory):
            # 1) Missing canonical record -> neither epic gets #71, both report incomplete.
            (tasks_dir / "reused-71.json").unlink()
            collector_coord = SnapshotCollector(ctx, specs=coord_only_specs, include_metrics=False)
            monkeypatch.setattr(collector_coord, "_run_repo_leftovers_refresh", _noop)
            monkeypatch.setattr(collector_coord, "_run_host_load_sample", _noop)
            try:
                assert asyncio.run(collector_coord.run_once()) == {s.key: True for s in coord_only_specs}
                rows_missing = {row["id"]: row for row in trusted.get("/api/session-streams/v1/coordinators").json()["coordinators"]}
                assert {pr["name"] for pr in rows_missing["epic:1"]["pull_requests"]} == {"PR #72", "PR #73"}
                assert rows_missing["epic:2"]["pull_requests"] is None
                assert rows_missing["epic:1"]["pull_requests_complete"] is False
                assert rows_missing["epic:2"]["pull_requests_complete"] is False

                # 2) Unspawned canonical record on disk -> never credited, join incomplete.
                (tasks_dir / "reused-71.json").write_text(json.dumps(retired_rec))
                assert asyncio.run(collector_coord.run_once()) == {s.key: True for s in coord_only_specs}
                rows_unspawned = {row["id"]: row for row in trusted.get("/api/session-streams/v1/coordinators").json()["coordinators"]}
                assert {pr["name"] for pr in rows_unspawned["epic:1"]["pull_requests"]} == {"PR #72", "PR #73"}
                assert rows_unspawned["epic:2"]["pull_requests"] is None
                assert rows_unspawned["epic:1"]["pull_requests_complete"] is False
                assert rows_unspawned["epic:2"]["pull_requests_complete"] is False

                # 3) Mismatched parent run relationship on canonical run -> never credited, join incomplete.
                (tasks_dir / "reused-71.json").write_text(json.dumps({**current_retry_rec, "parent_run_nonce": "stale-parent-nonce"}))
                assert asyncio.run(collector_coord.run_once()) == {s.key: True for s in coord_only_specs}
                rows_bad_parent = {row["id"]: row for row in trusted.get("/api/session-streams/v1/coordinators").json()["coordinators"]}
                assert {pr["name"] for pr in rows_bad_parent["epic:1"]["pull_requests"]} == {"PR #72", "PR #73"}
                assert rows_bad_parent["epic:2"]["pull_requests"] is None
                assert rows_bad_parent["epic:1"]["pull_requests_complete"] is False
                assert rows_bad_parent["epic:2"]["pull_requests_complete"] is False

                # 4) Canonical run branch mismatch while retired inventory candidate still matches branch -> incomplete, no credit.
                (tasks_dir / "reused-71.json").write_text(json.dumps({
                    **current_retry_rec, "publish_branch": "agy/other-branch", "worktree_branch": "agy/other-branch",
                }))
                assert asyncio.run(collector_coord.run_once()) == {s.key: True for s in coord_only_specs}
                rows_bad_branch = {row["id"]: row for row in trusted.get("/api/session-streams/v1/coordinators").json()["coordinators"]}
                assert {pr["name"] for pr in rows_bad_branch["epic:1"]["pull_requests"]} == {"PR #72", "PR #73"}
                assert rows_bad_branch["epic:2"]["pull_requests"] is None
                assert rows_bad_branch["epic:1"]["pull_requests_complete"] is False
                assert rows_bad_branch["epic:2"]["pull_requests_complete"] is False
            finally:
                collector_coord.close()
    finally:
        collector.close()
        state_helpers.cache_invalidate()


def test_free_text_report_extracts_labelled_fields_without_guessing_or_leaking(monkeypatch, tmp_path: Path) -> None:
    """Defect class: free-text reports to claude-cto lose Landed/Needs/Next, guess unlabelled prose, or leak paths."""
    ctx = fixture_context(tmp_path)
    plane = tmp_path / "comms"
    monkeypatch.setattr(coordinators, "_plane_root", lambda _c: plane)
    read_connection = coordinators._read_connection
    monkeypatch.setattr(coordinators, "_read_connection", lambda c: read_connection(c, plane_root=plane))
    now = datetime.now(UTC).replace(microsecond=0)
    with AuthorityService(root=plane) as service:
        service.publish_message(
            sender="turn-a1-lead1", recipients=["claude-cto"], kind="status",
            body=json.dumps({"schema": "coordinator-report.v1", "landed": "PR #101 merged.", "moving": "Running checks.", "stuck": "", "need": ""}),
            created_at=(now - timedelta(seconds=60)).isoformat(),
        )
        service.publish_message(
            sender="turn-a1-lead1", recipients=["claude-cto"], kind="report",
            body="Needs: CTO decision on A1 retry cap.\nNext: Hand over to next A1 lead.\n",
            created_at=(now - timedelta(seconds=30)).isoformat(),
        )
        service.publish_message(
            sender="turn-a1-lead1", recipients=["claude-cto"], kind="status",
            body="Just checking in without any labels.",
            created_at=(now - timedelta(seconds=20)).isoformat(),
        )
        service.publish_message(
            sender="turn-a1-lead1", recipients=["claude-cto"], kind="report",
            body="Landed: /home/ops/secret leaked path",
            created_at=(now - timedelta(seconds=10)).isoformat(),
        )
    turn = {"task_id": "turn-a1-lead1", "started_at": (now - timedelta(minutes=5)).isoformat()}
    at, payload = coordinators._last_report(ctx, turn, now)
    assert at == (now - timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
    assert payload == {
        "landed": "PR #101 merged.", "moving": "Running checks.", "stuck": "",
        "landed_at": (now - timedelta(seconds=60)).isoformat().replace("+00:00", "Z"),
        "need": "CTO decision on A1 retry cap.", "next": "Hand over to next A1 lead.",
    }
    # Unlabelled prose alone is never guessed as landed or needs.
    assert coordinators._last_report(ctx, {**turn, "started_at": (now - timedelta(seconds=25)).isoformat()}, now) == (None, None)


def test_owners_roster_streamless_areas_attention_and_ledger_without_invention(monkeypatch, tmp_path: Path) -> None:
    """Defect class: streamless CTO areas, >3h silent/ended-without-successor attention, or area ledgers drop or invent records."""
    from lu_machinery.session_streams.model import LeaseHolder

    now = datetime.now(UTC).replace(microsecond=0)
    t_old_start = (now - timedelta(hours=8)).isoformat().replace("+00:00", "Z")
    t_old_end = (now - timedelta(hours=5)).isoformat().replace("+00:00", "Z")
    t_curr_start = (now - timedelta(hours=4)).isoformat().replace("+00:00", "Z")
    expires = (now + timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    pub_repo, mach_repo = "learn-ukrainian/learn-ukrainian", "agentic-machinery/machinery"
    ctx = fixture_context(tmp_path)
    store = ctx.stores.session_streams_store
    # Seed a legacy native session on epic:7994 so the ledger combines lease sessions + task records without leaking IDs.
    holder = LeaseHolder("claude", "claude-cli", "inst-secret", process_id=9911, task_id="legacy-hidden")
    lease_rec, _ = store.claim_remote_session(
        stream_id="epic:7994", holder=holder, lineage_id="lin-1", ttl_seconds=900,
        session_id="sess-secret-7994", lease_id="lease-secret-7994",
    )
    store.release_remote_session(lease_rec)

    specs = {
        "epic:7994": {"name": "A1 lessons", "milestone": "Rebuild A1", "answers_for": "A1 builds", "repository": "public", "stream_ids": ["epic:7994"], "silence_minutes": 180},
        "epic:5703": {"name": "Disk, Git and GitHub hygiene", "milestone": "Hygiene", "answers_for": "Disk and Git hygiene", "repository": "public", "stream_ids": ["epic:5703"], "silence_minutes": 180},
        "epic:4431": {"name": "History and lives", "milestone": "BIO", "answers_for": "History and lives", "repository": "public", "stream_ids": ["epic:4431"], "silence_minutes": 180, "configured_owner": "none"},
        "epic:2836": {"name": "Folk stories", "milestone": "Folk", "answers_for": "Folk stories", "repository": "public", "stream_ids": ["epic:2836"], "silence_minutes": 180, "resting": True},
        "area:routing": {"name": "Model, account and server routing", "milestone": "Routing", "answers_for": "Model, account and server placement", "repository": "machinery", "ticket_number": 3584, "stream_ids": [], "streamless": True, "configured_owner": "cto", "silence_minutes": 180},
        "area:regular-prompts": {"name": "Regular prompts", "milestone": "Prompts", "answers_for": "Scheduled prompts", "repository": "machinery", "ticket_number": 3729, "stream_ids": [], "streamless": True, "configured_owner": "cto", "silence_minutes": 180},
    }
    prev_a1 = {"task_id": "turn-a1-lead0", "run_nonce": "na0", "orchestrator": {"stream": "epic:7994"}, "status": "done", "agent": "agy", "model": "gemini-4-neon-high", "started_at": t_old_start, "finished_at": t_old_end, "orchestrator_handoff_receipt": {"outcome": "handoff", "successor": "turn-a1-lead1"}, "repository": pub_repo}
    curr_a1 = {"task_id": "turn-a1-lead1", "run_nonce": "na1", "orchestrator": {"stream": "epic:7994"}, "status": "running", "agent": "codex", "model": "gpt-6.2-sol", "started_at": t_curr_start, "hard_timeout": 21600, "orchestrator_handoff_receipt": {"successor": "turn-a1-lead2"}, "repository": pub_repo, "liveness": "alive"}
    ended_hyg = {"task_id": "turn-hygiene1", "run_nonce": "nh1", "orchestrator": {"stream": "epic:5703"}, "status": "done", "agent": "codex", "model": "gpt-6.2-sol", "started_at": t_old_start, "finished_at": t_old_end, "repository": pub_repo}
    prev_a1_pr = {"task_id": "w-a1-old", "run_nonce": "wa0", "status": "done", "mode": "workspace-write", "delivery_pr": f"{pub_repo}#501", "delivery_merge_sha": "a" * 40, "delivery_merged_at": t_old_end, "started_at": t_old_start, "finished_at": t_old_end, "parent_task_id": "turn-a1-lead0", "parent_run_nonce": "na0", "parent_stream": "epic:7994", "repository": pub_repo}
    route_worker = {"task_id": "cto-neonroute1", "run_nonce": "nr1", "agent": "agy", "model": "gemini-4-neon-high", "mode": "workspace-write", "status": "running", "started_at": t_curr_start, "ticket": f"{mach_repo}#3584", "repository": mach_repo, "liveness": "alive"}
    route_landed = {"task_id": "cto-neonroute0", "run_nonce": "nr0", "agent": "codex", "model": "gpt-6.2-sol", "mode": "workspace-write", "status": "done", "started_at": t_old_start, "finished_at": t_old_end, "ticket": f"{mach_repo}#3584", "delivery_pr": f"{mach_repo}#3810", "delivery_merge_sha": "b" * 40, "delivery_merged_at": t_old_end, "repository": mach_repo}
    disk_full = {("turn-a1-lead0", "na0"): prev_a1, ("turn-a1-lead1", "na1"): curr_a1, ("turn-hygiene1", "nh1"): ended_hyg}
    leases = [
        {"stream_id": "epic:99", "holder_harness": "native", "holder_agent": "claude", "expires_at": expires, "state": "active"},
        {"stream_id": "epic:7994", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "turn-a1-lead1", "holder_instance_id": "na1", "expires_at": expires, "state": "active"},
        {"stream_id": "epic:5703", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "turn-hygiene1", "holder_instance_id": "nh1", "expires_at": t_old_end, "state": "released"},
    ]
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: specs)
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(store, "list_remote_projections", lambda: leases)
    monkeypatch.setattr(coordinators, "_seat_streams", lambda _s, _c: {"cto": "epic:99"})
    monkeypatch.setattr(coordinators, "active_snapshot", lambda _c: SimpleNamespace(read_stored=lambda wake=False: ({"live_by_repository": {pub_repo: 1, mach_repo: 1}, "tasks": [], "coordinator_active": [curr_a1, route_worker], "coordinator_incomplete": False, "coordinator_unreadable": 0}, 2.0)))
    monkeypatch.setattr(coordinators, "recent_snapshot", lambda _c: SimpleNamespace(read_stored=lambda wake=False: ({"coordinator_inventory": {"records": [prev_a1, curr_a1, ended_hyg, prev_a1_pr, route_worker, route_landed], "incomplete": False, "unreadable": 0}}, 2.0)))
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda _c: ({"public": pub_repo, "machinery": mach_repo}, [], True))
    monkeypatch.setattr(coordinators, "_last_report", lambda _c, t, _n: (t_old_end, {"landed": "Shipped A1 batch.", "moving": "Done.", "stuck": "", "need": ""}) if t["task_id"] == "turn-a1-lead0" else (None, None))
    monkeypatch.setattr(coordinators.task_store, "read", lambda tid, nonce=None, **kw: disk_full.get((tid, nonce)))
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda _c: {"availability": "available", "items": [
        {"lane": "machinery", "since": t_curr_start, "what": "Approve routing rule", "blocks": {"public": [{"repo": "machinery", "number": 3584}]}},
    ]})

    app = _client(ctx).app
    local = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    rows = {r["id"]: r for r in local.get("/api/session-streams/v1/coordinators").json()["coordinators"]}

    # A1 lessons: silent > 3h (started 4h ago, no report), has until_at from hard_timeout and next successor.
    a1 = rows["epic:7994"]
    assert a1["owner_state"] == "silent" and a1["attention"] is True and a1["since_at"] == t_curr_start
    assert a1["until_at"] == (now + timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    assert a1["next"] == "turn-a1-lead2"
    # Hygiene: expected area whose turn ended without a successor -> attention=True, ended_without_successor.
    hyg = rows["epic:5703"]
    assert hyg["owner_state"] == "ended_without_successor" and hyg["attention"] is True and hyg["attention_reason"] == "ended_without_successor"
    # History and lives: unowned (not folded as resting). Folk stories: resting (folded).
    assert rows["epic:4431"]["owner_state"] == "unowned" and rows["epic:4431"]["resting"] is False
    assert rows["epic:2836"]["owner_state"] == "resting" and rows["epic:2836"]["resting"] is True
    # Streamless CTO areas: inherit CTO live state, match workers & 24h deliveries by ticket #3584.
    routing = rows["area:routing"]
    assert routing["owner_label"] == "CTO" and routing["owner_state"] == "works" and routing["goal"]["ticket"] == f"{mach_repo}#3584"
    assert len(routing["workers"]) == 1 and routing["workers"][0]["model"] == "gemini-4-neon"
    assert routing["results_24h"]["merged_prs_count"] == 1
    assert rows["area:regular-prompts"]["owner_label"] == "CTO" and rows["area:regular-prompts"]["goal"]["ticket"] == f"{mach_repo}#3729"

    # Detail ledger for stream-backed epic:7994 combines task records + non-turn lease sessions without leaking secret IDs.
    d_a1 = local.get("/api/session-streams/v1/coordinators/epic:7994")
    assert d_a1.status_code == 200
    assert not any(secret in d_a1.text for secret in ("sess-secret-7994", "lease-secret-7994", "inst-secret", "na0", "na1"))
    a1_ledger = d_a1.json()["ledger"]
    assert a1_ledger["sources"] == {"leases": "ok", "task_records": "ok", "reports": "ok", "tracker": "ok"}
    prev_entry = next(e for e in a1_ledger["entries"] if e["started_at"] == t_old_start)
    assert prev_entry["handover"] == "Handoff recorded" and prev_entry["landed_summary"] == "Shipped A1 batch."
    assert [p["name"] for p in prev_entry["landed"]] == ["PR #501"]
    assert any(e["source"] == "lease" and e["owner"] == "claude" for e in a1_ledger["entries"])

    # Detail ledger for streamless area:routing exposes ticket tasks + tracker open points, and 403s untrusted callers.
    d_route = local.get("/api/session-streams/v1/coordinators/area:routing")
    assert d_route.status_code == 200
    r_ledger = d_route.json()["ledger"]
    assert r_ledger["sources"]["leases"] == "not_applicable"
    assert any(e["ended_at"] == t_old_end and [p["name"] for p in e["landed"]] == ["PR #3810"] for e in r_ledger["entries"])
    assert [p["summary"] for p in r_ledger["open_points"]] == ["Approve routing rule"]
    assert TestClient(app).get("/api/session-streams/v1/coordinators/area:routing").status_code == 403
    # Public list stays strictly 2-field and includes live streamless CTO areas.
    pub = TestClient(app).get("/api/session-streams/v1/coordinators").json()["coordinators"]
    assert all(set(r) == {"name", "state"} for r in pub)
    assert {"name": "Model, account and server routing", "state": "live"} in pub


def test_streamless_roster_parses_history_once_per_snapshot(monkeypatch, tmp_path: Path) -> None:
    """Several streamless areas must not reparse each historical ticket within one snapshot."""
    ctx = fixture_context(tmp_path)
    repos = {"machinery": "example/machinery", "public": "example/public"}
    areas = {
        f"area:{name}": {"name": name, "milestone": name, "answers_for": name, "repository": repo,
                         "ticket_number": ticket, "stream_ids": [], "streamless": True}
        for name, repo, ticket in (("machinery", "machinery", 42), ("public", "public", 42), ("other", "machinery", 43))
    }
    now = datetime.now(UTC).replace(microsecond=0)
    tied = (now - timedelta(hours=4)).isoformat()
    newest = (now - timedelta(hours=2)).isoformat()
    finished = (now - timedelta(hours=1)).isoformat()

    def row(task_id, ticket, *, nonce="run", agent="codex", started_at=tied, **extra):
        return {"task_id": task_id, "run_nonce": nonce, "agent": agent, "ticket": ticket,
                "status": "done", "started_at": started_at, "finished_at": finished, **extra}

    noise = [row(f"noise-{i}", f"example/unrelated#{i}") for i in range(1, 257)]
    noise_tickets = {r["ticket"] for r in noise}
    old_active = row("active", "example/public#42", agent="claude")
    current = {**old_active, "ticket": "  Machinery#42  ", "status": "running", "liveness": "alive"}
    history = [
        *noise,
        row("duplicate", "mAcHiNeRy#42", agent="agy"),
        old_active,
        row("duplicate", "EXAMPLE/MACHINERY#42", agent="claude"),
        row("duplicate", "machinery#42", nonce="retry", agent="agy"),
        row("recent", "example/machinery#42", started_at=newest),
        row("public-work", "example/public#42"),
        row("orchestrator", "example/machinery#42", orchestrator={"stream": "epic:1"}),
        row("bare", "#42"),
        row("malformed", "example/machinery#042"),
        row("absent", None),
        row("marker", "none"),
        row("object", {"number": 42}),
    ]
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: areas)
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "load_fleet_seat_roster", lambda: ([], None, None))
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda _c: (repos, [], True))
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda _c: None)
    monkeypatch.setattr(coordinators, "active_snapshot", lambda _c: SimpleNamespace(
        read_stored=lambda: ({"coordinator_active": [current]}, 0.0),
    ))
    monkeypatch.setattr(coordinators, "recent_snapshot", lambda _c: SimpleNamespace(
        read_stored=lambda wake=False: ({"coordinator_inventory": {"records": history, "incomplete": True}}, 0.0),
    ))
    normalize = coordinators.telemetry_emit.ticket_reference
    history_parses = 0

    def count_noise_ticket(value):
        nonlocal history_parses
        if isinstance(value, str) and value in noise_tickets:
            history_parses += 1
        return normalize(value)

    monkeypatch.setattr(coordinators.telemetry_emit, "ticket_reference", count_noise_ticket)
    url = "/api/session-streams/v1/coordinators"
    public = _client(ctx)
    assert public.get(url).status_code == 200
    assert public.get(f"{url}/area:machinery").status_code == 403
    assert history_parses == 0

    owner = TestClient(public.app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    for snapshot_number in (1, 2):
        response = owner.get(url, params={"view": "details"})
        assert response.status_code == 200
        details = response.json()["details"]
        machinery = details["area:machinery"]
        assert machinery["ledger"]["sources"]["task_records"] == "partial"
        assert machinery["history_24h"]["finished_jobs"] == 3
        assert machinery["history_24h"]["complete"] is False
        assert [(r["owner"], r["state"]) for r in machinery["ledger"]["entries"]] == [
            ("codex", "done"), ("claude", "done"), ("claude", "running"), ("agy", "done"),
        ]
        assert len(details["area:public"]["ledger"]["entries"]) == 1
        assert details["area:public"]["history_24h"]["finished_jobs"] == 1
        assert details["area:other"]["ledger"]["entries"] == []
        assert history_parses == snapshot_number * len(noise)


def test_pr3856_carried_p2_fixes_cleared_reports_open_pr_newest_sessions_and_stale_active(monkeypatch, tmp_path: Path) -> None:
    """Defect class: cleared report fields resurrect, open scoped PRs show as landed, >20 sessions drop newest, or stale active snapshot suppresses ended-without-successor."""
    from lu_machinery.session_streams.model import LeaseHolder

    now = datetime.now(UTC).replace(microsecond=0)
    # 1. Newer coordinator-report.v1 clearing need/stuck must NOT resurrect older values.
    ctx = fixture_context(tmp_path)
    plane = tmp_path / "comms"
    monkeypatch.setattr(coordinators, "_plane_root", lambda _c: plane)
    read_conn = coordinators._read_connection
    monkeypatch.setattr(coordinators, "_read_connection", lambda c: read_conn(c, plane_root=plane))
    with AuthorityService(root=plane) as service:
        service.publish_message(sender="t-clear", recipients=["claude-cto"], kind="status",
                                body=json.dumps({"schema": "coordinator-report.v1", "landed": "PR #1", "moving": "Working", "stuck": "Old blocker", "need": "Old ask"}),
                                created_at=(now - timedelta(seconds=60)).isoformat())
        service.publish_message(sender="t-clear", recipients=["claude-cto"], kind="status",
                                body=json.dumps({"schema": "coordinator-report.v1", "landed": "PR #1", "moving": "Clear now", "stuck": "", "need": ""}),
                                created_at=(now - timedelta(seconds=20)).isoformat())
    _, rep = coordinators._last_report(ctx, {"task_id": "t-clear", "started_at": (now - timedelta(minutes=5)).isoformat()}, now)
    assert rep == {"landed": "PR #1", "moving": "Clear now", "stuck": "", "need": ""}

    # 2. >20 non-turn sessions retain the newest session in ledger, open scoped PR is NOT landed, and stale active snapshot still flags ended-without-successor.
    store = ctx.stores.session_streams_store
    for i in range(21):
        h = LeaseHolder("claude", "claude-cli", f"inst-{i}", process_id=1000 + i)
        ts_open = now - timedelta(hours=30 - i)
        lr, _ = store.claim_remote_session(stream_id="epic:7994", holder=h, lineage_id=f"lin-{i}", ttl_seconds=600, session_id=f"sess-{i}", lease_id=f"lease-{i}", now=ts_open)
        store.release_remote_session(lr, now=ts_open + timedelta(minutes=5))
    t_old = (now - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    t_end = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    mach_repo = "agentic-machinery/machinery"
    ended_turn = {"task_id": "t-ended", "run_nonce": "ne1", "orchestrator": {"stream": "epic:7994"}, "status": "done", "agent": "codex", "model": "gpt-6.2-sol", "started_at": t_old, "finished_at": t_end, "repository": mach_repo}
    open_scoped = {"task_id": "w-open", "run_nonce": "wo1", "status": "done", "mode": "workspace-write", "delivery_pr": f"{mach_repo}#456", "started_at": t_old, "finished_at": t_end, "ticket": f"{mach_repo}#3584", "repository": mach_repo}
    specs = {
        "epic:7994": {"name": "A1 lessons", "milestone": "A1", "answers_for": "A1", "repository": "machinery", "stream_ids": ["epic:7994"], "silence_minutes": 180},
        "area:routing": {"name": "Routing", "milestone": "Routing", "answers_for": "Routing", "repository": "machinery", "ticket_number": 3584, "stream_ids": [], "streamless": True, "configured_owner": "cto", "silence_minutes": 180},
    }
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: specs)
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(store, "list_remote_projections", lambda: [
        {"stream_id": "epic:7994", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "t-ended", "holder_instance_id": "ne1", "expires_at": t_end, "state": "released"},
    ])
    monkeypatch.setattr(coordinators, "_seat_streams", lambda _s, _c: {"cto": "epic:99"})
    monkeypatch.setattr(coordinators, "active_snapshot", lambda _c: SimpleNamespace(read_stored=lambda wake=False: ({"live_by_repository": {}, "tasks": [], "coordinator_active": []}, 120.0)))
    monkeypatch.setattr(coordinators, "recent_snapshot", lambda _c: SimpleNamespace(read_stored=lambda wake=False: ({"coordinator_inventory": {"records": [ended_turn, open_scoped], "incomplete": False, "unreadable": 0}}, 5.0)))
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda _c: ({"machinery": mach_repo}, [], True))
    monkeypatch.setattr(coordinators, "_last_report", lambda _c, _t, _n: (None, None))
    monkeypatch.setattr(coordinators.task_store, "read", lambda tid, nonce=None, **kw: ended_turn if tid == "t-ended" else None)
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda _c: {"availability": "available", "items": []})

    local = TestClient(_client(ctx).app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    rows = {r["id"]: r for r in local.get("/api/session-streams/v1/coordinators").json()["coordinators"]}
    # Vacant CTO (empty lease store) is missing, not ended_without_successor; released A1 turn stays ended_without_successor even when active snapshot is stale (120s).
    assert rows["cto"]["owner_state"] == "missing" and rows["cto"]["attention"] is True
    assert rows["area:routing"]["owner_state"] == "missing" and rows["area:routing"]["attention"] is True
    assert rows["epic:7994"]["owner_state"] == "ended_without_successor" and rows["epic:7994"]["attention"] is True
    # Open scoped delivery without delivery_merge_sha must NOT appear in streamless ledger landed PRs.
    r_ledger = local.get("/api/session-streams/v1/coordinators/area:routing").json()["ledger"]
    assert r_ledger["entries"] and r_ledger["entries"][0]["landed"] == []
    # Newest of 21 lease sessions must be retained in the 20-entry ledger.
    a1_ledger = local.get("/api/session-streams/v1/coordinators/epic:7994").json()["ledger"]
    newest_iso = (now - timedelta(hours=10)).isoformat().replace("+00:00", "Z")
    assert any(e["source"] == "lease" and e["started_at"] == newest_iso for e in a1_ledger["entries"])

    # 3. F1 & F7: a native driver lease (TTL-expired OR released in the real store) without a successor reports ended_without_successor + attention; an unreadable dispatch-turn lease stays unknown without attention.
    monkeypatch.undo()
    ctx_nat = fixture_context(tmp_path / "native_ttl")
    nat_store = ctx_nat.stores.session_streams_store
    nat_h = LeaseHolder("claude", "claude-cli", "nat-ttl", process_id=2001)
    lr_ttl, _ = nat_store.claim_remote_session(stream_id="epic:7994", holder=nat_h, lineage_id="lin-ttl", ttl_seconds=600, session_id="sess-ttl", lease_id="lease-ttl", now=now - timedelta(hours=2))
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: specs)
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_seat_streams", lambda _s, _c: {"cto": "epic:99"})
    monkeypatch.setattr(coordinators, "active_snapshot", lambda _c: SimpleNamespace(read_stored=lambda wake=False: ({"live_by_repository": {}, "tasks": [], "coordinator_active": []}, 5.0)))
    monkeypatch.setattr(coordinators, "recent_snapshot", lambda _c: SimpleNamespace(read_stored=lambda wake=False: ({"coordinator_inventory": {"records": [], "incomplete": False, "unreadable": 0}}, 5.0)))
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda _c: ({"machinery": mach_repo}, [], True))
    monkeypatch.setattr(coordinators, "_last_report", lambda _c, _t, _n: (None, None))
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda _c: {"availability": "available", "items": []})
    nat_local = TestClient(_client(ctx_nat).app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    ttl_rows = {r["id"]: r for r in nat_local.get("/api/session-streams/v1/coordinators").json()["coordinators"]}
    assert ttl_rows["epic:7994"]["owner_state"] == "ended_without_successor" and ttl_rows["epic:7994"]["roster_state"] == "ended" and ttl_rows["epic:7994"]["attention"] is True and ttl_rows["epic:7994"]["resting"] is False
    nat_store.release_remote_session(lr_ttl, now=now - timedelta(hours=1))
    rel_rows = {r["id"]: r for r in nat_local.get("/api/session-streams/v1/coordinators").json()["coordinators"]}
    assert rel_rows["epic:7994"]["owner_state"] == "ended_without_successor" and rel_rows["epic:7994"]["roster_state"] == "ended" and rel_rows["epic:7994"]["attention"] is True
    # F7: released dispatch-turn lease with unreadable task record stays unknown, not ended_without_successor.
    monkeypatch.setattr(nat_store, "list_remote_projections", lambda: [
        {"stream_id": "epic:7994", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "t-broken", "holder_instance_id": "nb1", "expires_at": t_end, "state": "released"},
    ])
    monkeypatch.setattr(coordinators.task_store, "read", lambda tid, nonce=None, **kw: (_ for _ in ()).throw(coordinators.task_store.TaskRecordError("corrupt")))
    unr_rows = {r["id"]: r for r in nat_local.get("/api/session-streams/v1/coordinators").json()["coordinators"]}
    assert unr_rows["epic:7994"]["state"] == "unknown" and unr_rows["epic:7994"]["owner_state"] == "unknown" and unr_rows["epic:7994"]["attention"] is False


def test_owner_message_keeps_contact_without_guessing_and_three_lines_clear_old_asks(monkeypatch, tmp_path):
    """Ordinary messages keep a lead from looking silent without publishing unlabelled or unsafe text."""
    ctx = fixture_context(tmp_path)
    plane = tmp_path / "comms"
    monkeypatch.setattr(coordinators, "_plane_root", lambda _: plane)
    read = coordinators._read_connection
    monkeypatch.setattr(coordinators, "_read_connection", lambda c: read(c, plane_root=plane))
    now = datetime(2026, 12, 27, 0, 30, tzinfo=UTC)
    monkeypatch.setattr(coordinators, "datetime", type("Clock", (datetime,), {"now": staticmethod(lambda _tz: now)}))
    start = now - timedelta(hours=5)
    turn = {"task_id": "lead", "started_at": start.isoformat(), "status": "running", "run_nonce": "run",
            "model": "gpt-6.2-sol", "resolved_model": "unknown", "liveness": "alive"}
    lease = {"stream_id": "epic:1", "state": "active", "holder_harness": "dispatch-turn",
             "holder_agent": "codex", "expires_at": (now + timedelta(hours=1)).isoformat()}
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: {
        "epic:1": {"name": "Area", "stream_ids": ["epic:1"], "silence_minutes": 60}})
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_store", lambda _: SimpleNamespace(list_remote_projections=lambda: [lease]))
    monkeypatch.setattr(coordinators, "_turn_for_lease", lambda *_: turn)
    monkeypatch.setattr(coordinators, "_coordinator_tasks", lambda _: ({"lead": turn}, 0))
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda _: ({}, [], True))
    local = TestClient(_client(ctx).app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))

    def row():
        return local.get("/api/session-streams/v1/coordinators/epic:1").json()["coordinator"]

    with AuthorityService(root=plane) as service:
        def send(minutes, body, sender="lead"):
            service.publish_message(sender=sender, recipients=["claude-cto"], kind="message", body=body,
                                    created_at=(now - timedelta(minutes=minutes)).isoformat())

        send(301, "Next: Previous turn")
        send(10, "Next: Other sender", "elsewhere")
        assert row()["owner_state"] == "silent"
        send(9, "Personal notes without labels")
        contact = row()
        assert contact["owner_state"] == "works" and contact["model"] == turn["model"]
        assert contact["next"] is None and contact["last_report_at"] is None
        assert "Personal" not in str(contact)
        # A partial report after midnight must not re-date the prior day's finished work.
        send(40, "Finished today: Prior batch\nNext: Review drills\nStuck: None")
        send(8, "Next: Review exercises")
        rollover = row()
        assert rollover["next"] == "Review exercises" and rollover["landed"] is None
        send(7.5, "Needs: approval")
        send(7, "Finished today: Checked lessons\nNext: Review drills\nStuck: None")
        send(6, "Next: /unsafe/location")
        status = row()
        assert status["next"] == "Review drills" and status["landed"] == "Checked lessons"
        assert not status["need"] and status["blocker"] == "None reported" and not status["waits"]

        service.publish_message(
            sender="lead", recipients=["claude-cto"], kind="status",
            body=json.dumps({"schema": "coordinator-report.v1", "landed": "Checked 81 %",
                             "moving": "2 of 3 and/or later", "stuck": "/private/path", "need": ""}),
            created_at=(now - timedelta(minutes=5)).isoformat(),
        )
        partial = row()
        assert partial["report_state"] == "reported" and partial["last_report_at"] == "2026-12-27T00:25:00Z"
        assert partial["landed"] == "Checked 81 %" and partial["task"] == "2 of 3 and/or later"
        assert partial["blocker"] is None and not partial["waits"] and "/private" not in str(partial)
        assert partial["report_partial_at"] == partial["last_report_at"]
        send(4, "Next: Review remaining lessons")
        later = row()
        assert later["last_report_at"] == "2026-12-27T00:26:00Z"
        assert later["report_partial_at"] == partial["last_report_at"] and later["blocker"] is None
        send(3, "Stuck: None")
        assert not row().get("report_partial_at")


def test_private_external_area_never_in_public_roster_and_cto_only_once(monkeypatch, tmp_path):
    """Private registrations leak to public readers, duplicate CTO streams or display resolved asks."""
    ctx = fixture_context(tmp_path)
    monkeypatch.setattr(coordinators, "load_config_data", lambda _: {
        "streams": [], "external_areas": [{"id": "sample", "name": "Private example", "lead": "Outside lead"}]})
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: {
        "epic:99": {"name": "Duplicate", "stream_ids": ["epic:99", "epic:100"]}})
    monkeypatch.setattr(coordinators, "_seat_streams", lambda *_: {"cto": "epic:99"})
    monkeypatch.setattr(coordinators, "_store", lambda _: SimpleNamespace(list_remote_projections=list))
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda _: ({}, [], True))
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda _: {"availability": "available", "items": [
        {"lane": "cto", "what": str(i), "since": f"2026-01-0{i}T00:00:00Z", "resolved_at": "2026-01-10T00:00:00Z" if i == 7 else None}
        for i in [3, 5, 1, 2, 4, 6, 7]]})
    app = _client(ctx).app
    local = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    path = "/api/session-streams/v1/coordinators"
    rows = {r["id"]: r for r in local.get(path).json()["coordinators"]}
    assert set(rows) == {"cto", "area:sample"}
    assert rows["area:sample"]["owner_label"] == "Outside lead"
    assert [w["summary"] for w in rows["cto"]["waits"]] == ["6", "5", "4", "3", "2"]
    assert local.get(path + "/epic:100").json()["coordinator"]["id"] == "cto"
    assert TestClient(app).get(path).json()["coordinators"] == [{"name": "CTO", "state": "resting"}]


def test_daily_merges_exclude_yesterday_and_unrelated_ambiguity(monkeypatch, tmp_path):
    """A rolling window credits yesterday, or unrelated CTO work hides verified current-day results."""
    ctx = fixture_context(tmp_path)
    now = datetime(2026, 12, 27, 12, tzinfo=UTC)
    monkeypatch.setattr(coordinators, "datetime", type("Clock", (datetime,), {"now": staticmethod(lambda _tz: now)}))
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    repo = "example/public"
    turn = {"task_id": "lead", "run_nonce": "current", "orchestrator": {"stream": "epic:1"}, "status": "running"}
    worker = {"task_id": "child", "run_nonce": "r", "status": "done", "mode": "workspace-write",
              "parent_task_id": "lead", "parent_run_nonce": "current", "parent_stream": "epic:1",
              "finished_at": now.isoformat(), "repository": repo, "delivery_merge_sha": "a" * 40,
              "delivery_prs": [f"{repo}#1", f"{repo}#2"],
              "delivery_pr_merged_at": {f"{repo}#1": (midnight - timedelta(seconds=1)).isoformat(),
                                        f"{repo}#2": midnight.isoformat()}}
    other = {"task_id": "other", "run_nonce": "x", "initiator": "claude-cto", "status": "done", "finished_at": now.isoformat()}
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: {"epic:1": {"name": "Area", "stream_ids": ["epic:1"]}})
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda _: ({"public": repo}, [], True))
    monkeypatch.setattr(coordinators, "_store", lambda _: SimpleNamespace(list_remote_projections=list))
    records = [turn, worker, other]
    monkeypatch.setattr(coordinators, "_stored_inventory", lambda *a, **k: (records, True, 0))
    local = TestClient(_client(ctx).app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    path = "/api/session-streams/v1/coordinators/epic:1"
    result = local.get(path).json()["coordinator"]["results_today"]
    assert result["complete"] and result["merged_prs_count"] == 1
    assert [pr["name"] for pr in result["merged_prs"]] == ["PR #2"]
    worker["parent_run_nonce"] = "stale"
    broken = local.get(path).json()["coordinator"]["results_today"]
    assert not broken["complete"] and broken["reason"] and broken["merged_prs_count"] == 0


def test_area_label_does_not_rename_the_watch_stream(monkeypatch):
    """Owners can describe a lead's remit while the shared watch keeps its registered name."""
    stream = {"epic": 7, "name": "Infrastructure", "area_name": "Maintenance", "milestone": "Clean up"}
    monkeypatch.setattr(coordinators, "load_config_data", lambda _: {"streams": [stream]})
    roster = {"epic:1": {"stream_ids": ["epic:1", "epic:7"]}}
    assert coordinators._expected_coordinators(roster)
    assert roster["epic:1"]["name"] == "Maintenance"
    assert stream["name"] == "Infrastructure"


def test_owners_roster_assigns_hygiene_to_tech_debt_renames_5703_and_lists_monitor(monkeypatch, tmp_path: Path) -> None:
    """Defect class (#3195 AC-01): hygiene still sits under epic:5703 instead of epic:6943, or epic:5703/epic:7919 show stale names."""
    now = datetime(2026, 12, 28, 22, 50, tzinfo=UTC)
    monkeypatch.setattr(coordinators, "datetime", type("Clock", (datetime,), {"now": staticmethod(lambda _tz: now)}))
    started = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    expires = (now + timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    mach_repo = "agentic-machinery/machinery"
    turns = {
        ("turn-debt-lead8", "nd8"): {"task_id": "turn-debt-lead8", "run_nonce": "nd8", "orchestrator": {"stream": "epic:6943"}, "status": "running", "agent": "codex", "model": "gpt-6.3-astra", "started_at": started, "repository": mach_repo, "liveness": "alive"},
        ("turn-ops-lead1", "no1"): {"task_id": "turn-ops-lead1", "run_nonce": "no1", "orchestrator": {"stream": "epic:5703"}, "status": "running", "agent": "claude", "model": "claude-opus-5-6", "started_at": started, "repository": mach_repo, "liveness": "alive"},
        ("turn-monitor-lead1", "nm1"): {"task_id": "turn-monitor-lead1", "run_nonce": "nm1", "orchestrator": {"stream": "epic:7919"}, "status": "running", "agent": "agy", "model": "gemini-4-neon-high", "started_at": started, "repository": mach_repo, "liveness": "alive"},
    }
    leases = [
        {"stream_id": "epic:6943", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "turn-debt-lead8", "holder_instance_id": "nd8", "expires_at": expires, "state": "active"},
        {"stream_id": "epic:5703", "holder_harness": "dispatch-turn", "holder_agent": "claude", "holder_task_id": "turn-ops-lead1", "holder_instance_id": "no1", "expires_at": expires, "state": "active"},
        {"stream_id": "epic:7919", "holder_harness": "dispatch-turn", "holder_agent": "agy", "holder_task_id": "turn-monitor-lead1", "holder_instance_id": "nm1", "expires_at": expires, "state": "active"},
    ]
    ctx = fixture_context(tmp_path)
    monkeypatch.setattr(coordinators, "_store", lambda _c: SimpleNamespace(list_remote_projections=lambda: leases))
    monkeypatch.setattr(coordinators, "_seat_streams", lambda _s, _c: {"cto": "epic:10453"})
    monkeypatch.setattr(coordinators, "active_snapshot", lambda _c: SimpleNamespace(read_stored=lambda wake=False: ({"live_by_repository": {mach_repo: 3}, "tasks": [], "coordinator_active": list(turns.values()), "coordinator_incomplete": False, "coordinator_unreadable": 0}, 1.0)))
    monkeypatch.setattr(coordinators, "recent_snapshot", lambda _c: SimpleNamespace(read_stored=lambda wake=False: ({"coordinator_inventory": {"records": list(turns.values()), "incomplete": False, "unreadable": 0}}, 1.0)))
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda _c: ({"public": "learn-ukrainian/learn-ukrainian.github.io", "machinery": mach_repo}, [], True))
    monkeypatch.setattr(coordinators, "_last_report", lambda _c, _t, _n: (started, {"landed": "", "moving": "Working.", "stuck": "", "need": ""}))
    monkeypatch.setattr(coordinators.task_store, "read", lambda tid, nonce=None, **kw: turns.get((tid, nonce)))
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda _c: {"availability": "available", "items": []})

    local = TestClient(_client(ctx).app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    payload = local.get("/api/session-streams/v1/coordinators").json()
    assert payload["reporting_policy_available"] is True
    rows = {row["id"]: row for row in payload["coordinators"]}

    debt = rows["epic:6943"]
    assert debt["owner_label"] == "codex" and debt["attention"] is False
    assert "hygiene" in debt["name"].casefold() and "technical debt" in debt["name"].casefold()
    assert "disk" in debt["answers_for"].casefold() and "git" in debt["answers_for"].casefold()

    ops = rows["epic:5703"]
    assert ops["name"] == "Servers and security" and ops["owner_label"] == "claude" and ops["attention"] is False
    assert "hygiene" not in ops["answers_for"].casefold()

    mon = rows["epic:7919"]
    assert mon["name"] == "Monitor: API and pages" and mon["owner_label"] == "agy" and mon["attention"] is False
    assert not any(row["name"] == "Disk, Git and GitHub hygiene" for row in payload["coordinators"])


def test_ended_lead_with_planned_next_start_shows_time_without_warning(monkeypatch, tmp_path: Path) -> None:
    """Defect class (#3195 AC-02): an ended owner with a planned future (or <=15m past) next_start still warns as ended without a successor."""
    clock = [datetime(2026, 12, 28, 22, 50, tzinfo=UTC)]
    monkeypatch.setattr(coordinators, "datetime", type("Clock", (datetime,), {"now": staticmethod(lambda _tz: clock[0])}))
    old_start = "2026-12-28T17:50:00Z"
    old_end = "2026-12-28T20:50:00Z"
    pub_repo = "learn-ukrainian/learn-ukrainian.github.io"
    a1_turn = {
        "task_id": "turn-a1-lead4", "run_nonce": "na4", "orchestrator": {"stream": "epic:7994"},
        "status": "done", "agent": "codex", "model": "gpt-6.3-astra",
        "started_at": old_start, "finished_at": old_end, "repository": pub_repo,
        "orchestrator_handoff_receipt": {"outcome": "handoff", "next_start": "2026-12-29T08:05:00Z"},
    }
    films_turn = {
        "task_id": "turn-films-lead1", "run_nonce": "nf1", "orchestrator": {"stream": "epic:14937"},
        "status": "done", "agent": "claude", "model": "claude-opus-5-6",
        "started_at": old_start, "finished_at": old_end, "repository": pub_repo,
        "next_start": "2026-12-29T09:02:00+01:00",
    }
    turns = {(a1_turn["task_id"], a1_turn["run_nonce"]): a1_turn, (films_turn["task_id"], films_turn["run_nonce"]): films_turn}
    leases = [
        {"stream_id": "epic:7994", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "turn-a1-lead4", "holder_instance_id": "na4", "expires_at": old_end, "state": "released"},
        {"stream_id": "epic:14937", "holder_harness": "dispatch-turn", "holder_agent": "claude", "holder_task_id": "turn-films-lead1", "holder_instance_id": "nf1", "expires_at": old_end, "state": "released"},
    ]
    ctx = fixture_context(tmp_path)
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: {
        "epic:7994": {"name": "A1 lessons", "milestone": "A1", "answers_for": "A1", "repository": "public", "stream_ids": ["epic:7994"], "silence_minutes": 180},
        "epic:14937": {"name": "Our films", "milestone": "Films", "answers_for": "Films", "repository": "public", "stream_ids": ["epic:14937"], "silence_minutes": 60},
    })
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_store", lambda _c: SimpleNamespace(list_remote_projections=lambda: leases))
    monkeypatch.setattr(coordinators, "_seat_streams", lambda _s, _c: {"cto": "epic:99"})
    monkeypatch.setattr(coordinators, "active_snapshot", lambda _c: SimpleNamespace(read_stored=lambda wake=False: ({"live_by_repository": {}, "tasks": [], "coordinator_active": [], "coordinator_incomplete": False, "coordinator_unreadable": 0}, 1.0)))
    monkeypatch.setattr(coordinators, "recent_snapshot", lambda _c: SimpleNamespace(read_stored=lambda wake=False: ({"coordinator_inventory": {"records": list(turns.values()), "incomplete": False, "unreadable": 0}}, 1.0)))
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda _c: ({"public": pub_repo}, [], True))
    monkeypatch.setattr(coordinators, "_last_report", lambda _c, _t, _n: (None, None))
    monkeypatch.setattr(coordinators.task_store, "read", lambda tid, nonce=None, **kw: turns.get((tid, nonce)))
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda _c: {"availability": "available", "items": []})

    local = TestClient(_client(ctx).app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    rows = {row["id"]: row for row in local.get("/api/session-streams/v1/coordinators").json()["coordinators"]}
    assert rows["epic:7994"]["next_start"] == "2026-12-29T08:05:00Z"
    assert rows["epic:7994"]["owner_state"] == "planned"
    assert rows["epic:7994"]["attention"] is False and rows["epic:7994"]["attention_reason"] is None
    assert rows["epic:14937"]["next_start"] == "2026-12-29T08:02:00Z"
    assert rows["epic:14937"]["owner_state"] == "planned"
    assert rows["epic:14937"]["attention"] is False
    # Public surface remains strictly two-field (name + live/resting).
    pub_rows = _client(ctx).get("/api/session-streams/v1/coordinators").json()["coordinators"]
    assert all(set(r) == {"name", "state"} for r in pub_rows)

    # Exactly 15 minutes past the planned start still counts as planned (no warning yet).
    clock[0] = datetime(2026, 12, 29, 8, 20, 0, tzinfo=UTC)
    boundary = {row["id"]: row for row in local.get("/api/session-streams/v1/coordinators").json()["coordinators"]}
    assert boundary["epic:7994"]["owner_state"] == "planned" and boundary["epic:7994"]["attention"] is False
    # 18 minutes past 08:02 -> Our films now warns.
    assert boundary["epic:14937"]["owner_state"] == "ended_without_successor" and boundary["epic:14937"]["attention"] is True
    assert boundary["epic:14937"]["next_start"] is None


@pytest.mark.parametrize("bad_plan", [
    None,
    "",
    "tomorrow at 08:05",
    "2026-12-29",
    "2026-12-29T08:05:00",
    "2026-02-30T08:05:00Z",
    "9999-12-31T23:59:59-01:00",
    12345,
    True,
    "2026-12-28T20:00:00Z",
    "2026-12-29T08:05:00Z",
])
def test_ended_lead_warns_when_plan_is_missing_unreadable_or_more_than_15_minutes_past(
    monkeypatch, tmp_path: Path, bad_plan: object,
) -> None:
    """Defect class (#3195 AC-03): an ended lead with no plan, an unreadable plan, or a plan >15 minutes overdue fails to warn."""
    # For the 08:05Z case we advance clock to 08:20:01Z (15m 1s past); for all others clock is 22:50Z on 28 Dec.
    now = datetime(2026, 12, 29, 8, 20, 1, tzinfo=UTC) if bad_plan == "2026-12-29T08:05:00Z" else datetime(2026, 12, 28, 22, 50, tzinfo=UTC)
    monkeypatch.setattr(coordinators, "datetime", type("Clock", (datetime,), {"now": staticmethod(lambda _tz: now)}))
    old_start = "2026-12-28T17:50:00Z"
    old_end = "2026-12-28T20:50:00Z"
    pub_repo = "learn-ukrainian/learn-ukrainian.github.io"
    receipt = {"outcome": "handoff"} if bad_plan is None else {"outcome": "handoff", "next_start": bad_plan}
    ended = {
        "task_id": "turn-a1-lead4", "run_nonce": "na4", "orchestrator": {"stream": "epic:7994"},
        "status": "done", "agent": "codex", "model": "gpt-6.3-astra",
        "started_at": old_start, "finished_at": old_end, "repository": pub_repo,
        "orchestrator_handoff_receipt": receipt,
    }
    leases = [
        {"stream_id": "epic:7994", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "turn-a1-lead4", "holder_instance_id": "na4", "expires_at": old_end, "state": "released"},
    ]
    ctx = fixture_context(tmp_path)
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: {
        "epic:7994": {"name": "A1 lessons", "milestone": "A1", "answers_for": "A1", "repository": "public", "stream_ids": ["epic:7994"], "silence_minutes": 180},
    })
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_store", lambda _c: SimpleNamespace(list_remote_projections=lambda: leases))
    monkeypatch.setattr(coordinators, "_seat_streams", lambda _s, _c: {"cto": "epic:99"})
    monkeypatch.setattr(coordinators, "active_snapshot", lambda _c: SimpleNamespace(read_stored=lambda wake=False: ({"live_by_repository": {}, "tasks": [], "coordinator_active": [], "coordinator_incomplete": False, "coordinator_unreadable": 0}, 1.0)))
    monkeypatch.setattr(coordinators, "recent_snapshot", lambda _c: SimpleNamespace(read_stored=lambda wake=False: ({"coordinator_inventory": {"records": [ended], "incomplete": False, "unreadable": 0}}, 1.0)))
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda _c: ({"public": pub_repo}, [], True))
    monkeypatch.setattr(coordinators, "_last_report", lambda _c, _t, _n: (None, None))
    monkeypatch.setattr(coordinators.task_store, "read", lambda tid, nonce=None, **kw: ended if (tid, nonce) == ("turn-a1-lead4", "na4") else None)
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda _c: {"availability": "available", "items": []})

    local = TestClient(_client(ctx).app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    row = next(r for r in local.get("/api/session-streams/v1/coordinators").json()["coordinators"] if r["id"] == "epic:7994")
    assert row["owner_state"] == "ended_without_successor"
    assert row["attention"] is True and row["attention_reason"] == "ended_without_successor"
    assert row["next_start"] is None

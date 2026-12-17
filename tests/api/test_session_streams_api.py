"""PR-K Monitor surfaces for session streams (read-only)."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lu_machinery.api import main as api_main
from lu_machinery.api import session_streams_router as coordinators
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
    assert [row["name"] for row in rows] == ["CTO", "Expected", "Present", "Complete", "Unassigned"]
    assert [(row["state"], row["attention"]) for row in rows] == [
        ("missing", True), ("missing", True), ("waiting", True), ("finished", False), ("missing", False),
    ]
    present = rows[2]
    assert present["model"] == "gpt-6.2-sol"
    assert present["task"] == "Waiting on CI."
    assert present["report_state"] == "overdue"
    assert len(present["workers"]) == 1
    assert present["workers"][0]["agent"] == "claude"
    assert present["workers"][0]["state"] == "running"
    assert present["workers"][0]["depth"] == 1
    assert present["workers"][0]["role"] == "unknown"
    assert present["pull_requests"][0]["url"].endswith("/pull/7")
    assert present["pull_requests_complete"] is True
    assert present["milestone"]["url"].endswith("/issues/1")

    untrusted = _client(ctx).get("/api/session-streams/v1/coordinators").json()["coordinators"][2]
    assert untrusted["task"] is None and untrusted["blocker"] is None

    def unavailable(ctx):
        raise FileNotFoundError("private lease path")

    monkeypatch.setattr(coordinators, "_store", unavailable)
    response = local.get("/api/session-streams/v1/coordinators")
    assert response.headers["x-snapshot-state"] == "unavailable"
    assert "private lease path" not in response.text
    assert all(row["state"] == "unknown" and not row["attention"] for row in response.json()["coordinators"])


@pytest.mark.parametrize(("status", "lease_state", "fresh", "report_at", "state", "attention"), [
    ("done", "released", True, None, "finished", False),
    ("done", "released", False, None, "finished", True),
    ("done", "released", False, "unknown", "finished", True),
    ("failed", "released", True, None, "missing", True),
    ("timeout", "active", True, None, "missing", True),
    ("crashed", "released", True, None, "missing", True),
    ("cancelled", "released", True, None, "missing", True),
    ("rate_limited", "released", True, None, "missing", True),
    ("no_deliverable", "released", True, None, "missing", True),
    ("dry_run", "released", True, None, "missing", True),
    ("running", "released", True, None, "missing", True),
    ("running", "expired", False, None, "missing", True),
    ("running", "active", True, None, "running", True),
    ("running", "active", True, "unknown", "running", False),
    ("running", "active", False, None, "missing", True),
    (None, "active", True, None, "unknown", False),
])
def test_expected_coordinator_surfaces_unsuccessful_released_and_silent_turns(
    monkeypatch, tmp_path, status, lease_state, fresh, report_at, state, attention,
):
    """Defect class: terminal, expired, or silent expected turns disappear among healthy rows."""
    now = datetime.now(UTC)
    current_time = now + (timedelta(minutes=20) if fresh else -timedelta(hours=2))
    turn = {"task_id": "turn", "run_nonce": "nonce", "status": status,
            "started_at": (now - timedelta(hours=4)).isoformat(),
            "finished_at": (min(current_time, now) - timedelta(minutes=5)).isoformat()}
    lease = {"stream_id": "epic:1", "state": lease_state, "expires_at": current_time.isoformat(),
             "holder_harness": "dispatch-turn", "holder_task_id": "turn"}
    legacy = {"stream_id": "epic:2", "state": "active", "expires_at": (now + timedelta(minutes=20)).isoformat(),
              "holder_harness": "native", "holder_agent": "claude"}
    roster = {"epic:1": {"name": "Expected", "stream_ids": ["epic:1"], "silence_minutes": 60},
              "epic:2": {"name": "Legacy", "stream_ids": ["epic:2"], "silence_minutes": 60}}
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: roster)
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_store",
                        lambda ctx: SimpleNamespace(list_remote_projections=lambda: [lease, legacy]))
    monkeypatch.setattr(coordinators, "_seat_streams", lambda seats, ctx: {"cto": "epic:2"})
    monkeypatch.setattr(coordinators, "_turn_for_lease", lambda ctx, stream, lease: turn if status is not None else None)
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda ctx: ({}, [], False))
    monkeypatch.setattr(coordinators, "_coordinator_tasks", lambda ctx: ({"turn": turn}, 0.0))
    monkeypatch.setattr(coordinators, "_last_report", lambda ctx, turn, now: (report_at, None))

    response = _client(fixture_context(tmp_path)).get("/api/session-streams/v1/coordinators")
    rows = response.json()["coordinators"]
    assert [row["name"] for row in rows] == (["Expected", "CTO", "Legacy"] if attention else ["CTO", "Expected", "Legacy"])
    by_name = {row["name"]: row for row in rows}
    assert (by_name["Expected"]["state"], by_name["Expected"]["attention"]) == (state, attention)
    assert by_name["CTO"]["state"] == by_name["Legacy"]["state"] == "running"
    assert by_name["Legacy"]["task"] is None and by_name["Legacy"]["report_state"] == "unknown"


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


def test_coordinator_report_uses_latest_valid_status_for_same_turn(monkeypatch, tmp_path):
    """Defect class: a stale, unrelated, malformed or sensitive Fleet message is accepted as a turn report."""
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
    assert at == (now - timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
    assert payload == {key: value for key, value in report.items() if key != "schema"}
    assert coordinators._last_report(
        ctx, {**turn, "started_at": (now - timedelta(seconds=12)).isoformat()}, now,
    ) == (None, None)
    assert coordinators._last_report(ctx, {**turn, "started_at": now.isoformat()}, now) == (None, None)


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


def test_session_streams_health_and_plane_continuity() -> None:
    client = _client()
    h = client.get("/api/session-streams/v1/health")
    assert h.status_code == 200
    body = h.json()
    assert body["ok"] is True
    assert "repo_root" not in body
    assert "db_path" not in body
    assert set(body["repo"]) == {"role", "sha"}
    assert body["repo"]["role"] in {"live", "release"}
    assert set(body["store"]) == {"reachable", "schema_versions"}

    assert client.get("/api/session-streams/v1/dual-write-status").status_code == 404

    c = client.get("/api/session-streams/v1/plane-continuity")
    assert c.status_code == 200
    assert c.json()["cutover"] == "operator-gated"
    assert "dual_write" not in c.json()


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
    resp = client.get("/api/session-streams/v1/health")
    assert resp.status_code == 200
    health = resp.json()
    assert "repo_root" not in health
    assert "db_path" not in health
    assert health["repo"] == {"role": "live", "sha": None}
    assert health["store"]["reachable"] is True
    assert health["store"]["schema_versions"]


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


def _seed_coordinator_snapshots(
    ctx: MonitorContext,
    *,
    active: list[dict[str, object]],
    inventory: list[dict[str, object]] | None,
    active_incomplete: bool = False,
    active_unreadable: int = 0,
    inv_incomplete: bool = False,
    inv_unreadable: int = 0,
    landed_prs: list[dict[str, object]] | None = None,
    landed_coverage_ok: bool = True,
) -> None:
    from lu_machinery.api import delegate_router, state_helpers

    now_mono = state_helpers._ttl_clock()
    delegate_router.active_snapshot(ctx)._entry = (now_mono, {
        "total": len(active),
        "tasks": [],
        "live_by_repository": {},
        "live_by_server": {},
        "coordinator_active": active,
        "coordinator_incomplete": active_incomplete,
        "coordinator_unreadable": active_unreadable,
    })
    if inventory is not None:
        delegate_router.recent_snapshot(ctx)._entry = (now_mono, {
            "total": len(inventory),
            "tasks": [],
            "coordinator_inventory": {
                "records": inventory,
                "incomplete": inv_incomplete,
                "unreadable": inv_unreadable,
                "landed_prs": landed_prs or [],
                "landed_coverage_ok": landed_coverage_ok,
            },
        })


def test_coordinator_roster_and_detail_nested_reviewers_roster_states_and_anti_forgery(monkeypatch, tmp_path):
    """Defect class: nested reviewers dropped, roster states collapsed, or forged/mismatched parents crediting a team."""
    now = datetime.now(UTC)
    started = (now - timedelta(minutes=30)).isoformat()
    later_started = (now - timedelta(minutes=5)).isoformat()
    expires = (now + timedelta(hours=1)).isoformat()
    specs = {
        "epic:1": {"name": "Alpha", "milestone": "Alpha MS", "repository": "machinery", "stream_ids": ["epic:1", "epic:10"], "silence_minutes": 60},
        "epic:2": {"name": "Beta", "repository": "machinery", "stream_ids": ["epic:2"]},
        "epic:3": {"name": "Gamma", "repository": "machinery", "stream_ids": ["epic:3"]},
        "epic:4": {"name": "Delta", "repository": "machinery", "stream_ids": ["epic:4"]},
        "epic:5": {"name": "Epsilon", "repository": "machinery", "stream_ids": ["epic:5"]},
    }
    turn_alpha = {
        "task_id": "turn-alpha-1", "run_nonce": "nonce-a1", "agent": "codex", "codex_account": "a-sub",
        "model": "gpt-6.2-sol", "resolved_model": "gpt-6.2-sol", "status": "running", "liveness": "alive",
        "started_at": started, "hard_timeout": 3600, "last_output_at": (now - timedelta(minutes=2)).isoformat(),
        "orchestrator": {"stream": "epic:1"}, "repository": "agentic-machinery/machinery", "ticket": "agentic-machinery/machinery#2886",
    }
    turn_beta_done = {
        "task_id": "turn-beta-1", "run_nonce": "nonce-b1", "agent": "claude", "status": "done",
        "started_at": (now - timedelta(hours=3)).isoformat(), "finished_at": (now - timedelta(hours=1)).isoformat(),
        "orchestrator": {"stream": "epic:2"}, "repository": "agentic-machinery/machinery",
    }
    turn_gamma_old = {
        "task_id": "turn-gamma-1", "run_nonce": "nonce-g1", "agent": "agy", "status": "done",
        "started_at": (now - timedelta(hours=4)).isoformat(), "finished_at": (now - timedelta(hours=2)).isoformat(),
        "orchestrator": {"stream": "epic:3"}, "orchestrator_handoff_receipt": {"outcome": "handoff"},
        "repository": "agentic-machinery/machinery",
    }
    turn_gamma_new = {
        "task_id": "turn-gamma-2", "run_nonce": "nonce-g2", "agent": "agy", "status": "done",
        "started_at": later_started, "finished_at": later_started,
        "orchestrator": {"stream": "epic:3"}, "repository": "agentic-machinery/machinery",
    }
    direct_worker = {
        "task_id": "w-alpha-1", "run_nonce": "wn-1", "agent": "agy", "agy_account": "a",
        "model": "gemini-4-neon-high", "status": "running", "liveness": "alive", "mode": "workspace-write",
        "started_at": (now - timedelta(minutes=10)).isoformat(), "parent_task_id": "turn-alpha-1",
        "parent_run_nonce": "nonce-a1", "parent_stream": "epic:1", "repository": "agentic-machinery/machinery",
        "ticket": "agentic-machinery/machinery#2886",  # missing initiator is normal
    }
    nested_reviewer = {
        "task_id": "rev-alpha-1", "run_nonce": "rn-1", "agent": "codex", "codex_account": "b-sub",
        "model": "gpt-6.2-sol", "status": "running", "liveness": "alive", "mode": "read-only",
        "review_profile": "infra", "review_risk": "critical", "require_review_verdict": True,
        "started_at": (now - timedelta(minutes=4)).isoformat(), "parent_task_id": "w-alpha-1",
        "parent_run_nonce": "wn-1", "parent_stream": "epic:1", "repository": "agentic-machinery/machinery",
    }
    forged_initiator = {
        "task_id": "forged-init", "run_nonce": "fi-1", "agent": "claude", "status": "running", "liveness": "alive",
        "initiator": "turn-alpha-1", "repository": "agentic-machinery/machinery",
    }
    wrong_nonce = {
        "task_id": "wrong-nonce", "run_nonce": "wn-bad", "agent": "claude", "status": "running", "liveness": "alive",
        "parent_task_id": "turn-alpha-1", "parent_run_nonce": "wrong-nonce", "parent_stream": "epic:1",
        "repository": "agentic-machinery/machinery",
    }
    wrong_stream = {
        "task_id": "wrong-stream", "run_nonce": "ws-bad", "agent": "claude", "status": "running", "liveness": "alive",
        "parent_task_id": "w-alpha-1", "parent_run_nonce": "wn-1", "parent_stream": "epic:2",
        "repository": "agentic-machinery/machinery",
    }
    missing_ancestor = {
        "task_id": "orphan-rev", "run_nonce": "or-1", "agent": "codex", "status": "running", "liveness": "alive",
        "parent_task_id": "missing-parent", "parent_run_nonce": "mp-1", "parent_stream": "epic:1",
        "repository": "agentic-machinery/machinery",
    }
    leases = [
        {"stream_id": "epic:1", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "turn-alpha-1", "holder_instance_id": "nonce-a1", "expires_at": expires, "state": "active"},
        {"stream_id": "epic:2", "holder_harness": "dispatch-turn", "holder_agent": "claude", "holder_task_id": "turn-beta-1", "holder_instance_id": "nonce-b1", "expires_at": expires, "state": "released"},
        {"stream_id": "epic:3", "holder_harness": "dispatch-turn", "holder_agent": "agy", "holder_task_id": "turn-gamma-1", "holder_instance_id": "nonce-g1", "expires_at": expires, "state": "released"},
        {"stream_id": "epic:5", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "unreadable-turn", "holder_instance_id": "u-nonce", "expires_at": expires, "state": "active"},
    ]

    ctx = fixture_context(tmp_path)
    active = [turn_alpha, direct_worker, nested_reviewer, forged_initiator, wrong_nonce, wrong_stream, missing_ancestor]
    _seed_coordinator_snapshots(ctx, active=active, inventory=[*active, turn_beta_done, turn_gamma_old, turn_gamma_new])
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: specs)
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_store", lambda ctx: SimpleNamespace(list_remote_projections=lambda: leases))
    monkeypatch.setattr(coordinators, "_seat_streams", lambda seats, ctx: {"cto": "epic:99"})
    monkeypatch.setattr(coordinators, "_last_report", lambda ctx, turn, now: (started, None))
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda ctx: ({"machinery": "agentic-machinery/machinery"}, [], True))
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda ctx: {"availability": "available", "items": []})

    app = _client(ctx).app
    local = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    roster_resp = local.get("/api/session-streams/v1/coordinators")
    assert roster_resp.status_code == 200
    body = roster_resp.json()
    by_id = {row["id"]: row for row in body["coordinators"]}

    assert by_id["epic:1"]["roster_state"] == "assigned"
    assert by_id["epic:2"]["roster_state"] == "ended"
    assert by_id["epic:3"]["roster_state"] == "succeeded_by"
    assert by_id["epic:3"]["succeeded_by_started_at"] is not None
    assert by_id["epic:4"]["roster_state"] == "resting"
    assert by_id["epic:5"]["roster_state"] == "unreadable"

    alpha = by_id["epic:1"]
    assert alpha["account"] == "sub"
    assert alpha["planned_end_at"] is not None
    assert alpha["last_output_at"] is not None
    assert alpha["goal"]["ticket"] == "agentic-machinery/machinery#2886"
    assert [(w["agent"], w["role"], w["depth"], w["model"]) for w in alpha["workers"]] == [
        ("agy", "worker", 1, "gemini-4-neon"),
        ("codex", "reviewer", 2, "gpt-6.2-sol"),
    ]
    assert all(w["running_s"] is not None and w["running_s"] >= 0 for w in alpha["workers"])
    assert alpha["workers_complete"] is False
    assert body["attribution_summary"]["ambiguous_live_tasks"] == 3  # wrong_nonce, wrong_stream, missing_ancestor
    assert body["attribution_summary"]["complete"] is False
    assert "nonce-a1" not in roster_resp.text and "w-alpha-1" not in roster_resp.text

    # Detail endpoint supports canonical ID, stream alias, cto, 400 on bad ID, and 404 on unknown ID.
    detail_resp = local.get("/api/session-streams/v1/coordinators/epic:1")
    alias_resp = local.get("/api/session-streams/v1/coordinators/epic:10")
    assert detail_resp.status_code == 200 and alias_resp.status_code == 200
    assert detail_resp.json()["schema_version"] == "coordinator-detail.v1"
    assert detail_resp.json()["coordinator"]["id"] == "epic:1"
    assert alias_resp.json()["coordinator"]["id"] == "epic:1"
    assert len(detail_resp.json()["team"]) == 2
    assert local.get("/api/session-streams/v1/coordinators/cto").status_code == 200
    assert local.get("/api/session-streams/v1/coordinators/not-valid").status_code == 400
    assert local.get("/api/session-streams/v1/coordinators/epic:999999").status_code == 404


def test_coordinator_24h_succession_results_dedupe_and_prior_turn_open_prs(monkeypatch, tmp_path):
    """Defect class: 24h results drop prior turns, double-count PRs, miss prior-turn open PRs, or credit unrelated branches."""
    now = datetime.now(UTC)
    sha = "a" * 40
    specs = {
        "epic:1": {"name": "StreamOne", "repository": "machinery", "stream_ids": ["epic:1"], "silence_minutes": 60},
        "epic:2": {"name": "StreamTwo", "repository": "machinery", "stream_ids": ["epic:2"]},
    }
    t_prev = {
        "task_id": "turn-prev", "run_nonce": "np-1", "agent": "codex", "status": "done",
        "started_at": (now - timedelta(hours=10)).isoformat(), "finished_at": (now - timedelta(hours=5)).isoformat(),
        "orchestrator": {"stream": "epic:1"}, "repository": "agentic-machinery/machinery",
    }
    t_curr = {
        "task_id": "turn-curr", "run_nonce": "nc-1", "agent": "codex", "status": "running", "liveness": "alive",
        "started_at": (now - timedelta(hours=2)).isoformat(), "orchestrator": {"stream": "epic:1"},
        "repository": "agentic-machinery/machinery",
    }
    prev_merged = {
        "task_id": "job-prev-1", "run_nonce": "jp-1", "agent": "agy", "status": "done", "mode": "workspace-write",
        "started_at": (now - timedelta(hours=8)).isoformat(), "finished_at": (now - timedelta(hours=7)).isoformat(),
        "parent_task_id": "turn-prev", "parent_run_nonce": "np-1", "parent_stream": "epic:1",
        "repository": "agentic-machinery/machinery", "delivery_pr": "agentic-machinery/machinery#101",
        "delivery_merge_sha": sha, "delivery_merged_at": (now - timedelta(hours=7)).isoformat(), "worktree_base_ref": "origin/main",
    }
    curr_dup_pr = {
        "task_id": "job-curr-1", "run_nonce": "jc-1", "agent": "codex", "status": "done", "mode": "workspace-write",
        "started_at": (now - timedelta(hours=1)).isoformat(), "finished_at": (now - timedelta(minutes=30)).isoformat(),
        "parent_task_id": "turn-curr", "parent_run_nonce": "nc-1", "parent_stream": "epic:1",
        "repository": "agentic-machinery/machinery", "delivery_prs": ["agentic-machinery/machinery#101", "agentic-machinery/machinery#102"],
        "delivery_merge_sha": sha, "delivery_merged_at": (now - timedelta(minutes=30)).isoformat(), "worktree_base_ref": "origin/main",
    }
    curr_failed = {
        "task_id": "job-curr-fail", "run_nonce": "jf-1", "agent": "claude", "status": "failed", "mode": "workspace-write",
        "started_at": (now - timedelta(hours=1)).isoformat(), "finished_at": (now - timedelta(minutes=20)).isoformat(),
        "parent_task_id": "turn-curr", "parent_run_nonce": "nc-1", "parent_stream": "epic:1",
        "repository": "agentic-machinery/machinery", "delivery_pr": "agentic-machinery/machinery#103",
    }
    closed_unmerged = {
        "task_id": "job-unmerged", "run_nonce": "ju-1", "agent": "codex", "status": "done", "mode": "workspace-write",
        "started_at": (now - timedelta(hours=3)).isoformat(), "finished_at": (now - timedelta(hours=2)).isoformat(),
        "parent_task_id": "turn-prev", "parent_run_nonce": "np-1", "parent_stream": "epic:1",
        "repository": "agentic-machinery/machinery", "delivery_pr": "agentic-machinery/machinery#104",
    }
    stale_30h = {
        "task_id": "job-old", "run_nonce": "jo-1", "agent": "codex", "status": "done", "mode": "workspace-write",
        "started_at": (now - timedelta(hours=31)).isoformat(), "finished_at": (now - timedelta(hours=30)).isoformat(),
        "parent_task_id": "turn-prev", "parent_run_nonce": "np-1", "parent_stream": "epic:1",
        "repository": "agentic-machinery/machinery", "delivery_pr": "agentic-machinery/machinery#99",
        "delivery_merge_sha": sha,
    }
    # Held-out prior-turn task whose PR is still open after turn succession, plus an equal-looking unrelated task.
    heldout_prior_open = {
        "task_id": "job-prev-open", "run_nonce": "jpo-1", "agent": "agy", "status": "done",
        "parent_task_id": "turn-prev", "parent_run_nonce": "np-1", "parent_stream": "epic:1",
        "repository": "agentic-machinery/machinery", "delivery_pr": "agentic-machinery/machinery#205",
    }
    unrelated_similar = {
        "task_id": "agy-epic-1-lookalike", "run_nonce": "ul-1", "agent": "agy", "status": "done",
        "repository": "agentic-machinery/machinery", "delivery_pr": "agentic-machinery/machinery#206",
    }
    leases = [{
        "stream_id": "epic:1", "holder_harness": "dispatch-turn", "holder_agent": "codex",
        "holder_task_id": "turn-curr", "holder_instance_id": "nc-1",
        "expires_at": (now + timedelta(hours=1)).isoformat(), "state": "active",
    }]
    open_prs = [
        (heldout_prior_open, {"name": "PR #205", "url": "https://github.com/agentic-machinery/machinery/pull/205", "_dedupe": ("agentic-machinery/machinery", 205)}),
        (heldout_prior_open, {"name": "PR #205", "url": "https://github.com/agentic-machinery/machinery/pull/205", "_dedupe": ("agentic-machinery/machinery", 205)}),
        (unrelated_similar, {"name": "PR #206", "url": "https://github.com/agentic-machinery/machinery/pull/206", "_dedupe": ("agentic-machinery/machinery", 206)}),
    ]

    ctx = fixture_context(tmp_path)
    _seed_coordinator_snapshots(
        ctx, active=[t_curr],
        inventory=[t_prev, t_curr, prev_merged, curr_dup_pr, curr_failed, closed_unmerged, stale_30h, heldout_prior_open, unrelated_similar],
    )
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: specs)
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_store", lambda ctx: SimpleNamespace(list_remote_projections=lambda: leases))
    monkeypatch.setattr(coordinators, "_seat_streams", lambda seats, ctx: {"cto": "epic:99"})
    monkeypatch.setattr(coordinators, "_last_report", lambda ctx, turn, now: (now.isoformat(), None))
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda ctx: ({"machinery": "agentic-machinery/machinery"}, open_prs, True))
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda ctx: {"availability": "available", "items": []})

    local = TestClient(_client(ctx).app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    detail = local.get("/api/session-streams/v1/coordinators/epic:1").json()
    res = detail["history_24h"]
    assert res["status"] == "ok" and res["complete"] is True
    assert res["finished_jobs"] == 3  # prev_merged + curr_dup_pr + closed_unmerged (stale_30h excluded)
    assert res["failed_jobs"] == 1
    assert res["merged_prs_count"] == 2  # #101 counted once + #102; #103 failed, #104 unmerged, #99 stale
    assert [p["name"] for p in res["merged_prs"]] == ["PR #101", "PR #102"]
    assert detail["coordinator"]["pull_requests"] == [
        {"name": "PR #205", "url": "https://github.com/agentic-machinery/machinery/pull/205"},
    ]
    assert len(detail["turns"]) == 2

    # Incomplete inventory read must mark results_24h partial, not ok.
    _seed_coordinator_snapshots(ctx, active=[t_curr], inventory=[t_curr, curr_dup_pr], inv_incomplete=True, inv_unreadable=1)
    partial = local.get("/api/session-streams/v1/coordinators/epic:1").json()
    assert partial["history_24h"]["status"] == "partial"
    assert partial["history_24h"]["complete"] is False


def test_coordinator_waits_dead_supervisor_before_lease_expiry_and_unknown_liveness(monkeypatch, tmp_path):
    """Defect class: dead expected coordinator stays green until lease expiry, or remote-unknown liveness is called dead."""
    now = datetime.now(UTC)
    started = (now - timedelta(minutes=20)).isoformat()
    future = (now + timedelta(hours=2)).isoformat()
    specs = {
        "epic:1": {"name": "DeadLocal", "repository": "machinery", "stream_ids": ["epic:1"], "silence_minutes": 60},
        "epic:2": {"name": "RemoteUnknown", "repository": "machinery", "stream_ids": ["epic:2"], "silence_minutes": 60},
        "epic:3": {"name": "WaitingLive", "repository": "machinery", "stream_ids": ["epic:3"], "silence_minutes": 60},
    }
    t_dead = {"task_id": "t-dead", "run_nonce": "nd-1", "agent": "codex", "status": "running", "liveness": "dead", "started_at": started, "orchestrator": {"stream": "epic:1"}}
    t_rem = {"task_id": "t-rem", "run_nonce": "nr-1", "agent": "codex", "status": "running", "liveness": "unknown", "started_at": started, "orchestrator": {"stream": "epic:2"}}
    t_wait = {"task_id": "t-wait", "run_nonce": "nw-1", "agent": "codex", "status": "running", "liveness": "alive", "started_at": started, "orchestrator": {"stream": "epic:3"}}
    w_wait = {"task_id": "w-wait", "run_nonce": "ww-1", "agent": "agy", "status": "running", "liveness": "alive", "parent_task_id": "t-wait", "parent_run_nonce": "nw-1", "parent_stream": "epic:3", "repository": "agentic-machinery/machinery", "delivery_pr": "agentic-machinery/machinery#55"}

    class ReadOnlyLeases:
        def list_remote_projections(self):
            return [
                {"stream_id": "epic:1", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "t-dead", "holder_instance_id": "nd-1", "expires_at": future, "state": "active"},
                {"stream_id": "epic:2", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "t-rem", "holder_instance_id": "nr-1", "expires_at": future, "state": "active"},
                {"stream_id": "epic:3", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "t-wait", "holder_instance_id": "nw-1", "expires_at": future, "state": "active"},
            ]

    ctx = fixture_context(tmp_path)
    _seed_coordinator_snapshots(ctx, active=[t_dead, t_rem, t_wait, w_wait], inventory=[t_dead, t_rem, t_wait, w_wait])
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: specs)
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_store", lambda ctx: ReadOnlyLeases())
    monkeypatch.setattr(coordinators, "_seat_streams", lambda seats, ctx: {"cto": "epic:99"})
    monkeypatch.setattr(coordinators, "_last_report", lambda ctx, turn, now: (started, {"landed": "", "moving": "Waiting on CTO review.", "stuck": "", "need": "Need CTO decision"} if turn["task_id"] == "t-wait" else None))
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda ctx: (
        {"machinery": "agentic-machinery/machinery"},
        [(w_wait, {"name": "PR #55", "url": "https://github.com/agentic-machinery/machinery/pull/55", "ci": "pending", "created_at": started, "_dedupe": ("agentic-machinery/machinery", 55)})],
        True,
    ))
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda ctx: {
        "availability": "available",
        "items": [{"id": "ow-1", "lane": "machinery", "since": started, "what": "Approve release", "blocks": {"public": [{"number": 3}]}}],
    })

    local = TestClient(_client(ctx).app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    rows = {r["id"]: r for r in local.get("/api/session-streams/v1/coordinators").json()["coordinators"]}

    assert rows["epic:1"]["state"] == "missing"
    assert rows["epic:1"]["attention"] is True
    assert rows["epic:1"]["liveness"] == "dead"
    assert rows["epic:1"]["attention_reason"] == "supervisor_dead"

    assert rows["epic:2"]["state"] == "unknown"
    assert rows["epic:2"]["liveness"] == "unknown"
    assert rows["epic:2"]["attention"] is False

    assert rows["epic:3"]["state"] == "waiting"
    assert rows["epic:3"]["waits_state"] == "waiting"
    wait_sources = {(w["source"], w["on"]) for w in rows["epic:3"]["waits"]}
    assert wait_sources == {("owner_wait", "owner"), ("report", "cto"), ("pull_request", "check")}
    assert all(w["since"] is not None for w in rows["epic:3"]["waits"])


def test_coordinator_24h_usage_missing_share_zero_and_unavailable_denominators(monkeypatch, tmp_path):
    """Defect class: usage fabricates tokens for missing records or divides by zero/unavailable denominators."""
    now = datetime.now(UTC)
    fin = (now - timedelta(hours=1)).isoformat()
    specs = {
        "epic:1": {"name": "Partial", "repository": "machinery", "stream_ids": ["epic:1"]},
        "epic:2": {"name": "AllMissing", "repository": "machinery", "stream_ids": ["epic:2"]},
        "epic:3": {"name": "ZeroJobs", "repository": "machinery", "stream_ids": ["epic:3"]},
    }
    turns = [
        {"task_id": "t1", "run_nonce": "n1", "status": "done", "started_at": fin, "orchestrator": {"stream": "epic:1"}},
        {"task_id": "t2", "run_nonce": "n2", "status": "done", "started_at": fin, "orchestrator": {"stream": "epic:2"}},
        {"task_id": "t3", "run_nonce": "n3", "status": "done", "started_at": fin, "orchestrator": {"stream": "epic:3"}},
    ]
    jobs = [
        {"task_id": "j1", "run_nonce": "jn1", "status": "done", "finished_at": fin, "parent_task_id": "t1", "parent_run_nonce": "n1", "parent_stream": "epic:1", "usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 60}},
        {"task_id": "j2", "run_nonce": "jn2", "status": "done", "finished_at": fin, "parent_task_id": "t1", "parent_run_nonce": "n1", "parent_stream": "epic:1", "usage": {"input_tokens": 50, "output_tokens": 50}},
        {"task_id": "j3", "run_nonce": "jn3", "status": "failed", "finished_at": fin, "parent_task_id": "t1", "parent_run_nonce": "n1", "parent_stream": "epic:1"},
        {"task_id": "j4", "run_nonce": "jn4", "status": "done", "finished_at": fin, "parent_task_id": "t2", "parent_run_nonce": "n2", "parent_stream": "epic:2"},
    ]

    ctx = fixture_context(tmp_path)
    _seed_coordinator_snapshots(ctx, active=[], inventory=[*turns, *jobs])
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: specs)
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_store", lambda ctx: SimpleNamespace(list_remote_projections=lambda: []))
    monkeypatch.setattr(coordinators, "_seat_streams", lambda seats, ctx: {"cto": "epic:99"})
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda ctx: ({"machinery": "agentic-machinery/machinery"}, [], True))
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda ctx: {"availability": "available", "items": []})

    local = TestClient(_client(ctx).app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    rows = {r["id"]: r["usage_24h"] for r in local.get("/api/session-streams/v1/coordinators").json()["coordinators"]}

    assert rows["epic:1"] == {
        "status": "partial", "complete": False, "jobs_total": 3, "jobs_with_usage": 2, "jobs_missing_usage": 1,
        "missing_usage_share": 0.3333, "total_tokens": 260, "fresh_input_tokens": 110, "cached_input_tokens": 40, "output_tokens": 110,
    }
    assert rows["epic:2"]["jobs_total"] == 1 and rows["epic:2"]["jobs_missing_usage"] == 1
    assert rows["epic:2"]["missing_usage_share"] == 1.0 and rows["epic:2"]["total_tokens"] is None
    assert rows["epic:3"]["status"] == "ok" and rows["epic:3"]["jobs_total"] == 0
    assert rows["epic:3"]["missing_usage_share"] is None and rows["epic:3"]["total_tokens"] == 0

    # Unavailable inventory yields unknown usage with None denominator.
    ctx_unavail = fixture_context(tmp_path / "u")
    _seed_coordinator_snapshots(ctx_unavail, active=[], inventory=None)
    u_rows = {r["id"]: r["usage_24h"] for r in TestClient(_client(ctx_unavail).app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152)).get("/api/session-streams/v1/coordinators").json()["coordinators"]}
    assert u_rows["epic:1"]["status"] == "unknown" and u_rows["epic:1"]["jobs_total"] is None and u_rows["epic:1"]["total_tokens"] is None


def test_coordinator_owner_vs_public_privacy_boundary_and_unknown_visibility(monkeypatch, tmp_path):
    """Defect class: synthetic private PR, title, URL, code, or free text leaks to public roster/detail or unknown visibility fails open."""
    now = datetime.now(UTC)
    started = (now - timedelta(minutes=15)).isoformat()
    future = (now + timedelta(hours=1)).isoformat()
    sha = "b" * 40
    specs = {"epic:1": {"name": "PublicStream", "repository": "machinery", "stream_ids": ["epic:1"], "silence_minutes": 60}}
    turn = {
        "task_id": "turn-priv-test", "run_nonce": "nonce-priv-999", "agent": "codex", "status": "running", "liveness": "alive",
        "started_at": started, "orchestrator": {"stream": "epic:1"}, "repository": "agentic-machinery/machinery",
    }
    priv_worker = {
        "task_id": "priv-worker-1", "run_nonce": "pwn-1", "agent": "claude", "status": "running", "liveness": "alive",
        "mode": "workspace-write", "started_at": started, "parent_task_id": "turn-priv-test",
        "parent_run_nonce": "nonce-priv-999", "parent_stream": "epic:1", "data_class": "private",
        "repository": "secret-org/private-repo", "ticket": "secret-org/private-repo#777",
        "summary": "SECRET_CANARY_TITLE SECRET_CANARY_CODE_42",
    }
    priv_done = {
        **priv_worker, "task_id": "priv-done-1", "run_nonce": "pdn-1", "status": "done", "finished_at": started,
        "delivery_pr": "secret-org/private-repo#777", "delivery_merge_sha": sha, "delivery_merged_at": started,
        "usage": {"input_tokens": 500, "output_tokens": 100},
    }
    pub_done = {
        "task_id": "pub-done-1", "run_nonce": "pubn-1", "agent": "agy", "status": "done", "finished_at": started,
        "mode": "workspace-write", "parent_task_id": "turn-priv-test", "parent_run_nonce": "nonce-priv-999",
        "parent_stream": "epic:1", "repository": "agentic-machinery/machinery",
        "delivery_pr": "agentic-machinery/machinery#888", "delivery_merge_sha": sha, "delivery_merged_at": started,
        "usage": {"input_tokens": 100, "output_tokens": 50},
    }
    leases = [{"stream_id": "epic:1", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "turn-priv-test", "holder_instance_id": "nonce-priv-999", "expires_at": future, "state": "active"}]

    ctx = fixture_context(tmp_path)
    _seed_coordinator_snapshots(ctx, active=[turn, priv_worker], inventory=[turn, priv_worker, priv_done, pub_done])
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: specs)
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_store", lambda ctx: SimpleNamespace(list_remote_projections=lambda: leases))
    monkeypatch.setattr(coordinators, "_seat_streams", lambda seats, ctx: {"cto": "epic:99"})
    monkeypatch.setattr(coordinators, "_last_report", lambda ctx, t, now: (started, {"landed": "SECRET_LANDED", "moving": "Waiting on owner SECRET_REPORT_TEXT", "stuck": "SECRET_STUCK", "need": "SECRET_NEED"}))
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda ctx: (
        {"machinery": "agentic-machinery/machinery"},
        [(pub_done, {"name": "PR #888", "url": "https://github.com/agentic-machinery/machinery/pull/888", "_dedupe": ("agentic-machinery/machinery", 888)})],
        True,
    ))
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda ctx: {
        "availability": "available",
        "items": [{"id": "ow-priv", "lane": "machinery", "since": started, "what": "SECRET_WAIT_TEXT", "blocks": {"public": [{"number": 1}]}}],
    })

    app = _client(ctx).app
    owner_client = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    public_client = TestClient(app)

    sentinels = ("secret-org", "private-repo", "777", "SECRET_CANARY_TITLE", "SECRET_CANARY_CODE_42",
                 "SECRET_REPORT_TEXT", "SECRET_WAIT_TEXT", "SECRET_LANDED", "SECRET_STUCK", "SECRET_NEED",
                 "nonce-priv-999", "priv-worker-1")
    for path in ("/api/session-streams/v1/coordinators", "/api/session-streams/v1/coordinators/epic:1"):
        pub_resp = public_client.get(path)
        own_resp = owner_client.get(path)
        assert pub_resp.status_code == 200 and own_resp.status_code == 200
        assert pub_resp.json()["audience"] == "public" and own_resp.json()["audience"] == "owner"
        for marker in sentinels:
            assert marker not in pub_resp.text, f"Public {path} leaked {marker}"

    own_detail = owner_client.get("/api/session-streams/v1/coordinators/epic:1").json()
    pub_detail = public_client.get("/api/session-streams/v1/coordinators/epic:1").json()
    assert own_detail["coordinator"]["task"] == "Waiting on owner SECRET_REPORT_TEXT"
    assert pub_detail["coordinator"]["task"] is None
    assert len(own_detail["team"]) == 1 and pub_detail["team"] == []
    assert own_detail["history_24h"]["finished_jobs"] == 2 and pub_detail["history_24h"]["finished_jobs"] == 1
    assert own_detail["history_24h"]["merged_prs_count"] == 2 and pub_detail["history_24h"]["merged_prs_count"] == 1

    # Unknown visibility (no confirmed public slugs) must fail closed on public view.
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda ctx: ({}, [], False))
    unk_pub = public_client.get("/api/session-streams/v1/coordinators/epic:1").json()
    assert unk_pub["team"] is None
    assert unk_pub["turns"] is None
    assert unk_pub["history_24h"]["status"] == "unknown"
    assert unk_pub["history_24h"]["usage"]["status"] == "unknown"


def test_coordinator_review_regressions_private_options_post_settlement_merge_demand_collision_and_cto(monkeypatch, tmp_path):
    """Defect class: private options leak to public view, post-settlement merges dropped, legacy history goes dormant,
    suffix-only lookalike PRs credited, CTO/roster stream IDs collide, or bare initiator label credits CTO."""
    from lu_machinery.api import delegate_router

    now = datetime.now(UTC)
    started = (now - timedelta(hours=1)).isoformat()
    merged_at = (now - timedelta(minutes=10)).isoformat()
    old_done = (now - timedelta(hours=30)).isoformat()
    sha = "d" * 40
    specs = {"epic:1": {"name": "SharedEpic", "repository": "machinery", "stream_ids": ["epic:1"], "silence_minutes": 60}}
    t_curr = {"task_id": "t-shared", "run_nonce": "ns-1", "agent": "codex", "status": "running", "liveness": "alive", "started_at": started, "orchestrator": {"stream": "epic:1"}, "repository": "agentic-machinery/machinery"}
    # F1: private_docs declared in options against confirmed-public repo.
    priv_opt_job = {"task_id": "j-priv-opt", "run_nonce": "jpo-9", "agent": "codex", "status": "done", "finished_at": started, "parent_task_id": "t-shared", "parent_run_nonce": "ns-1", "parent_stream": "epic:1", "repository": "agentic-machinery/machinery", "options": {"data_class": "private_docs"}}
    # F3: worker settled >24h ago without delivery_merge_sha; PR merged 10m ago via pr.landed.
    post_settle = {"task_id": "j-post", "run_nonce": "jp-9", "agent": "agy", "status": "done", "finished_at": old_done, "parent_task_id": "t-shared", "parent_run_nonce": "ns-1", "parent_stream": "epic:1", "repository": "agentic-machinery/machinery", "head_sha": sha, "delivery_pr": "agentic-machinery/machinery#301"}
    # F5: same task_reference suffix on an unrelated lookalike PR #302.
    lookalike_pr = (post_settle, {"name": "PR #302", "url": "https://github.com/agentic-machinery/machinery/pull/302", "head_branch": "other/j-post", "_dedupe": ("agentic-machinery/machinery", 302)})
    verified_pr = (post_settle, {"name": "PR #301", "url": "https://github.com/agentic-machinery/machinery/pull/301", "_dedupe": ("agentic-machinery/machinery", 301)})
    # F8: top-level task with only caller-supplied initiator="claude-cto".
    forged_cto = {"task_id": "j-forged-cto", "run_nonce": "jfc-1", "agent": "claude", "status": "done", "finished_at": started, "initiator": "claude-cto", "repository": "agentic-machinery/machinery"}
    landed = [{"repo": "agentic-machinery/machinery", "pr": 301, "head_sha": sha, "merged_at": merged_at, "visibility": "public"}]

    ctx = fixture_context(tmp_path)
    _seed_coordinator_snapshots(ctx, active=[t_curr], inventory=[t_curr, priv_opt_job, post_settle, forged_cto], landed_prs=landed, landed_coverage_ok=True)
    # Force recent_snapshot demand dormant to prove F4 wakes it on legacy coordinator reads.
    delegate_router.recent_snapshot(ctx)._demand._last = -1e9
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: specs)
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_store", lambda _c: SimpleNamespace(list_remote_projections=lambda: [
        {"stream_id": "epic:1", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "t-shared", "holder_instance_id": "ns-1", "expires_at": (now + timedelta(hours=1)).isoformat(), "state": "active"},
    ]))
    # F7: CTO shares epic:1 with registered roster row epic:1.
    monkeypatch.setattr(coordinators, "_seat_streams", lambda _s, _c: {"cto": "epic:1"})
    monkeypatch.setattr(coordinators, "_last_report", lambda _c, _t, _n: (started, None))
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda _c: ({"machinery": "agentic-machinery/machinery"}, [verified_pr, lookalike_pr], True))
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda _c: {"availability": "available", "items": []})

    app = _client(ctx).app
    owner = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    public = TestClient(app)

    # F7: epic:1 resolves to SharedEpic, never CTO.
    own_epic = owner.get("/api/session-streams/v1/coordinators/epic:1").json()
    assert own_epic["coordinator"]["id"] == "epic:1" and own_epic["coordinator"]["name"] == "SharedEpic"
    # F4: legacy coordinator read signaled demand on recent_snapshot.
    assert delegate_router.recent_snapshot(ctx)._demand.active() is True
    # F3: post-settlement pr.landed counted with forge merged_at even though worker finished >24h ago.
    assert own_epic["history_24h"]["merged_prs_count"] == 1
    assert own_epic["history_24h"]["merged_prs"][0]["name"] == "PR #301"
    assert own_epic["history_24h"]["merged_prs"][0]["merged_at"] == merged_at.replace("+00:00", "Z")
    # F5: lookalike PR #302 rejected, verified PR #301 kept.
    assert [p["name"] for p in own_epic["coordinator"]["pull_requests"]] == ["PR #301"]
    # F8: label-only initiator="claude-cto" is ambiguous/unknown, never credited to CTO.
    own_cto = owner.get("/api/session-streams/v1/coordinators/cto").json()
    assert own_cto["history_24h"]["finished_jobs"] == 0
    assert own_cto["attribution_summary"]["ambiguous_24h_tasks"] == 1
    # F1: private_docs option job excluded from public roster & detail.
    pub_epic = public.get("/api/session-streams/v1/coordinators/epic:1").json()
    assert pub_epic["history_24h"]["finished_jobs"] == 0
    assert pub_epic["history_24h"]["merged_prs_count"] == 1
    # F3: missing merge coverage marks results_24h partial.
    _seed_coordinator_snapshots(ctx, active=[t_curr], inventory=[t_curr], landed_prs=[], landed_coverage_ok=False)
    assert owner.get("/api/session-streams/v1/coordinators/epic:1").json()["history_24h"]["status"] == "partial"


def test_public_coordinators_withhold_current_and_successor_timing_for_unconfirmed_work(monkeypatch, tmp_path):
    """Defect class: public coordinator roster/detail reveals current-turn or successor timestamps from unconfirmed work."""
    now = datetime.now(UTC).replace(microsecond=0)
    priv_start = (now - timedelta(hours=3, minutes=17)).isoformat()
    priv_out = (now - timedelta(minutes=11)).isoformat()
    pub_start = (now - timedelta(hours=4, minutes=23)).isoformat()
    pub_end = (now - timedelta(hours=2, minutes=19)).isoformat()
    priv_succ_start = (now - timedelta(minutes=37)).isoformat()
    specs = {
        "epic:1": {"name": "PrivCurrent", "repository": "machinery", "stream_ids": ["epic:1"], "silence_minutes": 60},
        "epic:2": {"name": "PubWithPrivSucc", "repository": "machinery", "stream_ids": ["epic:2"], "silence_minutes": 60},
    }
    t_priv_curr = {
        "task_id": "t-priv-1", "run_nonce": "np-1", "agent": "codex", "codex_account": "a-sub", "status": "running",
        "liveness": "alive", "started_at": priv_start, "hard_timeout": 3600, "last_output_at": priv_out,
        "orchestrator": {"stream": "epic:1"}, "repository": "agentic-machinery/machinery", "data_class": "private",
    }
    t_priv_later = {
        "task_id": "t-priv-2", "run_nonce": "np-2", "agent": "codex", "status": "done",
        "started_at": priv_succ_start, "finished_at": priv_succ_start,
        "orchestrator": {"stream": "epic:1"}, "repository": "agentic-machinery/machinery", "data_class": "private",
    }
    t_pub_ended = {
        "task_id": "t-pub-1", "run_nonce": "npub-1", "agent": "agy", "status": "done",
        "started_at": pub_start, "finished_at": pub_end,
        "orchestrator": {"stream": "epic:2"}, "repository": "agentic-machinery/machinery",
    }
    t_unconf_succ = {
        "task_id": "t-unconf-2", "run_nonce": "nun-2", "agent": "agy", "status": "running", "liveness": "alive",
        "started_at": priv_succ_start, "orchestrator": {"stream": "epic:2"}, "repository": "secret-org/private-repo",
    }
    leases = [
        {"stream_id": "epic:1", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "t-priv-1", "holder_instance_id": "np-1", "expires_at": (now + timedelta(hours=1)).isoformat(), "state": "active"},
        {"stream_id": "epic:2", "holder_harness": "dispatch-turn", "holder_agent": "agy", "holder_task_id": "t-pub-1", "holder_instance_id": "npub-1", "expires_at": (now + timedelta(hours=1)).isoformat(), "state": "released"},
    ]
    ctx = fixture_context(tmp_path)
    _seed_coordinator_snapshots(ctx, active=[t_priv_curr, t_unconf_succ], inventory=[t_priv_curr, t_priv_later, t_pub_ended, t_unconf_succ])
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: specs)
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_store", lambda _c: SimpleNamespace(list_remote_projections=lambda: leases))
    monkeypatch.setattr(coordinators, "_seat_streams", lambda _s, _c: {"cto": "epic:99"})
    monkeypatch.setattr(coordinators, "_last_report", lambda _c, _t, _n: (priv_out, None))
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda _c: ({"machinery": "agentic-machinery/machinery"}, [], True))
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda _c: {"availability": "available", "items": []})

    app = _client(ctx).app
    owner = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    public = TestClient(app)

    pub_roster_resp = public.get("/api/session-streams/v1/coordinators")
    assert pub_roster_resp.status_code == 200
    pub_by_id = {r["id"]: r for r in pub_roster_resp.json()["coordinators"]}
    for ts in (priv_start.replace("+00:00", "Z"), priv_out.replace("+00:00", "Z"), priv_succ_start.replace("+00:00", "Z")):
        assert ts not in pub_roster_resp.text
    assert pub_by_id["epic:1"]["started_at"] is None
    assert pub_by_id["epic:1"]["planned_end_at"] is None
    assert pub_by_id["epic:1"]["last_output_at"] is None
    assert pub_by_id["epic:1"]["succeeded_by_started_at"] is None
    assert pub_by_id["epic:2"]["succeeded_by_started_at"] is None
    assert pub_by_id["epic:2"]["roster_state"] == "ended"

    pub_detail_e2 = public.get("/api/session-streams/v1/coordinators/epic:2")
    assert pub_detail_e2.status_code == 200
    assert priv_succ_start.replace("+00:00", "Z") not in pub_detail_e2.text
    assert len(pub_detail_e2.json()["turns"]) == 1
    assert pub_detail_e2.json()["turns"][0]["succeeded_by_started_at"] is None
    assert pub_detail_e2.json()["turns"][0]["roster_state"] == "ended"

    # Owner view retains full current-turn and successor timing.
    own_by_id = {r["id"]: r for r in owner.get("/api/session-streams/v1/coordinators").json()["coordinators"]}
    assert own_by_id["epic:1"]["started_at"] == priv_start.replace("+00:00", "Z")
    assert own_by_id["epic:1"]["planned_end_at"] is not None
    assert own_by_id["epic:2"]["roster_state"] == "succeeded_by"
    assert own_by_id["epic:2"]["succeeded_by_started_at"] == priv_succ_start.replace("+00:00", "Z")


def test_delivery_fallback_uses_forge_merge_time_and_distinguishes_boundary_from_unverifiable(monkeypatch, tmp_path):
    """Defect class: delivery fallback uses task settlement time instead of Forge merge time or conflates boundary with unverifiable timestamps."""
    now = datetime.now(UTC).replace(microsecond=0)
    sha = "e" * 40
    specs = {
        "epic:1": {"name": "MergedInWindow", "repository": "machinery", "stream_ids": ["epic:1"]},
        "epic:2": {"name": "BoundaryOld", "repository": "machinery", "stream_ids": ["epic:2"]},
        "epic:3": {"name": "Unverifiable", "repository": "machinery", "stream_ids": ["epic:3"]},
        "epic:4": {"name": "LandedBoundary", "repository": "machinery", "stream_ids": ["epic:4"]},
    }
    turns = [
        {"task_id": f"t-{i}", "run_nonce": f"n-{i}", "agent": "codex", "status": "done", "started_at": (now - timedelta(hours=30)).isoformat(), "finished_at": (now - timedelta(hours=28)).isoformat(), "orchestrator": {"stream": f"epic:{i}"}, "repository": "agentic-machinery/machinery"}
        for i in range(1, 5)
    ]
    # 1: settled 26h ago, Forge merged 2h ago -> counted in 24h merged_prs with status=ok.
    j_in_win = {
        "task_id": "j-in", "run_nonce": "jn-1", "agent": "agy", "status": "done", "mode": "workspace-write",
        "started_at": (now - timedelta(hours=27)).isoformat(), "finished_at": (now - timedelta(hours=26)).isoformat(),
        "parent_task_id": "t-1", "parent_run_nonce": "n-1", "parent_stream": "epic:1",
        "repository": "agentic-machinery/machinery", "delivery_pr": "agentic-machinery/machinery#401",
        "delivery_merge_sha": sha, "delivery_merged_at": (now - timedelta(hours=2)).isoformat(),
    }
    # 2: settled 1h ago, Forge merged 25h ago -> excluded (boundary), status stays ok/complete.
    j_boundary = {
        "task_id": "j-old", "run_nonce": "jn-2", "agent": "agy", "status": "done", "mode": "workspace-write",
        "started_at": (now - timedelta(hours=2)).isoformat(), "finished_at": (now - timedelta(hours=1)).isoformat(),
        "parent_task_id": "t-2", "parent_run_nonce": "n-2", "parent_stream": "epic:2",
        "repository": "agentic-machinery/machinery", "delivery_pr": "agentic-machinery/machinery#402",
        "delivery_merge_sha": sha, "delivery_merged_at": (now - timedelta(hours=25)).isoformat(),
    }
    # 3: settled 1h ago, delivery_merge_sha set but delivery_merged_at missing -> unverifiable -> excluded + partial.
    j_unverif = {
        "task_id": "j-unv", "run_nonce": "jn-3", "agent": "agy", "status": "done", "mode": "workspace-write",
        "started_at": (now - timedelta(hours=2)).isoformat(), "finished_at": (now - timedelta(hours=1)).isoformat(),
        "parent_task_id": "t-3", "parent_run_nonce": "n-3", "parent_stream": "epic:3",
        "repository": "agentic-machinery/machinery", "delivery_pr": "agentic-machinery/machinery#403",
        "delivery_merge_sha": sha,
    }
    # 4: settled 1h ago, delivery_merged_at missing on task, but pr.landed proves merged_at was 25h ago -> boundary ok.
    j_landed_old = {
        "task_id": "j-lold", "run_nonce": "jn-4", "agent": "agy", "status": "done", "mode": "workspace-write",
        "started_at": (now - timedelta(hours=2)).isoformat(), "finished_at": (now - timedelta(hours=1)).isoformat(),
        "parent_task_id": "t-4", "parent_run_nonce": "n-4", "parent_stream": "epic:4",
        "repository": "agentic-machinery/machinery", "delivery_pr": "agentic-machinery/machinery#404",
        "delivery_merge_sha": sha,
    }
    landed = [{"repo": "agentic-machinery/machinery", "pr": 404, "head_sha": sha, "merged_at": (now - timedelta(hours=25)).isoformat(), "visibility": "public"}]

    ctx = fixture_context(tmp_path)
    _seed_coordinator_snapshots(ctx, active=[], inventory=[*turns, j_in_win, j_boundary, j_unverif, j_landed_old], landed_prs=landed, landed_coverage_ok=True)
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: specs)
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_store", lambda _c: SimpleNamespace(list_remote_projections=lambda: []))
    monkeypatch.setattr(coordinators, "_seat_streams", lambda _s, _c: {"cto": "epic:99"})
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda _c: ({"machinery": "agentic-machinery/machinery"}, [], True))
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda _c: {"availability": "available", "items": []})

    owner = TestClient(_client(ctx).app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    rows = {r["id"]: r["results_24h"] for r in owner.get("/api/session-streams/v1/coordinators").json()["coordinators"]}

    assert rows["epic:1"]["merged_prs_count"] == 1 and rows["epic:1"]["status"] == "ok" and rows["epic:1"]["complete"] is True
    assert rows["epic:1"]["merged_prs"][0]["merged_at"] == (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    assert rows["epic:2"]["merged_prs_count"] == 0 and rows["epic:2"]["status"] == "ok" and rows["epic:2"]["complete"] is True
    assert rows["epic:3"]["merged_prs_count"] == 0 and rows["epic:3"]["status"] == "partial" and rows["epic:3"]["complete"] is False
    assert rows["epic:4"]["merged_prs_count"] == 0 and rows["epic:4"]["status"] == "ok" and rows["epic:4"]["complete"] is True


def test_older_open_pr_attribution_preserves_exact_branch_match_and_rejects_lookalike(monkeypatch, tmp_path):
    """Defect class: stored pull requests lose branch identity so older open PRs without delivery_pr are dropped or suffix lookalikes match."""
    from lu_machinery.api import git_hygiene_router, state_helpers

    state_helpers.cache_invalidate()
    now = datetime.now(UTC).replace(microsecond=0)
    ctx = fixture_context(tmp_path)
    tasks_dir = ctx.roots.batch_state_dir / "tasks"
    tasks_dir.mkdir(parents=True)
    slug = "agentic-machinery/machinery"
    t_prev = {
        "schema_version": 2, "task_id": "turn-prev-br", "run_nonce": "npb-1", "agent": "codex", "status": "done",
        "started_at": (now - timedelta(hours=6)).isoformat(), "finished_at": (now - timedelta(hours=3)).isoformat(),
        "orchestrator": {"stream": "epic:1"}, "repository": slug,
    }
    t_curr = {
        "schema_version": 2, "task_id": "turn-curr-br", "run_nonce": "ncb-1", "agent": "codex", "status": "running",
        "liveness": "alive", "started_at": (now - timedelta(hours=1)).isoformat(), "orchestrator": {"stream": "epic:1"},
        "repository": slug,
    }
    # Older worker from predecessor turn: PR still open, so no delivery_pr yet — only worktree_branch.
    w_prev = {
        "schema_version": 2, "task_id": "worker-prev-42", "run_nonce": "wpb-42", "agent": "agy", "status": "done",
        "started_at": (now - timedelta(hours=5)).isoformat(), "finished_at": (now - timedelta(hours=4)).isoformat(),
        "parent_task_id": "turn-prev-br", "parent_run_nonce": "npb-1", "parent_stream": "epic:1",
        "repository": slug, "worktree_branch": "agy/worker-prev-42",
    }
    for rec in (t_prev, t_curr, w_prev):
        (tasks_dir / f"{rec['task_id']}.json").write_text(json.dumps(rec), encoding="utf-8")

    catalog = {"machinery": FleetRepo("machinery", slug, "machinery", "public-machinery", visibility="public")}
    pr_nodes = [
        {"number": 501, "title": "Real older PR", "isDraft": False, "createdAt": (now - timedelta(hours=4)).isoformat().replace("+00:00", "Z"), "headRefName": "agy/worker-prev-42", "mergeStateStatus": "CLEAN", "mergeQueueEntry": None, "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}, "status": {"context": {"state": "SUCCESS"}}}}]}},
        {"number": 502, "title": "Held-out lookalike PR", "isDraft": False, "createdAt": (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z"), "headRefName": "unrelated-fork/worker-prev-42", "mergeStateStatus": "CLEAN", "mergeQueueEntry": None, "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": "SUCCESS"}, "status": {"context": {"state": "SUCCESS"}}}}]}},
    ]
    gql = json.dumps({"data": {"r0": {"nameWithOwner": slug, "isPrivate": False, "defaultBranchRef": {"target": {"statusCheckRollup": {"state": "SUCCESS"}}}, "pullRequests": {"totalCount": 2, "nodes": pr_nodes}}}})
    monkeypatch.setattr(git_hygiene_router, "load_fleet_repos", lambda: catalog)
    monkeypatch.setattr(coordinators, "load_fleet_repos", lambda: catalog)
    monkeypatch.setattr(git_hygiene_router.github_client, "run", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=gql, stderr=""))

    computed = git_hygiene_router.compute_pull_requests(ctx.roots.project_root, tasks_dir=tasks_dir)
    state_helpers.cache_set(git_hygiene_router._pull_requests_cache_key(ctx), computed)

    _seed_coordinator_snapshots(ctx, active=[t_curr], inventory=[t_prev, t_curr, w_prev])
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: {"epic:1": {"name": "BranchMatch", "repository": "machinery", "stream_ids": ["epic:1"], "silence_minutes": 60}})
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_store", lambda _c: SimpleNamespace(list_remote_projections=lambda: [
        {"stream_id": "epic:1", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "turn-curr-br", "holder_instance_id": "ncb-1", "expires_at": (now + timedelta(hours=1)).isoformat(), "state": "active"},
    ]))
    monkeypatch.setattr(coordinators, "_seat_streams", lambda _s, _c: {"cto": "epic:99"})
    monkeypatch.setattr(coordinators, "_last_report", lambda _c, _t, _n: (now.isoformat(), None))
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda _c: {"availability": "available", "items": []})

    app = FastAPI()
    app.state.ctx = ctx
    app.include_router(router, prefix="/api/session-streams")
    app.include_router(git_hygiene_router.router, prefix="/api/git")
    owner = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))

    # Real PR #501 attributed via exact branch match; lookalike PR #502 rejected.
    detail = owner.get("/api/session-streams/v1/coordinators/epic:1").json()
    assert [p["name"] for p in detail["coordinator"]["pull_requests"]] == ["PR #501"]

    # Public /api/git/pull-requests still does not leak internal _head_branch or branch prefix.
    pr_http = TestClient(app).get("/api/git/pull-requests")
    assert pr_http.status_code == 200
    assert "_head_branch" not in pr_http.text and "agy/" not in pr_http.text
    state_helpers.cache_invalidate()


def test_stale_cached_snapshots_unknown_liveness_and_false_attribution_fail_closed(monkeypatch, tmp_path):
    """Defect class: stale cached active/history snapshots appear fresh/complete, unknown liveness is treated as dead, or false attribution credits a team."""
    from lu_machinery.api import delegate_router, state_helpers

    now = datetime.now(UTC).replace(microsecond=0)
    started = (now - timedelta(minutes=25)).isoformat()
    expires = (now + timedelta(hours=1)).isoformat()
    specs = {"epic:1": {"name": "HeldOutStream", "repository": "machinery", "stream_ids": ["epic:1"], "silence_minutes": 60}}
    t_live = {
        "task_id": "turn-held-1", "run_nonce": "nh-1", "agent": "codex", "status": "running", "liveness": "unknown",
        "started_at": started, "orchestrator": {"stream": "epic:1"}, "repository": "agentic-machinery/machinery",
    }
    false_attr = {
        "task_id": "w-fake-1", "run_nonce": "wf-1", "agent": "agy", "status": "running", "liveness": "alive",
        "started_at": started, "parent_task_id": "turn-held-1", "parent_run_nonce": "wrong-nonce",
        "parent_stream": "epic:1", "initiator": "turn-held-1", "repository": "agentic-machinery/machinery",
    }
    leases = [{"stream_id": "epic:1", "holder_harness": "dispatch-turn", "holder_agent": "codex", "holder_task_id": "turn-held-1", "holder_instance_id": "nh-1", "expires_at": expires, "state": "active"}]
    ctx = fixture_context(tmp_path)
    monkeypatch.setattr(coordinators, "_coordinator_roster", lambda: specs)
    monkeypatch.setattr(coordinators, "_expected_coordinators", lambda _: True)
    monkeypatch.setattr(coordinators, "_store", lambda _c: SimpleNamespace(list_remote_projections=lambda: leases))
    monkeypatch.setattr(coordinators, "_seat_streams", lambda _s, _c: {"cto": "epic:99"})
    monkeypatch.setattr(coordinators, "_last_report", lambda _c, _t, _n: (started, None))
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda _c: ({"machinery": "agentic-machinery/machinery"}, [], True))
    monkeypatch.setattr(coordinators, "stored_owner_waits", lambda _c: {"availability": "available", "items": []})

    # Fresh snapshot with unknown liveness and false attribution: never dead, never credits false worker.
    _seed_coordinator_snapshots(ctx, active=[t_live, false_attr], inventory=[t_live, false_attr])
    owner = TestClient(_client(ctx).app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    fresh = owner.get("/api/session-streams/v1/coordinators/epic:1").json()
    assert fresh["coordinator"]["state"] == "unknown" and fresh["coordinator"]["liveness"] == "unknown"
    assert fresh["coordinator"]["attention"] is False
    assert fresh["team"] == [] and fresh["coordinator"]["workers_complete"] is False
    assert fresh["attribution_summary"]["ambiguous_live_tasks"] == 1

    # Stale active (>60s) and stale recent inventory (>180s) must degrade to unreadable/unknown, never serve stale counts.
    stale_mono = state_helpers._ttl_clock() - 240.0
    delegate_router.active_snapshot(ctx)._entry = (stale_mono, delegate_router.active_snapshot(ctx)._entry[1])
    delegate_router.recent_snapshot(ctx)._entry = (stale_mono, delegate_router.recent_snapshot(ctx)._entry[1])
    stale = owner.get("/api/session-streams/v1/coordinators/epic:1").json()
    assert stale["coordinator"]["roster_state"] == "unreadable"
    assert stale["team"] is None and stale["turns"] is None
    assert stale["history_24h"]["status"] == "unknown" and stale["history_24h"]["usage"]["status"] == "unknown"

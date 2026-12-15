"""PR-K Monitor surfaces for session streams (read-only)."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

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
    monkeypatch.setattr(coordinators, "_store", lambda ctx: Leases())
    monkeypatch.setattr(coordinators, "_seat_streams", lambda seats, ctx: {"cto": "epic:9"})
    monkeypatch.setattr(coordinators, "_coordinator_tasks", lambda ctx: workers)
    monkeypatch.setattr(coordinators, "_last_report", lambda ctx, turn, now: (started, {"moving": "Waiting on CI.", "stuck": ""}))
    monkeypatch.setattr(coordinators.task_store, "read", lambda task_id, nonce, **kwargs: turns.get(task_id))
    monkeypatch.setattr(coordinators, "_coordinator_links", lambda ctx: (
        {"machinery": "agentic-machinery/machinery"},
        [(workers["new-worker"], {"name": "PR #7", "url": "https://github.com/agentic-machinery/machinery/pull/7"})],
    ))
    app = _client(ctx).app
    local = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 49152))
    response = local.get("/api/session-streams/v1/coordinators")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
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
    assert present["workers"] == [{"agent": "claude", "state": "running"}]
    assert present["pull_requests"][0]["url"].endswith("/pull/7")
    assert present["milestone"]["url"].endswith("/issues/1")

    untrusted = _client(ctx).get("/api/session-streams/v1/coordinators").json()["coordinators"][2]
    assert untrusted["task"] is None and untrusted["blocker"] is None

    def unavailable(ctx):
        raise FileNotFoundError("private lease path")

    monkeypatch.setattr(coordinators, "_store", unavailable)
    response = local.get("/api/session-streams/v1/coordinators")
    assert "private lease path" not in response.text
    assert all(row["state"] == "unknown" and not row["attention"] for row in response.json()["coordinators"])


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

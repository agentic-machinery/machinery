"""Fleet header jobs chip must name its ledger and see runtime/delegate work (#7079).

The fleet.html header chip derives its "jobs in the last 24h" count from the
fleet-comms ``authority_jobs`` table only. Runtime and delegate work is
recorded in a separate usage ledger, so a zero authority window is idle-now,
not zero-today. The health payload exposes both ledgers and the chip names
them.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import lu_machinery.api.fleet_router as fleet_router
from lu_machinery import agent_identity
from lu_machinery.api.monitor_context import fixture_context, production_context
from lu_machinery.fleet_comms import artifacts
from lu_machinery.fleet_comms.migrations import apply_migrations
from lu_machinery.fleet_comms.paths import RETIRED_LOCAL_MARKER
from lu_machinery.ops import driver_lanes
from lu_machinery.orchestration import launcher_aliases
from lu_machinery.session_streams import inventory
from lu_machinery.session_streams.model import LeaseHolder, isoformat_z


@pytest.fixture()
def client() -> TestClient:
    app = FastAPI()
    app.state.ctx = production_context()
    app.include_router(fleet_router.router, prefix="/api/fleet")
    return TestClient(app)


@pytest.fixture()
def fleet_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "fleet-comms" / "v1"
    root.mkdir(parents=True)
    connection = sqlite3.connect(root / "comms.sqlite3")
    try:
        apply_migrations(connection)
    finally:
        connection.close()
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(root))
    monkeypatch.setenv("FLEET_COMMS_MESSAGE_PLANE", "authority")
    return root


def _runtime_records(*timestamps: str) -> dict[str, list[dict[str, str]]]:
    return {
        "records": [
            {
                "ts": ts,
                "source": "operator",
                "agent": "kimi",
                "via": "dispatch",
                "entrypoint": "dispatch",
                "model": "kimi",
                "outcome": "ok",
                "source_provenance": "explicit",
                "source_task_id": "task-7079",
            }
            for ts in timestamps
        ]
    }


def test_health_names_both_ledgers_when_authority_window_is_empty(
    client: TestClient, fleet_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Idle authority window + runtime/delegate work must not read as zero-today."""
    now = fleet_router.datetime.now(fleet_router.UTC)
    inside = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    outside = (now - fleet_router.timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
    monkeypatch.setattr(
        fleet_router,
        "recent_runtime_records",
        lambda *, limit, ctx=None: _runtime_records(inside, inside, outside),
    )
    # A deliberate expire-stale cleanup inside the window is not a failure.
    with sqlite3.connect(fleet_root / "comms.sqlite3") as connection:
        connection.execute(
            "INSERT INTO authority_dead_letters VALUES ('cleanup', NULL, NULL, 'expired_by_cleanup', ?)",
            (inside,),
        )

    health = client.get("/api/fleet/health").json()

    authority = health["authority_health"]
    assert authority["state"] == "idle"
    assert authority["dead_letters"] == 0
    assert authority["jobs"] == {"total": 0, "by_state": {}}
    runtime = health["runtime_activity"]
    assert runtime["ledger"] == "runtime_delegate_usage"
    assert runtime["availability"] == "available"
    assert runtime["records_in_window"] == 2


def test_settlement_cleanup_dead_letters_do_not_degrade_health(
    client: TestClient, fleet_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: expected cleanup is reported as an authority fault."""
    monkeypatch.setenv("LEARN_UKRAINIAN_CP_AUTHORITY_FLEET_COMMS", "sqlite")
    monkeypatch.delenv("LEARN_UKRAINIAN_CP_AUTHORITY", raising=False)
    monkeypatch.delenv("LEARN_UKRAINIAN_CP_PG_DSN", raising=False)
    monkeypatch.setattr(fleet_router, "recent_runtime_records", lambda *, limit, ctx=None: _runtime_records())
    inside = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def add_dead_letters(*reasons: str) -> None:
        with closing(sqlite3.connect(fleet_root / "comms.sqlite3")) as connection, connection:
            connection.executemany(
                "INSERT INTO authority_dead_letters VALUES (?, NULL, NULL, ?, ?)",
                [(f"letter-{reason}", reason, inside) for reason in reasons],
            )

    add_dead_letters("recipient_settled", "expired_by_cleanup")
    health = client.get("/api/fleet/health").json()
    assert health["ok"] is True
    authority = health["authority_health"]
    assert (authority["state"], authority["ok"], authority["dead_letters"]) == ("idle", True, 0)

    for total, genuine in enumerate(("deadline_expired", "attempts_exhausted"), start=1):
        add_dead_letters(genuine)
        health = client.get("/api/fleet/health").json()
        assert health["ok"] is False
        authority = health["authority_health"]
        assert (authority["state"], authority["ok"], authority["dead_letters"]) == ("degraded", False, total)

    with closing(sqlite3.connect(fleet_root / "comms.sqlite3")) as connection:
        reasons = connection.execute("SELECT reason_code FROM authority_dead_letters ORDER BY 1").fetchall()
    assert [row[0] for row in reasons] == [
        "attempts_exhausted", "deadline_expired", "expired_by_cleanup", "recipient_settled",
    ]


@pytest.fixture()
def fleet_panels(tmp_path, monkeypatch, fleet_root):
    app = FastAPI()
    ctx = fixture_context(tmp_path)
    app.state.ctx = ctx
    app.include_router(fleet_router.router, prefix="/api/fleet")
    registry_path = tmp_path / "driver_lanes.json"
    lane = {
        "kind": "claude", "goal": "driver.md", "launcher": "launch.sh",
        "model": "test-model", "effort": "high",
    }
    registry_path.write_text(json.dumps({
        "schema_version": 1, "guard_sender": "guard",
        **dict.fromkeys(driver_lanes.SETTINGS, 1),
        "lanes": [
            dict(lane, session="cto", name="cto", epic="lead-selector", sender="claude-epics", lead=True),
            dict(lane, session="test", name="driver", epic="test-stream", sender="driver-sender"),
            dict(lane, session="unresolved", name="unresolved", epic="missing-stream", sender="unresolved-sender"),
        ],
    }))
    monkeypatch.setattr(driver_lanes, "DATA_FILE", registry_path)
    aliases = tmp_path / "launcher_stream_aliases.tsv"
    aliases.write_text("lead-selector\tepics\tcto\n")
    monkeypatch.setattr(launcher_aliases, "ALIASES_PATH", aliases)
    stream_registry = tmp_path / "issue_streams.yaml"
    stream_registry.write_text("streams: {epics: {epics: [10453, 7]}, test-stream: {epics: [42]}}\n")
    monkeypatch.setattr(inventory, "DEFAULT_STREAMS_YAML", stream_registry)
    roster = tmp_path / "area_assignments.yaml"
    roster.write_text("external_recipients: [eggbot, mac-agent]\n")
    monkeypatch.setattr(agent_identity, "ASSIGNMENTS_PATH", roster)
    monkeypatch.setenv("LEARN_UKRAINIAN_CP_AUTHORITY_FLEET_COMMS", "sqlite")
    monkeypatch.setenv("LEARN_UKRAINIAN_CP_AUTHORITY_SESSION_STREAMS", "sqlite")
    return TestClient(app), ctx, roster, fleet_root / "comms.sqlite3"


def _add_delivery(db, index, recipient, created, *, state="queued", completed=None,
                  sender="unlisted-sender", kind="message", imported=False, missing=False, message_id=None):
    message_id = message_id or f"message_{index:032x}"
    with closing(sqlite3.connect(db)) as conn, conn:
        if not missing:
            conn.execute(
                """
                INSERT INTO comms_messages
                    (message_id, conversation_id, sender, kind, body_inline, body_artifact_id, metadata_json, created_at)
                VALUES (?, 'conversation', ?, ?, 'body-fixture-sentinel', 'artifact-fixture-sentinel',
                        '{"note":"metadata-fixture-sentinel"}', ?)
                """,
                (message_id, sender, kind, created),
            )
        if imported:
            conn.execute(
                "INSERT INTO authority_message_metadata VALUES (?, NULL, 'thread', ?, '{}', '{}', 'legacy', ?)",
                (message_id, "correlation-fixture-sentinel", created),
            )
        conn.execute(
            """
            INSERT INTO authority_deliveries
                (delivery_id, message_id, recipient, state, created_at, updated_at, completed_at, attempt_count)
            VALUES (?, ?, ?, ?, ?, '2026-11-22T21:01:00Z', ?, 1)
            """,
            (f"delivery-{index}", message_id, recipient, state, created, completed),
        )
    return message_id


@pytest.fixture
def message_reader(fleet_panels, fleet_root):
    _, ctx, _, db = fleet_panels
    app = FastAPI()
    app.state.ctx = ctx
    app.include_router(fleet_router.router, prefix="/api/fleet")
    client = TestClient(app, client=("127.0.0.1", 50110), base_url="http://127.0.0.1:8765")
    with closing(artifacts.ArtifactStore(fleet_root)) as store:
        with closing(sqlite3.connect(db)) as connection, connection:
            for channel in ("first", "foreign"):
                connection.execute(
                    "INSERT INTO authority_channels(channel_id, name, created_at) VALUES (?, ?, '2026-11-26')",
                    (channel, channel),
                )

        def seed(
            index, body, *, conversation="conversation", channel="first",
            thread="thread", recipient="driver-sender", linked=True, digest=None, message_id=None,
        ):
            artifact = store.store_bytes(body, producer="authority-message", retention_class="message-body")
            mid = message_id or f"message_{index:032x}"
            created = f"2026-11-26T11:00:{index:02d}Z"
            with closing(sqlite3.connect(db)) as connection, connection:
                connection.execute(
                    "INSERT OR IGNORE INTO conversations(conversation_id, source, created_at) VALUES (?, 'authority', ?)",
                    (conversation, created),
                )
                connection.execute(
                    """INSERT INTO comms_messages(
                        message_id, conversation_id, sender, kind, body_inline,
                        body_artifact_id, content_sha256, created_at
                    ) VALUES (?, ?, 'driver-sender', 'message', 'inline-sentinel', ?, ?, ?)""",
                    (mid, conversation, artifact.artifact_id, digest or artifact.sha256, created),
                )
                connection.execute(
                    """INSERT INTO authority_message_metadata(message_id, channel_id, thread_id, created_at)
                    VALUES (?, ?, ?, ?)""",
                    (mid, channel, thread, created),
                )
                if linked:
                    connection.execute(
                        "INSERT INTO message_artifacts VALUES (?, ?, 'body')", (mid, artifact.artifact_id),
                    )
                if recipient:
                    connection.execute(
                        """INSERT INTO authority_deliveries(
                            delivery_id, message_id, recipient, state, created_at, updated_at
                        ) VALUES (?, ?, ?, 'queued', ?, ?)""",
                        (f"delivery-{index}", mid, recipient, created, created),
                    )
            return f"/api/fleet/messages/{mid}", artifact

        yield client, seed, db


def test_message_reader_refuses_cross_record_disclosure_and_pages_visible_members(message_reader):
    """Defect class: another channel, conversation, thread, or hidden delivery discloses content."""
    client, seed, db = message_reader
    anchor, _ = seed(1, b"First visible body")
    member, _ = seed(2, b"Second visible body", message_id=f"legacy-message-{2:032x}")
    foreign_channel, _ = seed(3, b"Other channel", channel="foreign")
    foreign_conversation, _ = seed(4, b"Other conversation", conversation="foreign")
    foreign_thread, _ = seed(5, b"Other thread", thread="foreign")
    hidden, _ = seed(6, b"Hidden body", recipient="unlisted-sender")
    orphan, _ = seed(7, b"No deliveries", recipient=None)
    discussion, _ = seed(8, b"ACP turn", conversation="acp")
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            """INSERT INTO acp_conversations VALUES(
                'acp', 'task', 'correlation', 'idempotency', 1, '[]',
                '2026-11-26', '2026-11-27', 0, 0
            )"""
        )
    for path, next_offset in ((anchor, 1), (member, None)):
        offset = 0 if path == anchor else 1
        response = client.get(f"{anchor}/thread?limit=1&offset={offset}")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == {
            "read_only": True, "state": "ok", "limit": 1, "offset": offset,
            "next_offset": next_offset, "messages": [
                {"message_id": path.rsplit("/", 1)[1], "kind": "message",
                 "created_at": f"2026-11-26T11:00:0{offset + 1}Z"},
            ],
        }
    for path in (foreign_channel, foreign_conversation, foreign_thread):
        assert client.get(f"{path}/thread").json()["messages"][0]["message_id"] == path.rsplit("/", 1)[1]
    assert client.get(f"{member}/body").json()["body"] == "Second visible body"
    for path in (hidden, orphan, discussion):
        for suffix in ("body", "thread"):
            response = client.get(f"{path}/{suffix}")
            assert (response.status_code, response.json()["state"]) == (404, "not_found")
    for suffix in ("body", "thread"):
        response = client.get(f"{anchor}/{suffix}", headers={"Origin": "http://127.0.0.1:8764"})
        assert response.status_code == 403
        assert response.headers["cache-control"] == "no-store"
    for message_id in ("invalid", f"M_{1:032x}", f"message_{'g' * 32}", f"{'a' * 96}_{1:032x}"):
        response = client.get(f"/api/fleet/messages/{message_id}/body")
        assert (response.status_code, response.json()["state"]) == (400, "invalid_message_id")
        assert response.headers["cache-control"] == "no-store"
    invalid_page = client.get(f"{anchor}/thread?limit=101")
    assert (invalid_page.status_code, invalid_page.json()["state"]) == (400, "invalid_page")
    assert invalid_page.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    ("case", "http_status", "state"),
    [
        ("declared_oversize", 413, "oversized"),
        ("actual_oversize", 413, "oversized"),
        ("serialized_oversize", 413, "oversized"),
        ("expired_present", 410, "expired"),
        ("expired_removed_during_read", 410, "expired"),
        ("wrong_digest", 422, "missing_or_corrupt"),
        ("unlinked", 422, "missing_or_corrupt"),
        ("malformed_utf8", 422, "missing_or_corrupt"),
        ("malformed_scope", 422, "missing_or_corrupt"),
        ("corrupt_blob", 422, "missing_or_corrupt"),
    ],
)
def test_message_reader_refuses_unbounded_malformed_expired_or_foreign_artifacts(
    message_reader, monkeypatch, case, http_status, state,
):
    """Defect class: invalid or oversized artifact data returns text, or retention exposes an inline copy."""
    client, seed, db = message_reader
    body = {
        "declared_oversize": b"x" * (256 * 1024 + 1),
        "serialized_oversize": b"\x00" * (100 * 1024),
        "malformed_utf8": b"\xff",
    }.get(case, b"complete message")
    path, artifact = seed(
        1, body, linked=case != "unlinked",
        digest="0" * 64 if case == "wrong_digest" else None,
        thread="x" * 513 if case == "malformed_scope" else "thread",
    )
    def mark_expired():
        with closing(sqlite3.connect(db)) as connection, connection:
            connection.execute(
                "UPDATE artifacts SET retention_class = 'expired:message-body' WHERE artifact_id = ?",
                (artifact.artifact_id,),
            )

    if case in {"declared_oversize", "actual_oversize"}:
        if case == "actual_oversize":
            artifact.blob_path.write_bytes(b"x" * (256 * 1024 + 1))
        def refuse_unbounded_read(*_args, **_kwargs):
            pytest.fail("an oversize body must be refused before reading the blob")
        artifact_os = Mock(wraps=artifacts.os)
        artifact_os.fdopen = refuse_unbounded_read
        for flag in ("O_RDONLY", "O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK"):
            setattr(artifact_os, flag, getattr(artifacts.os, flag))
        monkeypatch.setattr(artifacts, "os", artifact_os)
    elif case == "expired_present":
        mark_expired()
    elif case == "expired_removed_during_read":
        original_open = artifacts.os.open
        def expire_on_open(name, *args, **kwargs):
            if name == artifact.sha256:
                mark_expired()
                artifact.blob_path.unlink()
            return original_open(name, *args, **kwargs)
        monkeypatch.setattr(artifacts.os, "open", expire_on_open)
    elif case == "corrupt_blob":
        artifact.blob_path.write_bytes(b"!" * len(body))
    response = client.get(f"{path}/body")
    assert response.status_code == http_status
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["state"] == state
    assert "body" not in response.json()
    assert "inline-sentinel" not in response.text
    if case == "malformed_scope":
        assert client.get(f"{path}/thread").json()["state"] == "missing_or_corrupt"
    if case.startswith("expired"):
        assert len(client.get(f"{path}/thread").json()["messages"]) == 1


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("pg", "authority_unsupported_component"),
        ("shadow", "message_plane_not_authoritative"),
        ("retired", "plane_root_unavailable"),
        ("symlink", "plane_root_unavailable"),
        ("other", "db_missing"),
    ],
)
def test_message_reader_refuses_stale_or_unsupported_authority(
    message_reader, tmp_path, monkeypatch, case, reason,
):
    """Defect class: a read silently falls back to a stale or unsupported Fleet database."""
    client, seed, db = message_reader
    path, _ = seed(1, b"stale message body")
    if case == "pg":
        monkeypatch.setenv("LEARN_UKRAINIAN_CP_AUTHORITY_FLEET_COMMS", "pg")
    elif case == "shadow":
        monkeypatch.setenv("FLEET_COMMS_MESSAGE_PLANE", "shadow")
    elif case == "retired":
        (db.parent / RETIRED_LOCAL_MARKER).touch()
    else:
        root = tmp_path / "other-authority"
        root.mkdir()
        monkeypatch.setenv("FLEET_COMMS_ROOT", str(root))
        if case == "symlink":
            (root / db.name).symlink_to(db)
    for suffix in ("body", "thread"):
        response = client.get(f"{path}/{suffix}")
        assert response.status_code == 503
        assert response.json() == {"read_only": True, "state": "backend_unavailable", "reason": reason}


def test_message_body_and_thread_gets_leave_the_store_intact(message_reader):
    """Defect class: an observer GET claims, acknowledges, migrates or otherwise changes the plane."""
    client, seed, db = message_reader
    path, _ = seed(1, b"Full body\npassword=fixture-secret-sentinel\n")
    def snapshot():
        return {
            path.relative_to(db.parent): (path.stat().st_mtime_ns, path.read_bytes())
            for path in db.parent.rglob("*") if path.is_file() and not path.name.endswith("-shm")
        }

    before = snapshot()
    response = client.get(f"{path}/body")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["body"].startswith("Full body\n")
    assert "fixture-secret-sentinel" not in response.text
    assert "inline-sentinel" not in response.text
    assert client.get(f"{path}/thread").status_code == 200
    assert snapshot() == before


def test_fleet_seats_uses_exact_mail_and_live_stream_activity(fleet_panels):
    """Defect class: alias mail, imports or terminal states are mistaken for a seat's activity."""
    client, ctx, _roster, db = fleet_panels
    now = datetime.now(UTC).replace(microsecond=0)
    cto_heartbeat = now - timedelta(minutes=2)
    store = ctx.stores.session_streams_store
    assert store is not None
    for stream, heartbeat in (("epic:10453", cto_heartbeat), ("epic:42", now - timedelta(hours=1))):
        store.open_session(
            stream_id=stream, holder=LeaseHolder("claude", "test", "instance", process_id=1),
            lineage_id="lineage", ttl_seconds=600, now=heartbeat,
        )
    old = isoformat_z(now - timedelta(days=12))
    earlier = isoformat_z(now - timedelta(minutes=20))
    ack = isoformat_z(now - timedelta(minutes=10))
    recent = isoformat_z(now - timedelta(minutes=1))
    _add_delivery(db, 1, "claude-cto", old)
    _add_delivery(db, 2, "claude-epics", earlier)
    _add_delivery(db, 3, "claude-cto-session", old)
    _add_delivery(db, 4, "cto", old)
    _add_delivery(db, 5, "driver-sender", earlier, state="acknowledged", completed=ack)
    _add_delivery(db, 6, "claude-cto", old, state="acknowledged", completed=ack)
    _add_delivery(db, 7, "claude-epics", old, state="acknowledged", completed=recent, imported=True)
    _add_delivery(db, 8, "driver-sender", old, state="expired", completed=recent)
    _add_delivery(db, 9, "driver-sender", old, state="failed", completed=recent)
    _add_delivery(db, 10, "eggbot", earlier)
    _add_delivery(db, 11, "eggbot", old, state="acknowledged", completed=ack)

    response = client.get("/api/fleet/seats")
    assert response.status_code == 200
    assert response.headers["X-Snapshot-State"] == "fresh"
    assert response.headers["Cache-Control"] == "no-store"
    payload = response.json()
    seats = {row["seat"]: row for row in payload["seats"]}
    assert payload["total"] == len(seats) == 5
    assert set(seats) == {"cto", "driver", "unresolved", "eggbot", "mac-agent"}
    assert seats["cto"] == {
        "seat": "cto", "kind": "cto", "epic": "lead-selector", "queued": 2,
        "oldest_queued_at": old, "last_activity_at": isoformat_z(cto_heartbeat),
        "last_activity_source": "lease", "lease_state": "live", "lease_reason": None,
    }
    assert seats["driver"] == {
        "seat": "driver", "kind": "driver", "epic": "test-stream", "queued": 0,
        "oldest_queued_at": None, "last_activity_at": ack, "last_activity_source": "ack",
        "lease_state": "no_lease", "lease_reason": None,
    }
    assert seats["eggbot"] == {
        "seat": "eggbot", "kind": "external", "epic": None, "queued": 1,
        "oldest_queued_at": earlier, "last_activity_at": ack, "last_activity_source": "ack",
        "lease_state": "unknown", "lease_reason": None, "silent": False,
    }
    assert seats["unresolved"]["lease_reason"] == "stream_unresolved"
    assert seats["unresolved"]["lease_state"] == "unknown"


def test_external_coordinator_silence_uses_the_newest_contact(fleet_panels):
    """Defect class: a coordinator that polls an empty inbox is marked silent, or one that stopped is not."""
    client, _ctx, _roster, db = fleet_panels
    now = datetime.now(UTC).replace(microsecond=0)
    recent, old, older = (isoformat_z(now - timedelta(hours=hours)) for hours in (1, 25, 50))
    contacts = db.parent / "external-contacts.json"

    def read():
        payload = client.get("/api/fleet/seats").json()
        rows = {row["seat"]: row for row in payload["seats"]}
        assert "silent" not in rows["driver"] and rows["driver"]["last_activity_source"] is None
        return tuple(
            (rows[name]["last_activity_at"], rows[name]["last_activity_source"], rows[name]["silent"]) for name in ("eggbot", "mac-agent"))

    _add_delivery(db, 1, "eggbot", older, state="acknowledged", completed=old)
    unknown = (old, "ack", None), (None, None, None)
    assert read() == unknown
    contacts.write_text(json.dumps({"schema": "external-contacts.v1", "contacts": {"eggbot": recent, "mac-agent": old, "driver": recent}}))
    assert read() == ((recent, "contact", False), (old, "contact", True))
    contacts.write_text(json.dumps({"schema": "external-contacts.v1", "contacts": {"eggbot": older}}))
    assert read() == ((old, "ack", True), (None, None, True))
    for broken in ("{", "[]", '{"schema": "other", "contacts": {}}', '{"schema": "external-contacts.v1", "contacts": []}',
                   '{"schema": "external-contacts.v1", "contacts": {"eggbot": "yesterday"}}'):
        contacts.write_text(broken)
        assert read() == unknown
    _add_delivery(db, 2, "eggbot", recent, state="acknowledged", completed=recent)
    assert read() == ((recent, "ack", False), (None, None, None))
    contacts.write_text(json.dumps({"schema": "external-contacts.v1", "contacts": {"eggbot": recent}}))
    db.unlink()
    assert read() == ((recent, "contact", False), (None, None, None))


def test_fleet_seats_carries_cloud_sessions_also_without_the_plane(fleet_panels, tmp_path, monkeypatch):
    """Defect class: a cloud session disappears from the page because Fleet Comms cannot be read."""
    client, _ctx, _roster, db = fleet_panels
    db.unlink()
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(tmp_path / "scratch"))
    assert client.get("/api/fleet/seats").json()["cloud_sessions"] == {"availability": "available", "sessions": [], "unreadable": 0}
    folder = tmp_path / "scratch" / "cloud-test-sessions" / "owner--repo--account"
    folder.mkdir(parents=True)
    (folder / "1").write_text("session_private")
    (folder / "session_private.json").write_text(json.dumps({
        "repository": "owner/repo", "commit": "a" * 40, "shard": 1, "shards": 8, "started_at": "2026-12-23T10:00:00+00:00",
        "read_until": "2026-12-23T11:00:00+00:00", "stopped": True, "result": "failed", "counts": {"passed": 5, "failed": 1, "text of a branch": 1}}))
    response = client.get("/api/fleet/seats")
    assert response.json()["cloud_sessions"]["sessions"] == [{
        "repository": "owner/repo", "commit": "a" * 9, "shard": 1, "shards": 8, "started_at": "2026-12-23T10:00:00Z",
        "state": "finished", "result": "failed", "counts": {"passed": 5, "failed": 1}}]
    (folder.parent / "no-folder").touch()  # a folder that cannot be read
    assert client.get("/api/fleet/seats").json()["cloud_sessions"]["availability"] == "unavailable"
    assert "session_private" not in response.text and "text of a branch" not in response.text


@pytest.mark.parametrize(("case", "availability"), [
    ("missing", "db_missing"), ("failed", "db_unavailable"),
    ("unsupported", "authority_unsupported_component"),
])
def test_fleet_seats_reports_unknown_lease_when_source_is_unavailable(fleet_panels, monkeypatch, case, availability):
    """Defect class: an unavailable lease source is displayed as an idle driver."""
    client, ctx, _roster, _db = fleet_panels
    if case == "unsupported":
        monkeypatch.setenv("LEARN_UKRAINIAN_CP_AUTHORITY_SESSION_STREAMS", "pg")
    elif case == "failed":
        path = ctx.roots.session_streams_db_path
        path.parent.mkdir(parents=True)
        path.write_text("broken store")
    payload = client.get("/api/fleet/seats").json()
    cto = next(row for row in payload["seats"] if row["seat"] == "cto")
    assert payload["lease_availability"] == availability
    assert cto["lease_state"] == "unknown"
    assert cto["lease_reason"] == availability
    assert cto["last_activity_at"] is None
    assert cto["queued"] == 0


@pytest.mark.parametrize(("config", "expected"), [
    ("{}\n", "available"), ("external_recipients: []\n", "available"),
    (None, "unavailable"), ("[]\n", "unavailable"),
    ("external_recipients: eggbot\n", "unavailable"),
    ("external_recipients: [eggbot, 12]\n", "unavailable"),
    ("external_recipients: [eggbot, " + "1" * 4301 + "]\n", "unavailable"),
    ("external_recipients: [eggbot, eggbot]\n", "unavailable"),
    ("external_recipients: [' eggbot']\n", "unavailable"),
])
def test_fleet_seats_distinguishes_empty_and_unavailable_external_rosters(fleet_panels, config, expected):
    """Defect class: malformed roster input is treated as a shorter or empty external list."""
    client, ctx, roster, db = fleet_panels
    assert ctx.stores.session_streams_database is not None
    ctx.stores.session_streams_database.connect().close()
    if config is None:
        roster.unlink()
    else:
        roster.write_text(config)
    _add_delivery(db, 1, "claude-cto", isoformat_z(datetime.now(UTC)))
    response = client.get("/api/fleet/seats")
    assert response.headers["X-Snapshot-State"] == ("fresh" if expected == "available" else "unavailable")
    assert response.json()["external_roster"] == expected
    assert {row["seat"] for row in response.json()["seats"]} == {"cto", "driver", "unresolved"}
    assert response.json()["total"] == (3 if expected == "available" else None)
    delivery_response = client.get("/api/fleet/deliveries")
    assert delivery_response.headers["X-Snapshot-State"] == response.headers["X-Snapshot-State"]
    assert delivery_response.json()["external_roster"] == expected
    assert delivery_response.json()["availability"] == (
        "available" if expected == "available" else "roster_unavailable"
    )
    assert delivery_response.json()["total"] == (1 if expected == "available" else None)
    queue = client.get("/api/fleet/deliveries", params={"seat": "cto", "state": "queued"}).json()
    cto = next(row for row in response.json()["seats"] if row["seat"] == "cto")
    assert queue["total"] == cto["queued"] == 1


def test_fleet_deliveries_avoids_recounting_only_when_page_proves_total(fleet_panels, monkeypatch):
    client, _ctx, _roster, db = fleet_panels
    _add_delivery(db, 1, "eggbot", "2026-11-22T20:00:00Z")
    _add_delivery(db, 2, "eggbot", "2026-11-22T21:00:00Z", missing=True)
    trace = []
    open_readonly = fleet_router.open_readonly

    def observe_sql(*args, **kwargs):
        conn = open_readonly(*args, **kwargs)
        conn.set_trace_callback(trace.append)
        return conn

    monkeypatch.setattr(fleet_router, "open_readonly", observe_sql)
    statements = []
    for state, limit, offset, size, total, next_offset in (
        ("queued", 50, 0, 2, 2, None),
        ("queued", 50, 1, 1, 2, None),
        ("failed", 50, 0, 0, 0, None),
        ("queued", 50, 5, 0, 2, None),
        ("queued", 2, 0, 2, 2, None),
        ("queued", 1, 0, 1, 2, 1),
    ):
        trace.clear()
        page = client.get("/api/fleet/deliveries", params={
            # allow-fixed-date: until pins the observation clock for both static deliveries.
            "state": state, "since": "all", "until": "2026-11-23T00:00:00Z", "limit": limit, "offset": offset,
        }).json()
        assert (len(page["deliveries"]), page["total"], page["next_offset"]) == (size, total, next_offset)
        statements.append(len(trace))
    # BEGIN, table check and page read, plus a count only for ambiguous pages.
    assert statements == [3, 3, 3, 4, 4, 4]


def test_fleet_deliveries_is_body_free_and_queued_totals_include_older_and_orphan_rows(fleet_panels, monkeypatch):
    """Defect class: the delivery join leaks message fields or drops rows counted in the queued backlog."""
    client, _ctx, _roster, db = fleet_panels
    now = datetime.now(UTC)
    old = isoformat_z(now - timedelta(days=12))
    recent = isoformat_z(now - timedelta(minutes=10))
    orphan_id = _add_delivery(db, 1, "claude-cto", old, missing=True)
    listed_id = _add_delivery(db, 2, "claude-epics", recent, sender="claude-cto-session")
    _add_delivery(db, 3, "claude-epics", recent, kind="unlisted-kind", message_id="unlisted-id")
    _add_delivery(db, 4, "claude-cto-session", recent)
    _add_delivery(db, 5, "driver-sender", old, state="acknowledged", completed=isoformat_z(now - timedelta(days=11)),
                  sender="eggbot", kind="request", imported=True)

    trace = []
    open_readonly = fleet_router.open_readonly

    def observe_sql(*args, **kwargs):
        conn = open_readonly(*args, **kwargs)
        conn.set_trace_callback(trace.append)
        return conn

    monkeypatch.setattr(fleet_router, "open_readonly", observe_sql)
    queue = client.get("/api/fleet/deliveries", params={"seat": "cto", "state": "queued", "limit": 2})
    assert queue.status_code == 200
    assert queue.headers["X-Snapshot-State"] == "fresh"
    assert queue.headers["X-Snapshot-Age-S"] == "0.000"
    assert queue.json()["total"] == 3
    assert queue.json()["next_offset"] == 2
    assert queue.json()["filters"] == {
        "seat": "cto", "state": "queued", "since": "all", "window_by": "created",
    }
    first, second = queue.json()["deliveries"]
    assert first == {
        "message_id": listed_id, "sender": "cto", "recipient": "cto", "kind": "message", "state": "queued",
        "attempt_count": 1, "created_at": recent, "completed_at": None,
        "dead_lettered_at": None, "dead_letter_cause": None, "waited_s": first["waited_s"],
    }
    assert first["waited_s"] >= 600
    assert second["message_id"] is None
    assert second["kind"] == second["sender"] == "other"

    page = client.get("/api/fleet/deliveries", params={"seat": "cto", "state": "queued", "since": "all", "offset": 2})
    assert page.json()["total"] == 3
    assert page.json()["next_offset"] is None
    assert len(page.json()["deliveries"]) == 1
    orphan = page.json()["deliveries"][0]
    assert orphan["message_id"] == orphan_id
    assert orphan["kind"] == orphan["sender"] == "other"
    assert client.get("/api/fleet/deliveries", params={"seat": "cto"}).json()["total"] == 2
    ack = client.get("/api/fleet/deliveries", params={"seat": "driver", "state": "acknowledged", "since": "all"})
    assert ack.json()["deliveries"][0]["waited_s"] == 86400
    assert ack.json()["deliveries"][0]["sender"] == "eggbot"
    assert ack.json()["deliveries"][0]["kind"] == "request"

    assert any("LEFT JOIN comms_messages" in sql for sql in trace)
    for token in ("body_inline", "body_artifact_id", "metadata_json", "correlation_id"):
        assert all(token not in sql for sql in trace)
    assert all("fixture-sentinel" not in response.text for response in (queue, page, ack))
    cto = next(row for row in client.get("/api/fleet/seats").json()["seats"] if row["seat"] == "cto")
    assert queue.json()["total"] == page.json()["total"] == cto["queued"]

    # Both lanes observe their exact configured recipient. A shared address
    # has no unambiguous delivery label even though both counts are known.
    lane_data = json.loads(driver_lanes.DATA_FILE.read_text())
    lane_data["lanes"][1]["sender"] = "claude-cto"
    driver_lanes.DATA_FILE.write_text(json.dumps(lane_data))
    shared = client.get("/api/fleet/deliveries", params={"seat": "driver", "state": "queued"}).json()
    seats = {row["seat"]: row for row in client.get("/api/fleet/seats").json()["seats"]}
    assert seats["driver"]["queued"] == shared["total"] == 1
    assert shared["deliveries"][0]["recipient"] == "other"
    assert seats["cto"]["queued"] == 3

    trace.clear()
    for name, value, detail in (
        ("seat", "claude-epics", "unknown_seat"),
        ("seat", "cto' OR 1=1 --", "unknown_seat"),
        ("seat", "other", "unknown_seat"),
        ("state", "not-a-state", "unknown_state"),
        ("since", "14d", "unknown_since"),
        ("window_by", "bogus", "unknown_window_by"),
        ("until", "not-a-timestamp", "invalid_until"),
        ("until", "0001-01-01T00:00:00Z", "invalid_until"),
    ):
        response = client.get("/api/fleet/deliveries", params={name: value})
        assert response.status_code == 422
        assert response.json() == {"detail": detail}
    assert trace == []


@pytest.mark.parametrize(("case", "availability"), [
    ("pg", "authority_unsupported_component"), ("missing", "db_missing"),
    ("root", "plane_root_unavailable"), ("read", "db_unavailable"), ("table", "db_unavailable"),
])
def test_fleet_panels_failed_plane_reads_have_null_totals(fleet_panels, monkeypatch, case, availability):
    """Defect class: failed or unsupported reads masquerade as empty results or expose the driver error."""
    client, _ctx, _roster, db = fleet_panels
    if case == "pg":
        monkeypatch.setenv("LEARN_UKRAINIAN_CP_AUTHORITY_FLEET_COMMS", "pg")
    elif case == "missing":
        db.unlink()
    elif case == "root":
        monkeypatch.delenv("FLEET_COMMS_ROOT")
    elif case == "read":
        db.write_text("unreadable-store-sentinel")
    else:
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("DROP TABLE authority_deliveries")
    for route in ("seats", "deliveries"):
        response = client.get(f"/api/fleet/{route}")
        assert response.status_code == 200
        assert response.headers["X-Snapshot-State"] == "unavailable"
        payload = response.json()
        assert payload["availability"] == availability
        assert payload["total"] is None
        assert "unreadable-store-sentinel" not in response.text
        if route == "seats":
            assert payload["seats"]
            assert all(row["queued"] is None for row in payload["seats"])
        else:
            assert payload["deliveries"] == []


def test_fleet_deliveries_exposes_dead_letter_date_cause_and_reconciles_event_windows(fleet_panels):
    """Defect class (F3+F4): deliveries either break default creation-time cohorts or disagree with event-time reconciliation windows (#2524)."""
    client, _ctx, _roster, db = fleet_panels
    now = datetime.now(UTC).replace(microsecond=0)
    created_old = isoformat_z(now - timedelta(days=10))
    dl_recent = isoformat_z(now - timedelta(hours=2))
    dl_older_in_week = isoformat_z(now - timedelta(days=3))
    dl_future = isoformat_z(now + timedelta(hours=1))

    # 1. Created 10d ago, dead-lettered 2h ago to registered external seat ->
    #    excluded from default creation-time 7d cohort (preserving dashboard contract),
    #    included in explicit window_by=event 24h & 7d cohorts.
    m_old_dl = _add_delivery(
        db, 1, "eggbot", created_old, state="dead_lettered", completed=dl_recent, sender="claude-cto",
    )
    # 2. Non-roster worker dead-lettered 3d ago ->
    #    excluded from default roster-only view, visible when window_by=event and seat=None as recipient="other".
    m_worker_dl = _add_delivery(
        db, 2, "worker-task-dead", dl_older_in_week, state="dead_lettered",
        completed=dl_older_in_week, sender="claude-cto",
    )
    # 3. Future-dated dead letter created 2h ago to cto ->
    #    included in default creation-time 7d cohort, excluded from rolling event-time windows.
    m_future_dl = _add_delivery(
        db, 3, "claude-cto", dl_recent, state="dead_lettered", completed=dl_future, sender="eggbot",
    )
    # 4. Non-roster worker expired by recipient_settled 2h ago -> visible under window_by=event&state=expired with cause.
    m_settled = _add_delivery(
        db, 4, "worker-task-settled", dl_recent, state="expired", completed=dl_recent, sender="claude-cto",
    )
    # 5. Non-roster worker failed with dirty/unlisted dead-letter reason -> cause collapses to "other".
    #    F10: completed_at is 2h ago while its linked worker_failed dead letter is stamped 5s later,
    #    proving window_by=dead_letter filters strictly on dl.created_at while window_by=event&state=failed
    #    retains completion-time selection for failed_deliveries.
    dl_failed_completed = isoformat_z(now - timedelta(hours=2))
    dl_failed_at = isoformat_z(now - timedelta(hours=2) + timedelta(seconds=5))
    dl_between = isoformat_z(now - timedelta(hours=2) + timedelta(seconds=2))
    m_failed = _add_delivery(
        db, 5, "worker-task-failed", created_old, state="failed", completed=dl_failed_completed, sender="claude-cto",
    )
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany(
            "INSERT INTO authority_dead_letters VALUES (?, ?, NULL, ?, ?)",
            [
                ("authority-dead-letter_" + "1" * 32, "delivery-1", "attempts_exhausted", dl_recent),
                ("authority-dead-letter_" + "2" * 32, "delivery-2", "attempts_exhausted", dl_older_in_week),
                ("authority-dead-letter_" + "3" * 32, "delivery-3", "attempts_exhausted", dl_future),
                ("authority-dead-letter_" + "4" * 32, "delivery-4", "recipient_settled", dl_recent),
                ("authority-dead-letter_" + "5" * 32, "delivery-5", "unvetted-secret-reason", dl_failed_at),
            ],
        )

    # F3: default creation-time cohort preserves comms.html contract (created in last 7d, roster seats only).
    default_week = client.get("/api/fleet/deliveries", params={"state": "dead_lettered", "since": "7d"}).json()
    assert default_week["filters"]["window_by"] == "created"
    assert default_week["total"] == 1
    assert [row["message_id"] for row in default_week["deliveries"]] == [m_future_dl]
    assert default_week["deliveries"][0]["dead_lettered_at"] == dl_future
    assert default_week["deliveries"][0]["dead_letter_cause"] == "attempts_exhausted"

    # Explicit window_by=event switches to event-time reconciliation bounds matching /api/comms/v1/metrics,
    # including when state is omitted (F7) and when filtering by seat=other (F5).
    eggbot_event_all_states = client.get(
        "/api/fleet/deliveries", params={"seat": "eggbot", "since": "24h", "window_by": "event"},
    ).json()
    assert eggbot_event_all_states["total"] == 1
    assert eggbot_event_all_states["deliveries"][0]["message_id"] == m_old_dl

    other_event_dl = client.get(
        "/api/fleet/deliveries",
        params={"seat": "other", "state": "dead_lettered", "since": "7d", "window_by": "event"},
    ).json()
    assert other_event_dl["filters"]["seat"] == "other"
    assert other_event_dl["total"] == 1
    assert other_event_dl["deliveries"][0]["message_id"] == m_worker_dl
    assert other_event_dl["deliveries"][0]["recipient"] == "other"

    day_dl = client.get(
        "/api/fleet/deliveries", params={"state": "dead_lettered", "since": "24h", "window_by": "event"},
    ).json()
    assert day_dl["filters"]["window_by"] == "event"
    assert day_dl["total"] == 1
    assert day_dl["deliveries"][0]["message_id"] == m_old_dl
    assert day_dl["deliveries"][0]["recipient"] == "eggbot"
    assert day_dl["deliveries"][0]["dead_lettered_at"] == dl_recent
    assert day_dl["deliveries"][0]["dead_letter_cause"] == "attempts_exhausted"

    week_dl = client.get(
        "/api/fleet/deliveries", params={"state": "dead_lettered", "since": "7d", "window_by": "event"},
    ).json()
    assert week_dl["total"] == 2
    assert [row["message_id"] for row in week_dl["deliveries"]] == [m_old_dl, m_worker_dl]
    assert week_dl["deliveries"][1]["recipient"] == "other"
    assert week_dl["deliveries"][1]["dead_lettered_at"] == dl_older_in_week
    assert week_dl["deliveries"][1]["dead_letter_cause"] == "attempts_exhausted"
    assert "worker-task-dead" not in json.dumps(week_dl)

    cto_dl = client.get(
        "/api/fleet/deliveries", params={"seat": "cto", "state": "dead_lettered", "since": "7d", "window_by": "event"},
    ).json()
    assert cto_dl["total"] == 0

    day_expired = client.get(
        "/api/fleet/deliveries", params={"state": "expired", "since": "24h", "window_by": "event"},
    ).json()
    assert day_expired["total"] == 1
    assert day_expired["deliveries"][0]["message_id"] == m_settled
    assert day_expired["deliveries"][0]["recipient"] == "other"
    assert day_expired["deliveries"][0]["dead_lettered_at"] == dl_recent
    assert day_expired["deliveries"][0]["dead_letter_cause"] == "recipient_settled"

    day_failed = client.get(
        "/api/fleet/deliveries", params={"state": "failed", "since": "24h", "window_by": "event"},
    ).json()
    assert day_failed["total"] == 1
    assert day_failed["deliveries"][0]["message_id"] == m_failed
    assert day_failed["deliveries"][0]["dead_letter_cause"] == "other"
    assert "unvetted-secret-reason" not in json.dumps(day_failed)

    # F10: pinned between d.completed_at and dl.created_at, window_by=dead_letter excludes m_failed
    # (matching /api/comms/v1/dead-letters), whereas window_by=event&state=failed keeps completion time.
    dl_mode_between = client.get(
        "/api/fleet/deliveries",
        params={"since": "24h", "window_by": "dead_letter", "until": dl_between},
    ).json()
    assert dl_mode_between["filters"]["window_by"] == "dead_letter"
    assert m_failed not in [row["message_id"] for row in dl_mode_between["deliveries"]]
    assert set(row["message_id"] for row in dl_mode_between["deliveries"]) == {m_old_dl, m_settled}
    dl_mode_after = client.get(
        "/api/fleet/deliveries",
        params={"since": "24h", "window_by": "dead_letter", "until": dl_failed_at},
    ).json()
    assert m_failed in [row["message_id"] for row in dl_mode_after["deliveries"]]
    failed_between = client.get(
        "/api/fleet/deliveries",
        params={"state": "failed", "since": "24h", "window_by": "event", "until": dl_between},
    ).json()
    assert [row["message_id"] for row in failed_between["deliveries"]] == [m_failed]

    # Cross-endpoint reconciliation: /api/comms/v1/metrics, /api/comms/v1/dead-letters, /api/fleet/deliveries, and /api/fleet/health agree.
    from lu_machinery.api import comms_router, state_helpers

    state_helpers.cache_invalidate()
    reconcile_app = FastAPI()
    reconcile_app.state.ctx = _ctx
    reconcile_app.include_router(comms_router.router, prefix="/api/comms")
    reconcile_app.include_router(fleet_router.router, prefix="/api/fleet")
    reconcile_client = TestClient(reconcile_app)
    metrics_payload = reconcile_client.get("/api/comms/v1/metrics").json()
    observed_at = metrics_payload["observed_at"]
    dl_detail_7d = reconcile_client.get(
        "/api/comms/v1/dead-letters", params={"since": "7d", "until": observed_at},
    ).json()
    health_payload = reconcile_client.get("/api/fleet/health").json()
    # 24h genuine dead letters: dl-1 (attempts_exhausted) + dl-5 (failed/other); dl-4 is recipient_settled cleanup; dl-3 is future.
    assert metrics_payload["failure_windows"]["24h"]["dead_letters"]["total"] == 2
    assert metrics_payload["failure_windows"]["24h"]["dead_letters"]["excluded_cleanup"]["by_reason"] == {
        "expired_by_cleanup": 0, "recipient_settled": 1,
    }
    assert metrics_payload["failure_windows"]["24h"]["failed_deliveries"]["total"] == day_failed["total"] == 1
    assert metrics_payload["failure_windows"]["7d"]["dead_letters"]["total"] == dl_detail_7d["total"] == 3
    assert metrics_payload["failure_windows"]["7d"]["dead_letters"]["by_cause"]["attempts_exhausted"] == week_dl["total"] == 2
    assert metrics_payload["failure_windows"]["7d"]["dead_letters"]["by_recipient"] == {"eggbot": 1, "other": 2}
    assert metrics_payload["failure_windows"]["7d"]["dead_letters"]["by_seat"] == {"eggbot": 1, "other": 2}
    # /api/fleet/health counts recent authority_dead_letters excluding expected cleanup (note: health has no upper bound so dl-3 is 3rd in 24h).
    assert health_payload["authority_health"]["dead_letters"] >= 2

    # Graceful fallback when an older store lacks authority_dead_letters.
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DROP TABLE authority_dead_letters")
    fallback = client.get(
        "/api/fleet/deliveries", params={"state": "dead_lettered", "since": "24h", "window_by": "event"},
    ).json()
    assert fallback["availability"] == "available"
    assert fallback["total"] == 1
    assert fallback["deliveries"][0]["message_id"] == m_old_dl
    assert fallback["deliveries"][0]["dead_lettered_at"] is None
    assert fallback["deliveries"][0]["dead_letter_cause"] is None
    # F17: event-mode fallback without authority_dead_letters keeps rows but marks coverage incomplete.
    assert fallback["coverage"] == {
        "complete": False,
        "reason": "table_missing",
        "owner": "fleet-comms",
    }
    fallback_failed = client.get(
        "/api/fleet/deliveries", params={"state": "failed", "since": "24h", "window_by": "event"},
    ).json()
    assert fallback_failed["coverage"] == {
        "complete": True,
        "reason": "complete",
        "owner": "none",
    }
    dl_mode_missing = client.get(
        "/api/fleet/deliveries", params={"since": "24h", "window_by": "dead_letter"},
    ).json()
    assert dl_mode_missing["availability"] == "table_missing"
    assert dl_mode_missing["total"] is None
    state_helpers.cache_invalidate()
    missing_metrics = reconcile_client.get("/api/comms/v1/metrics").json()
    assert missing_metrics["coverage"] == {
        "complete": False,
        "reason": "table_missing",
        "owner": "fleet-comms",
        "detail_route": "/api/comms/v1/dead-letters",
    }
    missing_detail = reconcile_client.get("/api/comms/v1/dead-letters").json()
    assert missing_detail["availability"] == "table_missing"
    assert missing_detail["total"] is None
    assert missing_detail["coverage"] == {
        "complete": False,
        "reason": "table_missing",
        "owner": "fleet-comms",
        "undated_excluded": 0,
        "unrecognized_event_ids": 0,
    }

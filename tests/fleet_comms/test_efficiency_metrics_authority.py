"""WP-C: authority-aware metrics/backlog/dead-letters (cold-start-opt PR-3)."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest

from lu_machinery.fleet_comms.cli import EXIT_OK
from lu_machinery.fleet_comms.cli import main as cli_main
from lu_machinery.fleet_comms.efficiency_metrics import (
    DEAD_LETTER_CAUSES,
    EXPECTED_CLEANUP_REASONS,
    RECENT_DEAD_LETTERS_LIMIT,
    collect_dead_letters_authority,
    collect_delivery_backlog_authority,
    collect_efficiency_metrics_authority,
)
from lu_machinery.fleet_comms.opsec_store import COMMS_RESPONSE_SCHEMA_VERSION


def _seed_authority_plane(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    plane_db = root / "comms.sqlite3"
    conn = sqlite3.connect(plane_db)
    conn.executescript(
        """
        CREATE TABLE authority_deliveries (
          delivery_id TEXT PRIMARY KEY,
          message_id TEXT NOT NULL,
          recipient TEXT NOT NULL,
          state TEXT NOT NULL,
          deadline_at TEXT,
          lease_owner TEXT,
          lease_expires_at TEXT,
          fence_token INTEGER NOT NULL DEFAULT 0,
          attempt_count INTEGER NOT NULL DEFAULT 0,
          acknowledgment_artifact_id TEXT,
          terminal_sha256 TEXT,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          completed_at TEXT
        );
        CREATE TABLE authority_dead_letters (
          dead_letter_id TEXT PRIMARY KEY,
          delivery_id TEXT UNIQUE,
          job_id TEXT UNIQUE,
          reason_code TEXT NOT NULL,
          created_at TEXT NOT NULL
        );
        CREATE TABLE authority_jobs (
          job_id TEXT PRIMARY KEY,
          job_kind TEXT NOT NULL,
          subject_id TEXT NOT NULL,
          payload_artifact_id TEXT NOT NULL,
          state TEXT NOT NULL,
          deadline_at TEXT,
          lease_owner TEXT,
          lease_expires_at TEXT,
          fence_token INTEGER NOT NULL DEFAULT 0,
          attempt_count INTEGER NOT NULL DEFAULT 0,
          result_artifact_id TEXT,
          terminal_sha256 TEXT,
          idempotency_key TEXT,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          completed_at TEXT
        );
        -- Every pg store has comms_messages (pg migration v2) before the
        -- authority tables (v3); the pg metrics reader fails closed without it.
        CREATE TABLE comms_messages (
          message_id TEXT PRIMARY KEY,
          conversation_id TEXT NOT NULL,
          in_reply_to TEXT,
          kind TEXT NOT NULL,
          sender TEXT NOT NULL,
          recipient TEXT,
          body_inline TEXT,
          body_artifact_id TEXT,
          content_sha256 TEXT,
          metadata_json TEXT NOT NULL DEFAULT '{}',
          created_at TEXT NOT NULL
        );
        INSERT INTO comms_messages VALUES
          ('auth-m1','conv1',NULL,'request','codex','claude',NULL,NULL,NULL,'{}',
           '2026-08-01T12:00:00Z');
        INSERT INTO authority_deliveries VALUES
          ('auth-d1','auth-m1','claude','queued',NULL,NULL,NULL,0,0,NULL,NULL,
           '2026-08-01T12:00:00Z','2026-08-01T12:00:00Z',NULL),
          ('auth-d2','auth-m2','codex','running',NULL,'worker',NULL,1,1,NULL,NULL,
           '2026-08-01T12:01:00Z','2026-08-01T12:02:00Z',NULL),
          ('auth-d3','auth-m3','gemini','queued',NULL,NULL,NULL,0,0,NULL,NULL,
           '2026-08-01T12:03:00Z','2026-08-01T12:03:00Z',NULL),
          ('auth-d4','auth-m4','agy','acknowledged',NULL,NULL,NULL,0,1,NULL,'sha',
           '2026-08-01T11:00:00Z','2026-08-01T11:05:00Z','2026-08-01T11:05:00Z');
        INSERT INTO authority_dead_letters VALUES
          ('auth-dl1','auth-d4',NULL,'attempts_exhausted','2026-08-01T11:06:00Z');
        INSERT INTO authority_jobs VALUES
          ('auth-j1','request','auth-m1','art1','queued',NULL,NULL,NULL,0,0,NULL,NULL,'k1',
           '2026-08-01T12:00:00Z','2026-08-01T12:00:00Z',NULL);
        """
    )
    conn.commit()
    conn.close()
    return plane_db


def _run_cli(argv: list[str], capsys) -> dict:
    code = cli_main(argv)
    assert code == EXIT_OK
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert isinstance(payload, dict)
    return payload


def test_sqlite_metrics_do_not_require_psycopg(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LEARN_UKRAINIAN_CP_AUTHORITY_FLEET_COMMS", "sqlite")
    monkeypatch.setenv("FLEET_COMMS_MESSAGE_PLANE", "authority")
    monkeypatch.setitem(sys.modules, "psycopg", None)
    db = _seed_authority_plane(tmp_path / "plane")

    metrics = _run_cli(["metrics", "--root", str(db.parent)], capsys)
    assert metrics["store"]["reachable"] is True
    assert metrics["deliveries"]["queued"] == 2
    assert metrics["dead_letters"] == 1


def test_sqlite_schema_probe_and_error_handling_do_not_require_psycopg(tmp_path, monkeypatch, capsys):
    from lu_machinery.fleet_comms.migrations import apply_migrations

    monkeypatch.setenv("LEARN_UKRAINIAN_CP_AUTHORITY_FLEET_COMMS", "sqlite")
    monkeypatch.setitem(sys.modules, "psycopg", None)
    argv = ["plane-status", "--root", str(tmp_path)]
    with closing(sqlite3.connect(tmp_path / "comms.sqlite3")) as conn:
        assert _run_cli(argv, capsys)["schema"]["db_error"] == "schema_read_failed"
        version = apply_migrations(conn)

    status = _run_cli(argv, capsys)
    assert status["store"]["reachable"] is True
    assert status["schema"]["applied_version"] == version


def test_backlog_defaults_authority_when_plane_authority(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    plane_root = tmp_path / "plane"
    plane_db = _seed_authority_plane(plane_root)
    monkeypatch.setenv("FLEET_COMMS_MESSAGE_PLANE", "authority")

    payload = _run_cli(
        ["backlog", "--root", str(plane_root)],
        capsys,
    )
    assert payload["source"] == "authority"
    assert payload["response_schema_version"] == COMMS_RESPONSE_SCHEMA_VERSION
    assert payload["store"] == {
        "kind": "comms-plane", "authority": "sqlite", "reachable": True,
    }
    assert "db_path" not in payload
    assert payload["total"] == 2
    assert payload["by_agent"] == {"claude": 1, "codex": 1}
    assert payload["by_status"] == {"queued": 1, "running": 1}
    assert "gemini" not in payload["by_agent"]

    direct = collect_delivery_backlog_authority(plane_db, exclude_retired=True)
    assert direct["total"] == 2

    metrics = _run_cli(
        ["metrics", "--root", str(plane_root)],
        capsys,
    )
    assert metrics["source"] == "authority"
    assert metrics["store"]["kind"] == "comms-plane"
    assert metrics["response_schema_version"] == COMMS_RESPONSE_SCHEMA_VERSION
    assert "db_path" not in metrics
    assert metrics["deliveries"]["queued"] == 2
    assert metrics["dead_letters"] == 1
    assert metrics["jobs"]["queued"] == 1

    dead = _run_cli(
        ["dead-letters", "--root", str(plane_root)],
        capsys,
    )
    assert dead["source"] == "authority"
    assert dead["store"]["kind"] == "comms-plane"
    assert "db_path" not in dead
    assert dead["total"] == 1
    assert dead["by_reason"]["attempts_exhausted"] == 1


def test_authority_collectors_are_read_only(tmp_path: Path) -> None:
    plane_db = _seed_authority_plane(tmp_path / "plane")
    with patch("sqlite3.connect", wraps=sqlite3.connect) as connect:
        collect_delivery_backlog_authority(plane_db)
        assert connect.called
        uri = connect.call_args.args[0]
        assert isinstance(uri, str)
        assert uri.startswith("file:")
        assert "mode=ro" in uri
        assert connect.call_args.kwargs.get("uri") is True


_AUTHORITY_COLLECTORS = (
    collect_delivery_backlog_authority,
    collect_dead_letters_authority,
    collect_efficiency_metrics_authority,
)


@pytest.fixture(params=["sqlite", "shadow", pytest.param("pg", marks=pytest.mark.postgres)])
def authority_db(request, tmp_path, monkeypatch):
    """Identical TEXT timestamp fixtures in sqlite and an isolated real pg schema."""
    engine = request.param
    dsn = (os.environ.get("LEARN_UKRAINIAN_CP_PG_DSN") or "").strip()
    if engine == "pg" and not dsn:
        pytest.skip("LEARN_UKRAINIAN_CP_PG_DSN unset/empty — Postgres tests skipped")
    monkeypatch.setenv("LEARN_UKRAINIAN_CP_AUTHORITY_FLEET_COMMS", engine)
    plane_db = _seed_authority_plane(tmp_path / "seed")
    seed = sqlite3.connect(plane_db)
    if engine != "pg":
        try:
            yield plane_db, seed
        finally:
            seed.close()
        return

    import psycopg
    from psycopg import sql

    import lu_machinery.fleet_comms.efficiency_metrics as metrics_mod

    schema = sql.Identifier(f"metrics_{uuid.uuid4().hex}")
    with psycopg.connect(dsn, autocommit=True) as writer:
        writer.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        try:
            writer.execute(sql.SQL("SET search_path TO {}").format(schema))
            for name, ddl in seed.execute("SELECT name, sql FROM sqlite_master WHERE type='table'"):
                writer.execute(ddl)
                rows = seed.execute(f"SELECT * FROM {name}").fetchall()
                if rows:
                    with writer.cursor() as cursor:
                        cursor.executemany(
                            sql.SQL("INSERT INTO {} VALUES ({})").format(
                                sql.Identifier(name),
                                sql.SQL(",").join(sql.Placeholder() for _ in rows[0]),
                            ),
                            rows,
                        )
            real_connect = metrics_mod.cp_connect

            def scoped_connect(*args, **kwargs):
                conn = real_connect(*args, **kwargs)
                conn.autocommit = True
                conn.execute(sql.SQL("SET search_path TO {}").format(schema))
                # The collector must interpret naive sqlite timestamps as UTC.
                conn.execute("SET TIME ZONE 'Pacific/Honolulu'")
                return conn

            monkeypatch.setattr(metrics_mod, "cp_connect", scoped_connect)
            yield tmp_path / "absent" / "comms.sqlite3", writer
        finally:
            seed.close()
            writer.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


def test_authority_metrics_do_not_repeat_schema_probes_within_snapshot(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from lu_machinery.fleet_comms import efficiency_metrics

    db = _seed_authority_plane(tmp_path / "plane")
    statements: list[str] = []
    conn = efficiency_metrics.open_readonly(db)
    conn.set_trace_callback(statements.append)
    monkeypatch.setattr(efficiency_metrics, "open_readonly", lambda path: conn)

    metrics = collect_efficiency_metrics_authority(db, now=datetime(2026, 8, 2, tzinfo=UTC))
    assert metrics["deliveries"]["queued"] == 2
    assert metrics["jobs"]["queued"] == 1
    assert metrics["failure_windows"]["24h"]["dead_letters"]["total"] == 1
    assert statements[0] == "BEGIN" and statements[-1] == "ROLLBACK"
    probes = [sql for sql in statements if "sqlite_master" in sql]
    for table in ("authority_deliveries", "authority_jobs"):
        assert sum(table in sql for sql in probes) == 1
    assert len(statements) <= 14


def test_authority_metrics_engine_parity(authority_db, tmp_path, monkeypatch):
    import hashlib
    from datetime import UTC, datetime

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from lu_machinery.api import comms_router, state_helpers
    from lu_machinery.api.monitor_context import fixture_context

    plane_db, _ = authority_db
    fixed_now = datetime(2026, 9, 1, 12, 0, 0, 500000, tzinfo=UTC)
    empty_version = hashlib.sha256(b"").hexdigest()
    metrics = collect_efficiency_metrics_authority(plane_db, now=fixed_now)
    assert metrics == {
        "content_included": False,
        "observed_at": "2026-09-01T12:00:00Z",
        "deliveries": {"queued": 2, "running": 1, "acknowledged": 1},
        "jobs": {"queued": 1},
        "dead_letters": 1,
        "latency_seconds": {
            "delivery_created_to_done": {"n": 1, "avg": 300.0, "min": 300.0, "max": 300.0},
        },
        "retired_endpoint_pending": {"gemini": 1},
        "failure_lifetime": {
            "dead_letters": 1,
            "dead_letters_excluded_cleanup": 0,
            "failed_deliveries": 0,
            "failed_jobs": 0,
        },
        "failure_windows": {
            label: {
                "dead_letters": {
                    "total": 0,
                    "by_recipient": {},
                    "by_cause": dict.fromkeys(DEAD_LETTER_CAUSES, 0),
                    "excluded_cleanup": {
                        "total": 0,
                        "by_reason": dict.fromkeys(EXPECTED_CLEANUP_REASONS, 0),
                    },
                    "recent": [],
                    "recent_coverage": {
                        "returned": 0,
                        "total": 0,
                        "omitted": 0,
                        "truncated": False,
                        "undated_excluded": 0,
                        "event_set_version": empty_version,
                        "reason": "complete",
                        "owner": "none",
                    },
                },
                **{metric: {"total": 0, "by_recipient": {}} for metric in ("failed_deliveries", "failed_jobs")},
            } for label in ("24h", "7d")
        },
    }
    # Defect class (F6): HTTP metrics and dead-letter detail must agree on both SQLite and PG-only stores (no local SQLite file).
    state_helpers.cache_invalidate()
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(plane_db.parent))
    monkeypatch.setenv("FLEET_COMMS_MESSAGE_PLANE", "authority")
    http_app = FastAPI()
    http_app.state.ctx = fixture_context(tmp_path)
    http_app.include_router(comms_router.router, prefix="/api/comms")
    http_client = TestClient(http_app)
    http_metrics = http_client.get("/api/comms/v1/metrics").json()
    http_detail = http_client.get("/api/comms/v1/dead-letters", params={"since": "all"}).json()
    assert http_metrics.get("db_missing") is not True
    assert http_metrics["store"]["reachable"] is True
    assert http_metrics["dead_letters"] == 1
    assert http_detail["availability"] == "available"
    assert http_detail["store"]["reachable"] is True
    assert http_detail["total"] == 1
    state_helpers.cache_invalidate()
    backlog = collect_delivery_backlog_authority(plane_db)
    assert backlog["total"] == 2
    assert backlog["by_agent"] == {"codex": 1, "claude": 1}
    assert backlog["by_status"] == {"running": 1, "queued": 1}
    assert backlog["rows"] == [
        {"delivery_id": "auth-d2", "message_id": "auth-m2", "to_agent": "codex",
         "status": "running", "attempt_count": 1, "dispatched_at": "2026-08-01T12:02:00Z"},
        {"delivery_id": "auth-d1", "message_id": "auth-m1", "to_agent": "claude",
         "status": "queued", "attempt_count": 0, "dispatched_at": "2026-08-01T12:00:00Z"},
    ]
    assert backlog["exclude_retired"] == ["gemini"]
    all_backlog = collect_delivery_backlog_authority(plane_db, exclude_retired=False, limit=1)
    assert all_backlog["total"] == 1
    assert all_backlog["by_agent"] == {"gemini": 1}
    assert all_backlog["exclude_retired"] == []
    assert collect_delivery_backlog_authority(plane_db, limit=0)["rows"] == []
    dead = collect_dead_letters_authority(plane_db)
    assert dead == {
        "total": 1, "by_reason": {"attempts_exhausted": 1},
        "rows": [{"dead_letter_id": "auth-dl1", "delivery_id": "auth-d4", "job_id": None,
                  "reason": "attempts_exhausted", "reason_code": "attempts_exhausted",
                  "created_at": "2026-08-01T11:06:00Z"}],
    }
    limited_dead = collect_dead_letters_authority(plane_db, limit=0)
    assert limited_dead == {**dead, "rows": []}


def test_authority_latency_offsets_fractional_and_incomplete(authority_db):
    plane_db, writer = authority_db
    writer.execute(
        "UPDATE authority_deliveries SET created_at = '2026-08-01T11:00:00', "
        "completed_at = '2026-08-01T13:00:01.250+02:00' WHERE delivery_id = 'auth-d4'"
    )
    writer.execute(
        "UPDATE authority_deliveries SET completed_at = '2026-08-01T12:00:02.750Z' "
        "WHERE delivery_id = 'auth-d1'"
    )
    writer.execute("UPDATE authority_deliveries SET completed_at = '' WHERE delivery_id = 'auth-d2'")
    writer.commit()
    metrics = collect_efficiency_metrics_authority(plane_db)
    assert metrics["latency_seconds"]["delivery_created_to_done"] == {
        "n": 2, "avg": 2.0, "min": 1.25, "max": 2.75,
    }


def test_authority_no_completed_latency(authority_db):
    plane_db, writer = authority_db
    writer.execute("UPDATE authority_deliveries SET completed_at = NULL")
    writer.commit()
    assert collect_efficiency_metrics_authority(plane_db)["latency_seconds"] == {}


def test_authority_connections_are_readonly_and_closed(authority_db):
    from lu_machinery.fleet_comms.efficiency_metrics import EfficiencyMetricsReadError, _connect_ro

    plane_db, _ = authority_db
    with pytest.raises((sqlite3.OperationalError, EfficiencyMetricsReadError)), _connect_ro(plane_db) as conn:
        conn.execute("DELETE FROM authority_deliveries")
    if isinstance(conn, sqlite3.Connection):
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
    else:
        assert conn.closed
    assert collect_efficiency_metrics_authority(plane_db)["deliveries"]["queued"] == 2


@pytest.mark.parametrize("collector", _AUTHORITY_COLLECTORS)
@pytest.mark.parametrize("local_file", [False, True])
def test_pg_missing_dsn_never_returns_stale_or_empty_sqlite(
    collector, local_file, tmp_path, monkeypatch,
):
    from lu_machinery.control_plane.storage import ControlPlanePgDsnMissingError

    plane_db = _seed_authority_plane(tmp_path / "plane") if local_file else tmp_path / "missing.db"
    monkeypatch.setenv("LEARN_UKRAINIAN_CP_AUTHORITY_FLEET_COMMS", "pg")
    monkeypatch.delenv("LEARN_UKRAINIAN_CP_PG_DSN", raising=False)
    with (
        patch("sqlite3.connect", side_effect=AssertionError("sqlite fallback")),
        pytest.raises(ControlPlanePgDsnMissingError),
    ):
        collector(plane_db)
    assert plane_db.exists() is local_file


@pytest.mark.parametrize("collector", _AUTHORITY_COLLECTORS)
def test_pg_query_errors_are_typed_and_redacted(collector, tmp_path, monkeypatch):
    import psycopg

    import lu_machinery.fleet_comms.efficiency_metrics as metrics_mod

    class BrokenConnection:
        closed = False

        def execute(self, query, params=()):
            if query.startswith("SET TIME ZONE"):
                return None
            raise psycopg.errors.UndefinedColumn("private query/driver details")

        def close(self):
            self.closed = True

    conn = BrokenConnection()
    monkeypatch.setenv("LEARN_UKRAINIAN_CP_AUTHORITY_FLEET_COMMS", "pg")
    monkeypatch.setattr(metrics_mod, "cp_connect", lambda *args, **kwargs: conn)
    with pytest.raises(metrics_mod.EfficiencyMetricsReadError) as exc:
        collector(tmp_path / "absent.db")
    assert str(exc.value) == "control-plane store 'fleet_comms' metrics read failed"
    assert conn.closed


def test_sqlite_missing_authority_file_stays_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("LEARN_UKRAINIAN_CP_AUTHORITY_FLEET_COMMS", "sqlite")
    plane_db = tmp_path / "missing.db"
    assert collect_delivery_backlog_authority(plane_db)["total"] == 0
    assert collect_dead_letters_authority(plane_db)["total"] == 0
    assert collect_efficiency_metrics_authority(plane_db)["deliveries"] == {}
    assert not plane_db.exists()


@pytest.mark.parametrize("collector", _AUTHORITY_COLLECTORS)
def test_missing_pg_schema_fails_closed(authority_db, collector):
    from lu_machinery.fleet_comms.efficiency_metrics import EfficiencyMetricsReadError

    plane_db, writer = authority_db
    writer.execute("DROP TABLE authority_deliveries")
    writer.execute("DROP TABLE authority_dead_letters")
    writer.execute("DROP TABLE authority_jobs")
    writer.commit()
    if isinstance(writer, sqlite3.Connection):
        # Preserve optional-table behavior for old sqlite migration snapshots.
        assert collector(plane_db).get("total", 0) == 0
    else:
        with pytest.raises(EfficiencyMetricsReadError, match="metrics table unavailable"):
            collector(plane_db)


@pytest.mark.parametrize("schema_version", [1, 2])
@pytest.mark.parametrize("active_status", ["running", "spawning"])
def test_bottleneck_metadata_uses_authority_dialect(authority_db, tmp_path, schema_version, active_status):
    """Mixed-version active records must not be counted as completed dispatches."""
    from datetime import UTC, datetime

    from lu_machinery.fleet_comms.efficiency_metrics import collect_stream_bottleneck_metrics

    plane_db, writer = authority_db
    writer.execute(
        "CREATE TABLE formal_review_jobs (review_id TEXT PRIMARY KEY, repository TEXT, "
        "pr_number INTEGER, created_at TEXT, stream_epic INTEGER, task_family TEXT)"
    )
    writer.execute(
        "CREATE TABLE github_publications (review_id TEXT, published_at TEXT, status_context TEXT)"
    )
    writer.execute(
        "INSERT INTO formal_review_jobs VALUES "
        "('review1', 'owner/repo', 1, '2026-08-01T11:00:00Z', 4707, 'metrics')"
    )
    writer.execute(
        "INSERT INTO github_publications VALUES "
        "('review1', '2026-08-01T11:05:00Z', 'fleet/cross-family-review')"
    )
    writer.commit()
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "legacy.json").write_text(json.dumps({
        "task_id": "legacy", "schema_version": schema_version,
        "status": "done", "stream_epic": 4707, "task_family": "metrics",
        "started_at": "2026-08-01T11:00:00Z", "finished_at": "2026-08-01T11:02:00Z",
    }))
    (tasks / "active.json").write_text(json.dumps({
        "task_id": "active", "schema_version": 2, "status": active_status,
        "started_at": "2026-08-01T11:00:00Z", "finished_at": "2026-08-01T11:02:00Z",
    }))
    payload = collect_stream_bottleneck_metrics(
        tasks_dir=tasks, plane_db=plane_db, now=datetime(2026, 8, 1, 12, tzinfo=UTC),
        github_lookup=lambda **kwargs: (None, "lookup failed"),
    )
    assert payload["by_stream_epic"]["4707"]["formal_cf_publication"]["duration_s"] == {
        "min": 300.0, "max": 300.0, "avg": 300.0,
    }
    assert payload["by_stream_epic"]["4707"]["dispatch"]["duration_s"]["avg"] == 120.0
    assert payload["unclassified"]["by_stream_epic"]["dispatch"]["raw"] == {
        "event_count": 1, "duration_count": 0, "unfinished_count": 1,
    }
    assert payload["unclassified"]["by_task_family"]["dispatch"]["backlog_age_s"] == 3600.0
    assert payload["source_errors"] == [{
        "source": "github", "error_kind": "pr_lookup_failed", "pr_number": 1,
        "store": {"kind": "comms-plane", "reachable": True},
    }]


def test_recent_failures_exclude_old_events_and_group_recipients(tmp_path: Path, monkeypatch) -> None:
    from datetime import UTC, datetime
    db = _seed_authority_plane(tmp_path / 'plane')
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE authority_deliveries SET state='failed', completed_at='2026-11-13T10:00:00Z' WHERE delivery_id='auth-d1'")
        conn.execute("UPDATE authority_deliveries SET state='failed', completed_at='2026-11-10T10:00:00+00:00' WHERE delivery_id='auth-d2'")
        conn.execute("UPDATE authority_deliveries SET state='failed', completed_at='2026-11-13T13:00:00Z' WHERE delivery_id='auth-d3'")
        conn.execute("INSERT INTO authority_dead_letters VALUES ('new','auth-d1',NULL,'failed','2026-11-13T10:00:00Z')")
        # A deliberate expire-stale cleanup is not a failure in any window or lifetime total.
        conn.execute("INSERT INTO authority_dead_letters VALUES ('swept','auth-d3',NULL,'expired_by_cleanup','2026-11-13T11:00:00Z')")
        conn.execute("UPDATE authority_jobs SET state='failed', completed_at='2026-11-12T12:00:00Z'")
    metrics = collect_efficiency_metrics_authority(db, now=datetime(2026, 11, 13, 12, tzinfo=UTC))
    assert metrics['failure_windows']['24h'] == {
        'dead_letters': {
            'total': 1, 'by_recipient': {'claude': 1},
            'by_cause': {**dict.fromkeys(DEAD_LETTER_CAUSES, 0), 'other': 1},
            'excluded_cleanup': {'total': 1, 'by_reason': {'expired_by_cleanup': 1, 'recipient_settled': 0}},
            'recent': [{
                'dead_letter_id': 'new',
                'dead_lettered_at': '2026-11-13T10:00:00Z',
                'cause': 'other',
                'recipient': 'claude',
                'state': 'failed',
                'subject_kind': 'delivery',
            }],
            'recent_coverage': {
                'returned': 1, 'total': 1, 'omitted': 0, 'truncated': False,
                'undated_excluded': 0,
                'event_set_version': metrics['failure_windows']['24h']['dead_letters']['recent_coverage']['event_set_version'],
                'reason': 'complete', 'owner': 'none',
            },
        },
        'failed_deliveries': {'total': 1, 'by_recipient': {'claude': 1}},
        'failed_jobs': {'total': 1, 'by_recipient': {'claude': 1}},
    }
    assert metrics['failure_windows']['7d']['failed_deliveries'] == {'total': 2, 'by_recipient': {'claude': 1, 'codex': 1}}
    assert metrics['failure_lifetime'] == {
        'dead_letters': 2, 'dead_letters_excluded_cleanup': 1, 'failed_deliveries': 3, 'failed_jobs': 1,
    }

    from fastapi.testclient import TestClient

    from lu_machinery.api.main import create_app
    from lu_machinery.api.monitor_context import fixture_context
    from lu_machinery.api.product_contribution import ProductContribution

    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE authority_deliveries SET recipient='private/session-identity' WHERE delivery_id='auth-d1'")
    from lu_machinery.fleet_comms import efficiency_metrics

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 13, 12, tzinfo=UTC)

    monkeypatch.setattr(efficiency_metrics, "datetime", FrozenDatetime)
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(db.parent))
    monkeypatch.setenv("FLEET_COMMS_MESSAGE_PLANE", "authority")
    app = create_app(fixture_context(tmp_path), product=ProductContribution())
    app.state.metrics_snapshot.interval = float("inf")  # refresh after each fixture state change
    with TestClient(app) as client:
        response = client.get('/api/comms/v1/metrics')
        assert response.status_code == 200
        public = response.json()
        assert public['failure_lifetime'] == {
            'dead_letters': 2, 'dead_letters_excluded_cleanup': 1, 'failed_deliveries': 3, 'failed_jobs': 1,
        }
        assert 'private/session-identity' not in response.text
        assert public['failure_windows']['24h']['dead_letters']['by_recipient'] == {'other': 1}
        assert public['failure_windows']['24h']['dead_letters']['by_cause'] == {
            **dict.fromkeys(DEAD_LETTER_CAUSES, 0), 'other': 1,
        }
        assert public['failure_windows']['24h']['dead_letters']['excluded_cleanup'] == {
            'total': 1, 'by_reason': {'expired_by_cleanup': 1, 'recipient_settled': 0},
        }
        assert public['failure_windows']['24h']['dead_letters']['recent'] == [{
            'dead_letter_id': None,
            'dead_lettered_at': '2026-11-13T10:00:00Z',
            'cause': 'other',
            'recipient': 'other',
            'seat': 'other',
            'state': 'failed',
            'subject_kind': 'delivery',
        }]
        assert public['failure_windows']['24h']['dead_letters']['recent_coverage']['reason'] == 'unrecognized_event_id'
        assert public['failure_windows']['24h']['dead_letters']['recent_coverage']['owner'] == 'fleet-comms'
        app.state.metrics_snapshot.refresh()
        scrape = client.get('/metrics')
        assert scrape.status_code == 200
        assert 'lu_fleet_comms_dead_letters_recent{window="24h"} 1.0' in scrape.text
        assert 'lu_fleet_comms_collection_success 1.0' in scrape.text
        assert 'private/session-identity' not in scrape.text
        monkeypatch.setenv("FLEET_COMMS_ROOT", str(tmp_path / 'absent'))
        app.state.metrics_snapshot.refresh()
        unavailable = client.get('/metrics').text
        assert 'lu_fleet_comms_collection_success 0.0' in unavailable
        assert 'lu_fleet_comms_dead_letters_recent{' not in unavailable


def test_recipient_settled_excluded_from_failure_windows_and_reconciled_with_causes(
    tmp_path: Path, monkeypatch,
) -> None:
    """Defect class: settled-worker cleanup inflates dead-letter counts or metrics drop dead-letter dates and causes (#2524)."""
    from datetime import UTC, datetime

    from fastapi.testclient import TestClient

    from lu_machinery import agent_identity
    from lu_machinery.api.main import create_app
    from lu_machinery.api.monitor_context import fixture_context
    from lu_machinery.api.product_contribution import ProductContribution
    from lu_machinery.fleet_comms import efficiency_metrics

    db = _seed_authority_plane(tmp_path / "plane")
    roster = tmp_path / "area_assignments.yaml"
    roster.write_text("external_recipients: [external-bot]\n", encoding="utf-8")
    monkeypatch.setattr(agent_identity, "ASSIGNMENTS_PATH", roster)

    dl_settled_id = "authority-dead-letter_" + "1" * 32
    dl_exhausted_id = "authority-dead-letter_" + "2" * 32
    dl_cleanup_id = "authority-dead-letter_" + "3" * 32
    dl_job_exp_id = "authority-dead-letter_" + "4" * 32
    with sqlite3.connect(db) as conn:
        # 24h: only expected settlement cleanup (expired delivery to settled worker) -> 0 genuine dead letters.
        conn.execute(
            "INSERT INTO authority_deliveries VALUES "
            "('d-settled','m-settled','worker-task-1','expired',NULL,NULL,NULL,0,0,NULL,NULL,"
            "'2026-12-11T09:00:00Z','2026-12-11T10:00:00Z','2026-12-11T10:00:00Z')"
        )
        conn.execute(
            "INSERT INTO authority_dead_letters VALUES (?, 'd-settled', NULL, 'recipient_settled', '2026-12-11T10:00:00Z')",
            (dl_settled_id,),
        )
        # 7d (outside 24h): genuine attempts_exhausted to configured external seat + deadline_expired job.
        conn.execute(
            "INSERT INTO authority_deliveries VALUES "
            "('d-exhausted','m-exhausted','external-bot','dead_lettered',NULL,NULL,NULL,0,20,NULL,NULL,"
            "'2026-12-07T10:00:00Z','2026-12-08T04:46:49Z','2026-12-08T04:46:49Z')"
        )
        conn.execute(
            "INSERT INTO authority_dead_letters VALUES (?, 'd-exhausted', NULL, 'attempts_exhausted', '2026-12-08T04:46:49Z')",
            (dl_exhausted_id,),
        )
        conn.execute(
            "INSERT INTO authority_jobs VALUES "
            "('j-expired','request','auth-m1','art2','expired','2026-12-07T00:00:00Z',NULL,NULL,0,1,NULL,NULL,'k2',"
            "'2026-12-06T00:00:00Z','2026-12-07T00:00:00Z','2026-12-07T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO authority_dead_letters VALUES (?, 'NULL-unused', NULL, 'expired_by_cleanup', '2026-12-07T01:00:00Z')",
            (dl_cleanup_id,),
        )
        conn.execute(
            "INSERT INTO authority_dead_letters VALUES (?, NULL, 'j-expired', 'deadline_expired', '2026-12-07T00:00:00Z')",
            (dl_job_exp_id,),
        )

    now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
    metrics = collect_efficiency_metrics_authority(db, now=now)
    # Lifetime reconciliation: raw dead_letters (5) == failure_lifetime.dead_letters (3) + excluded_cleanup (2).
    assert metrics["dead_letters"] == 5
    assert metrics["failure_lifetime"]["dead_letters"] == 3
    assert metrics["failure_lifetime"]["dead_letters_excluded_cleanup"] == 2
    assert (
        metrics["failure_lifetime"]["dead_letters"]
        + metrics["failure_lifetime"]["dead_letters_excluded_cleanup"]
        == metrics["dead_letters"]
    )
    # 24h window: 0 genuine dead letters, 1 excluded recipient_settled cleanup.
    day = metrics["failure_windows"]["24h"]["dead_letters"]
    assert day["total"] == 0
    assert day["by_recipient"] == {}
    assert day["by_cause"] == dict.fromkeys(DEAD_LETTER_CAUSES, 0)
    assert day["excluded_cleanup"] == {
        "total": 1, "by_reason": {"expired_by_cleanup": 0, "recipient_settled": 1},
    }
    assert day["recent"] == []
    # 7d window: 2 genuine dead letters (delivery attempts_exhausted + job deadline_expired), 2 cleanups.
    week = metrics["failure_windows"]["7d"]["dead_letters"]
    assert week["total"] == 2
    assert week["by_recipient"] == {"external-bot": 1, "claude": 1}
    assert week["by_cause"]["attempts_exhausted"] == 1
    assert week["by_cause"]["job_expired"] == 1
    assert week["excluded_cleanup"] == {
        "total": 2, "by_reason": {"expired_by_cleanup": 1, "recipient_settled": 1},
    }
    assert week["recent"] == [
        {
            "dead_letter_id": dl_exhausted_id,
            "dead_lettered_at": "2026-12-08T04:46:49Z",
            "cause": "attempts_exhausted",
            "recipient": "external-bot",
            "state": "dead_lettered",
            "subject_kind": "delivery",
        },
        {
            "dead_letter_id": dl_job_exp_id,
            "dead_lettered_at": "2026-12-07T00:00:00Z",
            "cause": "job_expired",
            "recipient": "claude",
            "state": "expired",
            "subject_kind": "job",
        },
    ]

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(efficiency_metrics, "datetime", FrozenDatetime)
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(db.parent))
    monkeypatch.setenv("FLEET_COMMS_MESSAGE_PLANE", "authority")
    app = create_app(fixture_context(tmp_path), product=ProductContribution())
    with TestClient(app) as client:
        public = client.get("/api/comms/v1/metrics").json()
        assert public["observed_at"] == "2026-12-11T12:00:00Z"
        assert public["failure_windows"]["24h"]["dead_letters"]["total"] == 0
        assert public["failure_windows"]["24h"]["dead_letters"]["excluded_cleanup"]["by_reason"] == {
            "expired_by_cleanup": 0, "recipient_settled": 1,
        }
        pub_week = public["failure_windows"]["7d"]["dead_letters"]
        assert pub_week["total"] == 2
        assert pub_week["by_recipient"] == {"external-bot": 1, "claude": 1}
        assert pub_week["by_seat"] == {"external-bot": 1, "other": 1}
        assert pub_week["by_cause"]["attempts_exhausted"] == 1
        assert pub_week["by_cause"]["job_expired"] == 1
        assert pub_week["recent"] == [
            {**week["recent"][0], "seat": "external-bot"},
            {**week["recent"][1], "seat": "other"},
        ]
        assert pub_week["recent_coverage"] == {
            "returned": 2,
            "total": 2,
            "omitted": 0,
            "truncated": False,
            "undated_excluded": 0,
            "unrecognized_event_ids": 0,
            "event_set_version": week["recent_coverage"]["event_set_version"],
            "detail_route": "/api/comms/v1/dead-letters",
            "reason": "complete",
            "owner": "none",
        }
        assert "worker-task-1" not in json.dumps(public)

    # Cap check: recent list never exceeds RECENT_DEAD_LETTERS_LIMIT while total stays exact.
    with sqlite3.connect(db) as conn:
        for idx in range(RECENT_DEAD_LETTERS_LIMIT + 5):
            ts = f"2026-12-11T11:{idx:02d}:00Z" if idx < 60 else "2026-12-11T11:59:59Z"
            conn.execute(
                "INSERT INTO authority_dead_letters VALUES (?, NULL, NULL, 'attempts_exhausted', ?)",
                (f"authority-dead-letter_{idx:032x}", ts),
            )
    capped = collect_efficiency_metrics_authority(db, now=now)["failure_windows"]["24h"]["dead_letters"]
    assert capped["total"] == RECENT_DEAD_LETTERS_LIMIT + 5
    assert len(capped["recent"]) == RECENT_DEAD_LETTERS_LIMIT
    assert capped["recent_coverage"] == {
        "returned": RECENT_DEAD_LETTERS_LIMIT,
        "total": RECENT_DEAD_LETTERS_LIMIT + 5,
        "omitted": 5,
        "truncated": True,
        "undated_excluded": 0,
        "event_set_version": capped["recent_coverage"]["event_set_version"],
        "reason": "truncated_recent_sample",
        "owner": "fleet-comms",
    }


def test_dead_letter_events_reconcile_identical_timestamp_jobs_and_pagination(
    tmp_path: Path, monkeypatch,
) -> None:
    """Defect class (F1): same-second job dead letters collide or drop from the 50-row sample with no paginated detail or coverage metadata."""
    from datetime import UTC, datetime

    from fastapi.testclient import TestClient

    from lu_machinery import agent_identity
    from lu_machinery.api.main import create_app
    from lu_machinery.api.monitor_context import fixture_context
    from lu_machinery.api.product_contribution import ProductContribution
    from lu_machinery.fleet_comms import efficiency_metrics

    db = _seed_authority_plane(tmp_path / "plane")
    roster = tmp_path / "area_assignments.yaml"
    roster.write_text("external_recipients: [external-bot]\n", encoding="utf-8")
    monkeypatch.setattr(agent_identity, "ASSIGNMENTS_PATH", roster)

    job_id_a = "authority-job_" + "a" * 32
    job_id_b = "authority-job_" + "b" * 32
    dl_job_a = "authority-dead-letter_" + "a" * 32
    dl_job_b = "authority-dead-letter_" + "b" * 32
    same_ts = "2026-12-11T08:00:00Z"

    with sqlite3.connect(db) as conn:
        # Two distinct expired jobs for the same recipient at the exact same second with the same cause.
        conn.execute(
            "INSERT INTO authority_jobs VALUES (?, 'request', 'auth-m1', 'art-a', 'expired', "
            "?, NULL, NULL, 0, 1, NULL, NULL, 'k-a', '2026-12-11T07:00:00Z', ?, ?)",
            (job_id_a, same_ts, same_ts, same_ts),
        )
        conn.execute(
            "INSERT INTO authority_jobs VALUES (?, 'request', 'auth-m1', 'art-b', 'expired', "
            "?, NULL, NULL, 0, 1, NULL, NULL, 'k-b', '2026-12-11T07:00:00Z', ?, ?)",
            (job_id_b, same_ts, same_ts, same_ts),
        )
        conn.execute(
            "INSERT INTO authority_dead_letters VALUES (?, NULL, ?, 'deadline_expired', ?)",
            (dl_job_a, job_id_a, same_ts),
        )
        conn.execute(
            "INSERT INTO authority_dead_letters VALUES (?, NULL, ?, 'deadline_expired', ?)",
            (dl_job_b, job_id_b, same_ts),
        )
        # Push both job dead letters out of the 50-row recent sample with 52 newer delivery dead letters.
        for idx in range(52):
            deliv_id = f"authority-delivery_{idx:032x}"
            msg_id = f"message_{idx:032x}"
            dl_id = f"authority-dead-letter_{idx:032x}"
            ts = f"2026-12-11T10:{idx:02d}:00Z"
            conn.execute(
                "INSERT INTO authority_deliveries VALUES (?, ?, 'external-bot', 'dead_lettered', "
                "NULL, NULL, NULL, 0, 20, NULL, NULL, ?, ?, ?)",
                (deliv_id, msg_id, ts, ts, ts),
            )
            conn.execute(
                "INSERT INTO authority_dead_letters VALUES (?, ?, NULL, 'attempts_exhausted', ?)",
                (dl_id, deliv_id, ts),
            )
        # Add one expected cleanup row in window to verify include_cleanup separation.
        conn.execute(
            "INSERT INTO authority_dead_letters VALUES (?, NULL, NULL, 'recipient_settled', '2026-12-11T11:30:00Z')",
            ("authority-dead-letter_" + "c" * 32,),
        )

    now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(efficiency_metrics, "datetime", FrozenDatetime)
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(db.parent))
    monkeypatch.setenv("FLEET_COMMS_MESSAGE_PLANE", "authority")
    app = create_app(fixture_context(tmp_path), product=ProductContribution())
    with TestClient(app) as client:
        metrics_payload = client.get("/api/comms/v1/metrics").json()
        day_dl = metrics_payload["failure_windows"]["24h"]["dead_letters"]
        assert day_dl["total"] == 54
        assert len(day_dl["recent"]) == RECENT_DEAD_LETTERS_LIMIT
        pinned_version = day_dl["recent_coverage"]["event_set_version"]
        assert isinstance(pinned_version, str) and len(pinned_version) == 64
        assert day_dl["recent_coverage"] == {
            "returned": 50,
            "total": 54,
            "omitted": 4,
            "truncated": True,
            "undated_excluded": 0,
            "unrecognized_event_ids": 0,
            "event_set_version": pinned_version,
            "detail_route": "/api/comms/v1/dead-letters",
            "reason": "truncated_recent_sample",
            "owner": "fleet-comms",
        }
        # Neither job event fits in the 50-row sample, so paginated detail must recover both cleanly.
        assert all(item["subject_kind"] == "delivery" for item in day_dl["recent"])

        observed_at = metrics_payload["observed_at"]
        seen_ids: list[str] = []
        seen_jobs: list[dict] = []
        offset = 0
        while True:
            page = client.get(
                "/api/comms/v1/dead-letters",
                params={
                    "since": "24h", "until": observed_at,
                    "event_set_version": pinned_version, "limit": 20, "offset": offset,
                },
            ).json()
            assert page["availability"] == "available"
            assert page["event_set_version"] == pinned_version
            assert page["total"] == day_dl["total"] == 54
            assert page["excluded_cleanup"]["by_reason"]["recipient_settled"] == 1
            assert page["coverage"]["complete"] is True
            assert page["coverage"]["owner"] == "none"
            for row in page["dead_letters"]:
                seen_ids.append(row["dead_letter_id"])
                if row["subject_kind"] == "job":
                    seen_jobs.append(row)
            if page["next_offset"] is None:
                break
            offset = page["next_offset"]

        assert len(seen_ids) == len(set(seen_ids)) == 54
        assert [(row["dead_letter_id"], row["job_id"], row["dead_lettered_at"], row["cause"]) for row in seen_jobs] == [
            (dl_job_b, job_id_b, same_ts, "job_expired"),
            (dl_job_a, job_id_a, same_ts, "job_expired"),
        ]

        # F1 pagination drift: a same-second commit at `until` must fail closed on pinned pagination
        # and flag unpinned offset pagination so no event is silently repeated or skipped.
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO authority_dead_letters VALUES (?, NULL, NULL, 'attempts_exhausted', ?)",
                ("authority-dead-letter_" + "e" * 32, observed_at),
            )
        drifted = client.get(
            "/api/comms/v1/dead-letters",
            params={
                "since": "24h", "until": observed_at,
                "event_set_version": pinned_version, "limit": 20, "offset": 20,
            },
        ).json()
        assert drifted["dead_letters"] == []
        assert drifted["total"] is None
        assert drifted["next_offset"] is None
        assert drifted["expected_event_set_version"] == pinned_version
        assert drifted["event_set_version"] != pinned_version
        assert drifted["coverage"] == {
            "complete": False,
            "reason": "event_set_changed",
            "owner": "fleet-comms",
            "undated_excluded": 0,
            "unrecognized_event_ids": 0,
        }
        unpinned = client.get(
            "/api/comms/v1/dead-letters",
            params={"since": "24h", "until": observed_at, "limit": 20, "offset": 20},
        ).json()
        assert unpinned["coverage"]["complete"] is False
        assert unpinned["coverage"]["reason"] == "unpinned_pagination_offset"
        assert unpinned["coverage"]["owner"] == "fleet-comms"

        # Direct filter for job dead letters and for cleanup history.
        jobs_only = client.get(
            "/api/comms/v1/dead-letters",
            params={"since": "24h", "until": observed_at, "subject_kind": "job", "cause": "job_expired"},
        ).json()
        assert jobs_only["total"] == 2
        assert {row["dead_letter_id"] for row in jobs_only["dead_letters"]} == {dl_job_a, dl_job_b}

        with_cleanup = client.get(
            "/api/comms/v1/dead-letters",
            params={"since": "24h", "until": observed_at, "include_cleanup": "true", "limit": 100},
        ).json()
        assert with_cleanup["total"] == 56
        assert sum(1 for row in with_cleanup["dead_letters"] if row["is_cleanup"]) == 1

        # Fail-closed 422 on invalid query parameters (including F9 lower-bound overflow).
        for param, value, detail in (
            ("since", "14d", "unknown_since"),
            ("until", "not-a-timestamp", "invalid_until"),
            ("until", "0001-01-01T00:00:00Z", "invalid_until"),
            ("event_set_version", "not-a-sha256", "invalid_event_set_version"),
            ("subject_kind", "bogus", "unknown_subject_kind"),
            ("cause", "bogus", "unknown_cause"),
            ("seat", "nonexistent-seat", "unknown_seat"),
        ):
            bad = client.get("/api/comms/v1/dead-letters", params={param: value})
            assert bad.status_code == 422
            assert bad.json()["detail"] == detail


def test_dead_letter_raw_and_classified_totals_stay_consistent_under_concurrent_write(
    tmp_path: Path, monkeypatch,
) -> None:
    """Defect class (F2): concurrent writer committing between separate count and scan queries splits raw dead_letters from failure_lifetime."""
    from datetime import UTC, datetime

    from lu_machinery.fleet_comms import efficiency_metrics

    db = _seed_authority_plane(tmp_path / "plane")
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "UPDATE authority_deliveries SET state='failed', completed_at='2026-12-11T10:00:00Z' WHERE delivery_id='auth-d1'"
        )
        conn.commit()

    real_open = efficiency_metrics.open_readonly
    interleaved = {"done": False}

    class InterleavingConnection:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        @property
        def row_factory(self):
            return self._inner.row_factory

        @row_factory.setter
        def row_factory(self, value) -> None:
            self._inner.row_factory = value

        def execute(self, sql: str, params=()):
            cursor = self._inner.execute(sql, params)
            # Right after the first authority_deliveries read, commit a concurrent terminal failure
            # and its worker_failed dead letter on a separate writer connection.
            if not interleaved["done"] and "FROM authority_deliveries GROUP BY state" in sql:
                interleaved["done"] = True
                with sqlite3.connect(db) as writer:
                    writer.execute(
                        "UPDATE authority_deliveries SET state='failed', completed_at='2026-12-11T11:00:00Z' "
                        "WHERE delivery_id='auth-d2'"
                    )
                    writer.execute(
                        "INSERT INTO authority_dead_letters VALUES (?, 'auth-d2', NULL, 'worker_failed', '2026-12-11T11:00:00Z')",
                        ("authority-dead-letter_" + "f" * 32,),
                    )
                    writer.commit()
            return cursor

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

    monkeypatch.setattr(efficiency_metrics, "open_readonly", lambda path: InterleavingConnection(real_open(path)))
    monkeypatch.setattr(
        efficiency_metrics,
        "is_sqlite_connection",
        lambda conn: isinstance(conn, (sqlite3.Connection, InterleavingConnection)),
    )

    metrics = collect_efficiency_metrics_authority(db, now=datetime(2026, 12, 11, 12, 0, tzinfo=UTC))
    assert interleaved["done"] is True
    # Single-snapshot read + single-scan raw total keep all lifetime breakdowns internally consistent.
    assert (
        metrics["dead_letters"]
        == metrics["failure_lifetime"]["dead_letters"]
        + metrics["failure_lifetime"]["dead_letters_excluded_cleanup"]
    )
    assert metrics["deliveries"]["failed"] == metrics["failure_lifetime"]["failed_deliveries"] == 1
    assert metrics["dead_letters"] == 1


def test_metrics_and_detail_share_whole_second_cutoff_precision(
    tmp_path: Path, monkeypatch,
) -> None:
    """Defect class (F4): sub-second observation instant causes metrics to exclude a lower-bound event that detail includes."""
    from datetime import UTC, datetime

    from fastapi.testclient import TestClient

    from lu_machinery import agent_identity
    from lu_machinery.api import fleet_router, state_helpers
    from lu_machinery.api.main import create_app
    from lu_machinery.api.monitor_context import fixture_context
    from lu_machinery.api.product_contribution import ProductContribution
    from lu_machinery.fleet_comms import efficiency_metrics
    from lu_machinery.ops import driver_lanes

    db = _seed_authority_plane(tmp_path / "plane")
    lanes_path = tmp_path / "driver_lanes.json"
    lane_defaults = {
        "kind": "claude", "goal": "driver.md", "launcher": "launch.sh",
        "model": "test-model", "effort": "high",
    }
    lanes_path.write_text(
        json.dumps({
            "schema_version": 1,
            "guard_sender": "guard",
            **dict.fromkeys(driver_lanes.SETTINGS, 1),
            "lanes": [dict(lane_defaults, session="cto", name="cto", epic="epics", sender="claude-epics", lead=True)],
        }),
        encoding="utf-8",
    )
    roster = tmp_path / "area_assignments.yaml"
    roster.write_text("external_recipients: [external-bot]\n", encoding="utf-8")
    monkeypatch.setattr(driver_lanes, "DATA_FILE", lanes_path)
    monkeypatch.setattr(agent_identity, "ASSIGNMENTS_PATH", roster)

    # Exact lower bound for 24h at 2026-12-11T12:00:00.500Z (truncated to 12:00:00Z -> cutoff 12:00:00Z previous day).
    on_cutoff = "2026-12-10T12:00:00Z"
    before_cutoff = "2026-12-10T11:59:59Z"
    dl_on = "authority-dead-letter_" + "1" * 32
    dl_before = "authority-dead-letter_" + "2" * 32
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO authority_deliveries VALUES "
            "('authority-delivery_" + "1" * 32 + "', 'message_" + "1" * 32 + "', 'claude-cto', 'dead_lettered', "
            "NULL, NULL, NULL, 0, 20, NULL, NULL, '2026-12-01T00:00:00Z', ?, ?)",
            (on_cutoff, on_cutoff),
        )
        conn.execute(
            "INSERT INTO authority_dead_letters VALUES (?, 'authority-delivery_" + "1" * 32 + "', NULL, 'attempts_exhausted', ?)",
            (dl_on, on_cutoff),
        )
        conn.execute(
            "INSERT INTO authority_deliveries VALUES "
            "('authority-delivery_" + "2" * 32 + "', 'message_" + "2" * 32 + "', 'claude-cto', 'dead_lettered', "
            "NULL, NULL, NULL, 0, 20, NULL, NULL, '2026-12-01T00:00:00Z', ?, ?)",
            (before_cutoff, before_cutoff),
        )
        conn.execute(
            "INSERT INTO authority_dead_letters VALUES (?, 'authority-delivery_" + "2" * 32 + "', NULL, 'attempts_exhausted', ?)",
            (dl_before, before_cutoff),
        )

    subsecond_now = datetime(2026, 12, 11, 12, 0, 0, 500000, tzinfo=UTC)

    class SubsecondDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return subsecond_now

    monkeypatch.setattr(efficiency_metrics, "datetime", SubsecondDatetime)
    monkeypatch.setattr(fleet_router, "datetime", SubsecondDatetime)
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(db.parent))
    monkeypatch.setenv("FLEET_COMMS_MESSAGE_PLANE", "authority")
    state_helpers.cache_invalidate()
    app = create_app(fixture_context(tmp_path), product=ProductContribution())
    with TestClient(app) as client:
        metrics_payload = client.get("/api/comms/v1/metrics").json()
        detail_payload = client.get(
            "/api/comms/v1/dead-letters",
            params={"since": "24h", "until": "2026-12-11T12:00:00.500Z"},
        ).json()
        deliveries_payload = client.get(
            "/api/fleet/deliveries",
            params={"state": "dead_lettered", "since": "24h", "window_by": "event", "until": "2026-12-11T12:00:00.500Z"},
        ).json()

    assert metrics_payload["observed_at"] == "2026-12-11T12:00:00Z"
    assert metrics_payload["failure_windows"]["24h"]["dead_letters"]["total"] == 1
    assert detail_payload["total"] == 1
    assert detail_payload["dead_letters"][0]["dead_letter_id"] == dl_on
    assert deliveries_payload["total"] == 1
    assert deliveries_payload["deliveries"][0]["dead_lettered_at"] == on_cutoff


def test_metrics_and_detail_share_canonical_seat_keys_while_preserving_prometheus_labels(
    tmp_path: Path, monkeypatch,
) -> None:
    """Defect class (F5): metrics emit sender aliases while delivery detail filters only by canonical seat keys (returning 422)."""
    from datetime import UTC, datetime

    from fastapi.testclient import TestClient

    from lu_machinery import agent_identity
    from lu_machinery.api import state_helpers
    from lu_machinery.api.main import create_app
    from lu_machinery.api.monitor_context import fixture_context
    from lu_machinery.api.product_contribution import ProductContribution
    from lu_machinery.fleet_comms import efficiency_metrics
    from lu_machinery.ops import driver_lanes

    db = _seed_authority_plane(tmp_path / "plane")
    lanes_path = tmp_path / "driver_lanes.json"
    lane_defaults = {
        "kind": "claude", "goal": "driver.md", "launcher": "launch.sh",
        "model": "test-model", "effort": "high",
    }
    lanes_path.write_text(
        json.dumps({
            "schema_version": 1,
            "guard_sender": "guard",
            **dict.fromkeys(driver_lanes.SETTINGS, 1),
            "lanes": [
                dict(lane_defaults, session="cto", name="cto", epic="epics", sender="claude-epics", lead=True),
                dict(lane_defaults, session="infra-s", name="infra", epic="infra", sender="claude-infra"),
            ],
        }),
        encoding="utf-8",
    )
    roster = tmp_path / "area_assignments.yaml"
    roster.write_text("external_recipients: [eggbot]\n", encoding="utf-8")
    monkeypatch.setattr(driver_lanes, "DATA_FILE", lanes_path)
    monkeypatch.setattr(agent_identity, "ASSIGNMENTS_PATH", roster)

    ts = "2026-12-11T11:00:00Z"
    rows = [
        ("1", "claude-cto"),
        ("2", "claude-infra"),
        ("3", "eggbot"),
        ("4", "worker-task-unlisted"),
    ]
    with sqlite3.connect(db) as conn:
        for hexch, recip in rows:
            deliv_id = "authority-delivery_" + hexch * 32
            msg_id = "message_" + hexch * 32
            dl_id = "authority-dead-letter_" + hexch * 32
            conn.execute(
                "INSERT INTO authority_deliveries VALUES (?, ?, ?, 'dead_lettered', "
                "NULL, NULL, NULL, 0, 20, NULL, NULL, ?, ?, ?)",
                (deliv_id, msg_id, recip, ts, ts, ts),
            )
            conn.execute(
                "INSERT INTO authority_dead_letters VALUES (?, ?, NULL, 'attempts_exhausted', ?)",
                (dl_id, deliv_id, ts),
            )

    now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(efficiency_metrics, "datetime", FrozenDatetime)
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(db.parent))
    monkeypatch.setenv("FLEET_COMMS_MESSAGE_PLANE", "authority")
    state_helpers.cache_invalidate()
    app = create_app(fixture_context(tmp_path), product=ProductContribution())
    app.state.metrics_snapshot.interval = float("inf")
    with TestClient(app) as client:
        metrics_payload = client.get("/api/comms/v1/metrics").json()
        day_dl = metrics_payload["failure_windows"]["24h"]["dead_letters"]
        # Prometheus-compatible recipient labels are preserved alongside canonical seat keys.
        assert day_dl["by_recipient"] == {
            "claude-cto": 1, "claude-infra": 1, "eggbot": 1, "other": 1,
        }
        assert day_dl["by_seat"] == {"cto": 1, "infra": 1, "eggbot": 1, "other": 1}

        app.state.metrics_snapshot.refresh()
        scrape = client.get("/metrics").text
        assert 'lu_fleet_comms_dead_letters_recent_by_recipient{recipient="claude-cto",window="24h"} 1.0' in scrape
        assert 'lu_fleet_comms_dead_letters_recent_by_recipient{recipient="claude-infra",window="24h"} 1.0' in scrape

        # Every by_seat key reconciles directly to /api/comms/v1/dead-letters?seat=<key>.
        observed_at = metrics_payload["observed_at"]
        for seat_key, expected_count in day_dl["by_seat"].items():
            resp = client.get(
                "/api/comms/v1/dead-letters",
                params={"seat": seat_key, "since": "24h", "until": observed_at},
            )
            assert resp.status_code == 200
            assert resp.json()["total"] == expected_count
            assert all(row["seat"] == seat_key for row in resp.json()["dead_letters"])

        # Every by_seat key (including "other") reconciles directly to /api/fleet/deliveries?seat=<key>&window_by=event.
        for seat_key, expected_count in day_dl["by_seat"].items():
            resp = client.get(
                "/api/fleet/deliveries",
                params={"seat": seat_key, "state": "dead_lettered", "since": "24h", "window_by": "event", "until": observed_at},
            )
            assert resp.status_code == 200
            assert resp.json()["total"] == expected_count
            assert resp.json()["filters"]["seat"] == seat_key
            assert all(row["recipient"] == seat_key for row in resp.json()["deliveries"])

        # F11, F12 & F15: when the external roster disappears, both /api/comms/v1/dead-letters
        # and /api/fleet/deliveries reconciliation modes (window_by=dead_letter, window_by=event)
        # must fail closed with roster_unavailable and fleet-comms coverage before checking
        # unknown_seat (for both saved external and surviving driver seat filters), and
        # /api/comms/v1/metrics must report owned roster_unavailable coverage.
        roster.unlink()
        for saved_seat in ("eggbot", "cto", "other", None):
            params = {"since": "24h", "until": observed_at}
            if saved_seat is not None:
                params["seat"] = saved_seat
            outage = client.get("/api/comms/v1/dead-letters", params=params)
            assert outage.status_code == 200, saved_seat
            outage_body = outage.json()
            assert outage_body["availability"] == "roster_unavailable", saved_seat
            assert outage_body["total"] is None, saved_seat
            assert outage_body["dead_letters"] == [], saved_seat
            assert outage_body["coverage"]["complete"] is False, saved_seat
            assert outage_body["coverage"]["reason"] == "roster_unavailable", saved_seat
            assert outage_body["coverage"]["owner"] == "fleet-comms", saved_seat
            for mode in ("dead_letter", "event"):
                fleet_outage = client.get(
                    "/api/fleet/deliveries",
                    params={**params, "window_by": mode},
                )
                assert fleet_outage.status_code == 200, (mode, saved_seat)
                fleet_body = fleet_outage.json()
                assert fleet_body["availability"] == "roster_unavailable", (mode, saved_seat)
                assert fleet_body["total"] is None, (mode, saved_seat)
                assert fleet_body["deliveries"] == [], (mode, saved_seat)
                assert fleet_body["coverage"] == {
                    "complete": False,
                    "reason": "roster_unavailable",
                    "owner": "fleet-comms",
                }, (mode, saved_seat)
        state_helpers.cache_invalidate()
        metrics_outage = client.get("/api/comms/v1/metrics").json()
        assert metrics_outage["coverage"] == {
            "complete": False,
            "reason": "roster_unavailable",
            "owner": "fleet-comms",
            "detail_route": "/api/comms/v1/dead-letters",
        }


def test_collector_dead_letter_filters_share_one_read_without_slicing_the_combined_page(tmp_path):
    """A second query can observe a different generation, and filtering a limited page loses jobs."""
    from datetime import UTC, datetime

    from lu_machinery.common.task_store_paths import CollectorTaskBatch, CollectorTaskIndex
    from lu_machinery.fleet_comms.efficiency_metrics import collect_dead_letter_events_authority

    db = _seed_authority_plane(tmp_path / "plane")
    now = datetime(2026, 8, 2, tzinfo=UTC)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO authority_dead_letters VALUES "
                     "('earlier',NULL,'auth-j1','deadline_expired','2026-08-01T10:00:00Z')")
        conn.execute("INSERT INTO authority_dead_letters VALUES "
                     "('swept','auth-d3',NULL,'expired_by_cleanup','2026-08-01T11:00:00Z')")

    def page(kind, batch=None):
        return collect_dead_letter_events_authority(db, subject_kind=kind, now=now, limit=1, batch=batch)

    expected = {kind: page(kind) for kind in (None, "delivery", "job")}
    assert expected[None]["total"] == 2 and expected["job"]["rows"][0]["dead_letter_id"] == "earlier"
    batch = CollectorTaskBatch(CollectorTaskIndex(tmp_path, dict))
    assert page(None, batch) == expected[None]
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO authority_jobs VALUES ('auth-j2','request','auth-m1','art2','expired',"
                     "NULL,NULL,NULL,0,0,NULL,NULL,'k2','2026-08-01T10:00:00Z','2026-08-01T12:00:00Z',NULL)")
        conn.execute("INSERT INTO authority_dead_letters VALUES "
                     "('later',NULL,'auth-j2','deadline_expired','2026-08-01T12:00:00Z')")
    assert page("delivery", batch) == expected["delivery"]
    assert page("job", batch) == expected["job"]
    assert page("job", CollectorTaskBatch(batch.index))["total"] == 2

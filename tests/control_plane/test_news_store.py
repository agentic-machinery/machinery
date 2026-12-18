"""Tests for driver_state.news_items store, CLI validation, deduplication, and retention cleaning."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from lu_machinery.control_plane import news_store

NEWS_DDL = """
CREATE SCHEMA IF NOT EXISTS driver_state;
CREATE TABLE IF NOT EXISTS driver_state.news_items (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_key text NOT NULL UNIQUE,
    title text NOT NULL,
    link text NOT NULL,
    extra_links jsonb NOT NULL DEFAULT '[]'::jsonb,
    source text NOT NULL,
    published_at timestamptz NOT NULL DEFAULT now(),
    fetched_at timestamptz NOT NULL DEFAULT now(),
    summary text NOT NULL DEFAULT '',
    archived_quote text NOT NULL DEFAULT '',
    archived_at timestamptz,
    topic text NOT NULL CHECK (topic IN ('security', 'ai', 'kubedojo', 'servers', 'ukrainian', 'weekly')),
    projects text[] NOT NULL CHECK (cardinality(projects) >= 1),
    urgency text NOT NULL DEFAULT 'daily' CHECK (urgency IN ('urgent', 'daily', 'weekly', 'dropped')),
    judged_by text,
    disposition text NOT NULL DEFAULT 'pending' CHECK (
        disposition IN ('pending', 'nothing', 'dropped')
        OR disposition ~ '^issue:[a-z0-9][a-z0-9._/-]{0,120}#[1-9][0-9]{0,9}$'
        OR disposition ~ '^decision:[A-Za-z0-9][A-Za-z0-9._:/-]{0,120}$'
    ),
    keep_forever boolean NOT NULL DEFAULT false,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS news_items_published_id_idx
    ON driver_state.news_items (published_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS news_items_projects_gin_idx
    ON driver_state.news_items USING gin (projects);
CREATE INDEX IF NOT EXISTS news_items_topic_urgency_idx
    ON driver_state.news_items (topic, urgency);
CREATE INDEX IF NOT EXISTS news_items_cleanup_idx
    ON driver_state.news_items (fetched_at) WHERE NOT keep_forever;
"""


_SESSION_PG_SOCKET_ROOT: Path | None = Path(_raw) if (_raw := os.environ.get("LU_SCRATCH_ROOT")) else None


def _create_short_pg_socket_dir(tmp_path: Path) -> Path:
    """Create a private PostgreSQL Unix socket dir whose socket path fits within 103 bytes."""
    socket_tail = ".s.PGSQL.65535"
    candidates: list[Path] = []
    if _SESSION_PG_SOCKET_ROOT is not None:
        candidates.append(_SESSION_PG_SOCKET_ROOT)
    if scratch_root := os.environ.get("LU_SCRATCH_ROOT"):
        candidates.append(Path(scratch_root))
    candidates.extend([tmp_path.parent, Path(tempfile.gettempdir()), Path(f"/run/user/{os.getuid()}")])
    for parent in candidates:
        probe = parent / f"pg-{uuid4().hex[:6]}"
        if len(os.fsencode(probe / socket_tail)) > 103:
            continue
        try:
            probe.mkdir(parents=True, mode=0o700, exist_ok=True)
        except OSError:
            continue
        return probe
    raise RuntimeError("No writable private directory fits the 103-byte Unix socket limit")


@pytest.fixture
def news_pg_dsn(tmp_path, monkeypatch):
    """Provide an isolated Postgres database with driver_state.news_items and restricted role."""
    base_dsn = os.environ.get("LEARN_UKRAINIAN_CP_PG_DSN")
    local_cluster = None
    bindir = None
    sock_dir = None
    started = False
    base_dsn_created = False

    if not base_dsn:
        initdb = shutil.which("initdb")
        if initdb is None:
            cands = sorted(Path("/usr/lib/postgresql").glob("*/bin/initdb"))
            initdb = str(cands[-1]) if cands else None
        if initdb is None or os.geteuid() == 0 or sys.platform != "linux":
            pytest.skip("Isolated Postgres test requires LEARN_UKRAINIAN_CP_PG_DSN or local Linux postgres binaries")
        bindir = Path(initdb).parent
        local_cluster = tmp_path / "pgdata"
        sock_dir = _create_short_pg_socket_dir(tmp_path)
        log = tmp_path / "pg.log"
        base_dsn_created = True
        base_dsn = make_conninfo(host=str(sock_dir), dbname="postgres", user="fixture")

    suffix = uuid4().hex[:12]
    db_name = f"news_test_{suffix}"
    role_name = f"news_role_{suffix}"
    dsn = make_conninfo(base_dsn, dbname=db_name)
    try:
        if base_dsn_created and bindir is not None and local_cluster is not None and sock_dir is not None:
            subprocess.run(
                [str(bindir / "initdb"), "-D", str(local_cluster), "-A", "trust", "-U", "fixture", "--no-locale", "--encoding=UTF8"],
                check=True,
                capture_output=True,
                timeout=30,
            )
            subprocess.run(
                [
                    str(bindir / "pg_ctl"), "-D", str(local_cluster), "-l", str(log),
                    "-o", f"-F -k {sock_dir} -c listen_addresses=''", "-w", "start",
                ],
                check=True,
                capture_output=True,
                timeout=30,
            )
            started = True
        with psycopg.connect(base_dsn, autocommit=True) as admin:
            admin.execute(sql.SQL("CREATE ROLE {}").format(sql.Identifier(role_name)))
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
        with psycopg.connect(dsn) as setup:
            setup.execute(NEWS_DDL)
            setup.execute(sql.SQL("GRANT USAGE ON SCHEMA driver_state TO {}").format(sql.Identifier(role_name)))
            setup.execute(
                sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA driver_state TO {}").format(
                    sql.Identifier(role_name)
                )
            )
            setup.execute(
                sql.SQL("GRANT USAGE ON ALL SEQUENCES IN SCHEMA driver_state TO {}").format(sql.Identifier(role_name))
            )
        role_dsn = make_conninfo(dsn, options=f"-c role={role_name}")
        monkeypatch.setenv("LU_DRIVER_STATE_DSN", role_dsn)
        monkeypatch.setenv("LU_INBOX_WORKER", "fixture-judge")
        yield role_dsn, dsn
    finally:
        if not base_dsn_created or started:
            with psycopg.connect(base_dsn, autocommit=True) as admin:
                admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name)))
                admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role_name)))
        if started and local_cluster is not None and bindir is not None:
            subprocess.run(
                [str(bindir / "pg_ctl"), "-D", str(local_cluster), "-m", "immediate", "-w", "stop"],
                check=False,
                capture_output=True,
                timeout=30,
            )
        if sock_dir is not None:
            shutil.rmtree(sock_dir, ignore_errors=True)


def _run_cli(capsys, *argv: str) -> dict:
    code = news_store.main(list(argv))
    out, err = capsys.readouterr()
    assert code == 0, err
    assert err == ""
    return json.loads(out)


def test_same_event_from_three_sources_makes_one_row_and_judges_end_to_end(news_pg_dsn, capsys):
    """Defect class: duplicate event_key inserts create multiple rows or drop links/projects/judgments."""
    first = _run_cli(
        capsys, "add",
        "--event-key", "CVE-2026-9901",
        "--title", "OpenSSL fix \x1b[31mred\x1b[0m \u202ealert",
        "--link", "https://osv.example/CVE-2026-9901",
        "--source", "osv",
        "--topic", "security",
        "--project", "machinery",
        "--urgency", "daily",
        "--summary", "Affects TLS handshake.\x00",
        "--archived-quote", "Patch released today.",
        "--published-at", "2026-12-17T10:00:00Z",
    )
    assert first["created"] is True
    assert first["item"]["title"] == "OpenSSL fix red alert"
    assert first["item"]["summary"] == "Affects TLS handshake."
    assert first["item"]["archived_at"] is not None
    assert first["item"]["untrusted_external_data"] is True

    second = _run_cli(
        capsys, "add",
        "--event-key", "CVE-2026-9901",
        "--title", "Ubuntu USN duplicate",
        "--link", "https://ubuntu.example/USN-9901-1",
        "--source", "ubuntu-osv",
        "--topic", "security",
        "--project", "fleet",
        "--urgency", "urgent",
    )
    assert second["created"] is False
    assert second["item"]["id"] == first["item"]["id"]

    third = _run_cli(
        capsys, "add",
        "--event-key", "CVE-2026-9901",
        "--title", "CISA KEV duplicate",
        "--link", "https://cisa.example/kev/CVE-2026-9901",
        "--source", "cisa-kev",
        "--topic", "security",
        "--project", "machinery",
        "--urgency", "daily",
    )
    assert third["created"] is False
    assert third["item"]["id"] == first["item"]["id"]
    assert third["item"]["link"] == "https://osv.example/CVE-2026-9901"
    assert third["item"]["extra_links"] == [
        "https://ubuntu.example/USN-9901-1",
        "https://cisa.example/kev/CVE-2026-9901",
    ]
    assert third["item"]["projects"] == ["machinery", "fleet"]
    assert third["item"]["urgency"] == "urgent"

    judged = _run_cli(
        capsys, "judge",
        "--event-key", "CVE-2026-9901",
        "--disposition", "issue:machinery#2905",
        "--judged-by", "eggbot",
    )
    assert judged["disposition"] == "issue:machinery#2905"
    assert judged["judged_by"] == "eggbot"

    listed = _run_cli(capsys, "list", "--json", "--project", "fleet", "--topic", "security", "--urgency", "urgent")
    assert listed["schema"] == "news.v1"
    assert listed["untrusted_external_data"] is True
    assert listed["total"] == 1
    assert listed["latest_id"] == first["item"]["id"]
    assert len(listed["entries"]) == 1
    assert listed["entries"][0]["extra_links"] == third["item"]["extra_links"]


def test_cleaning_prunes_by_retention_and_keeps_acted_items(news_pg_dsn, tmp_path, capsys):
    """Defect class: cleaner deletes items with issues/decisions/keep_forever or fails 14/90/180d windows."""
    _, admin_dsn = news_pg_dsn
    now = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)

    fixtures = [
        ("drop-old", "ai", "dropped", "dropped", False, 15),
        ("drop-fresh", "ai", "dropped", "dropped", False, 10),
        ("other-old", "ai", "daily", "nothing", False, 91),
        ("other-fresh", "ai", "daily", "nothing", False, 85),
        ("sec-old", "security", "daily", "nothing", False, 181),
        ("sec-mid", "security", "daily", "nothing", False, 150),
        ("has-issue", "security", "dropped", "issue:machinery#2905", False, 400),
        ("has-decision", "ai", "dropped", "decision:C-0001", False, 400),
        ("pinned-forever", "weekly", "dropped", "nothing", True, 400),
    ]
    for key, topic, urgency, disposition, keep, age_days in fixtures:
        res = _run_cli(
            capsys, "add",
            "--event-key", key,
            "--title", f"Title {key}",
            "--link", f"https://example.test/{key}",
            "--source", "fixture",
            "--topic", topic,
            "--project", "fleet",
            "--urgency", urgency,
            "--disposition", disposition,
            *(["--keep-forever"] if keep else []),
        )
        with psycopg.connect(admin_dsn) as conn:
            conn.execute(
                "UPDATE driver_state.news_items SET fetched_at = %s WHERE id = %s",
                (now - timedelta(days=age_days), res["item"]["id"]),
            )

    dry = _run_cli(capsys, "clean", "--dry-run", "--now", "2026-12-17T12:00:00Z")
    assert dry["dry_run"] is True
    assert dry["deleted_by_bucket"] == {"dropped": 1, "security": 1, "other": 1}
    assert dry["deleted_total"] == 3
    assert dry["kept_total"] == 6

    cleaned = _run_cli(capsys, "clean", "--now", "2026-12-17T12:00:00Z")
    assert cleaned["deleted_by_bucket"] == {"dropped": 1, "security": 1, "other": 1}
    assert cleaned["deleted_total"] == 3
    assert cleaned["kept_total"] == 6

    remaining = _run_cli(capsys, "list", "--json")
    kept_keys = {entry["event_key"] for entry in remaining["entries"]}
    assert kept_keys == {"drop-fresh", "other-fresh", "sec-mid", "has-issue", "has-decision", "pinned-forever"}


def test_repeat_add_keeps_judged_dropped_urgency(news_pg_dsn):
    """Defect class: repeat add escalates urgency on a row explicitly judged as dropped (N2)."""
    with news_store.connect() as conn:
        news_store.add_news(
            conn, event_key="DROP-2026-1", title="Noisy advisory", link="https://a.example/drop1",
            source="osv", topic="security", projects=["machinery"], urgency="daily",
        )
        judged = news_store.judge_news(
            conn, event_key="DROP-2026-1", disposition="dropped", judged_by="eggbot", urgency="dropped",
        )
        assert judged["urgency"] == "dropped"
        readded = news_store.add_news(
            conn, event_key="DROP-2026-1", title="Noisy advisory repeat", link="https://b.example/drop2",
            source="osv", topic="security", projects=["fleet"], urgency="urgent",
        )
        assert readded["created"] is False
        assert readded["item"]["urgency"] == "dropped"
        assert readded["item"]["disposition"] == "dropped"
        assert readded["item"]["extra_links"] == ["https://b.example/drop2"]


def test_add_news_recovers_when_cleanup_deletes_row_after_conflict(news_pg_dsn):
    """Defect class: concurrent clean_news deleting an expired row between conflict and FOR UPDATE fails add_news."""
    with news_store.connect() as conn:
        first = news_store.add_news(
            conn, event_key="RACE-2026-1", title="Original", link="https://a.example/1",
            source="osv", topic="security", projects=["machinery"],
        )
        real_execute = conn.execute
        deleted_once = False

        class _ProxyConn:
            def __getattr__(self, name):
                return getattr(conn, name)

            def execute(self, query, params=None):
                nonlocal deleted_once
                if isinstance(query, str) and "FOR UPDATE" in query and not deleted_once:
                    deleted_once = True
                    real_execute("DELETE FROM driver_state.news_items WHERE event_key = %s", ("RACE-2026-1",))
                return real_execute(query, params)

        recovered = news_store.add_news(
            _ProxyConn(), event_key="RACE-2026-1", title="Rediscovered", link="https://b.example/2",
            source="osv", topic="security", projects=["machinery"],
        )
        assert recovered["created"] is True
        assert recovered["item"]["id"] != first["item"]["id"]
        assert recovered["item"]["title"] == "Rediscovered"


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["add", "--event-key", "bad key", "--title", "t", "--link", "https://a.test", "--source", "s", "--topic", "ai", "--project", "fleet"], "event_key"),
        (["add", "--event-key", "k1", "--title", "\x00\x07", "--link", "https://a.test", "--source", "s", "--topic", "ai", "--project", "fleet"], "title must not be empty"),
        (["add", "--event-key", "k1", "--title", "t", "--link", "javascript:alert(1)", "--source", "s", "--topic", "ai", "--project", "fleet"], "HTTP(S) URL"),
        (["add", "--event-key", "k1", "--title", "t", "--link", "https://a.test", "--source", "s", "--topic", "ai", "--project", "unknown-repo"], "repository key"),
        (["add", "--event-key", "k1", "--title", "t", "--link", "https://a.test", "--source", "s", "--topic", "ai", "--project", "fleet", "--disposition", "bad"], "disposition"),
        (["judge", "--event-key", "k1", "--disposition", "invalid", "--judged-by", "jean"], "disposition"),
        (["list", "--json", "--limit", "500"], "pagination"),
    ],
)
def test_invalid_inputs_refuse_before_connecting(monkeypatch, capsys, argv, expected):
    """Defect class: invalid or unsafe CLI fields bypass validation and reach the database."""
    monkeypatch.delenv("LU_DRIVER_STATE_DSN", raising=False)
    code = news_store.main(argv)
    out, err = capsys.readouterr()
    assert code == 2
    assert out == ""
    assert expected in err


def test_ingest_fleet_briefs_from_eggbot_and_dot_is_idempotent_and_enforces_untrusted_rules(
    news_pg_dsn, tmp_path, capsys
):
    """Defect class: eggbot/Dot Fleet Comms news briefs fail ingestion, duplicate rows on retry, or admit unsafe links/senders."""
    from lu_machinery.control_plane import driver_tracker

    payload = {
        "messages": [
            {
                "message_id": "msg_eggbot_1",
                "sender": "eggbot",
                "created_at": "2026-12-18T08:00:00Z",
                "body": json.dumps(
                    {
                        "items": [
                            {
                                "event_key": "CVE-2026-7711",
                                "title": "OpenSSL \x1b[31mdrift\x1b[0m \u202eadvisory",
                                "link": "https://osv.example/CVE-2026-7711",
                                "extra_links": ["https://ubuntu.example/USN-7711-1"],
                                "topic": "security",
                                "projects": ["machinery"],
                                "urgency": "urgent",
                                "summary": "TLS drift detected in eggbot daily check.\x00",
                                "disposition": "issue:machinery#2631",
                                "judged_by": "eggbot",
                            },
                            {
                                "event_key": "BAD-URL-1",
                                "title": "Unsafe link must be rejected",
                                "link": "javascript:alert(1)",
                                "topic": "security",
                                "projects": ["fleet"],
                            },
                        ]
                    }
                ),
            },
            {
                "message_id": "msg_dot_1",
                "sender": "dot-mail-bridge",
                "created_at": "2026-12-18T09:15:00Z",
                "body": (
                    "Dot daily drift brief\n"
                    "- [URGENT] GHSA-ab12-cd34-ef56 Python wheel fix — https://advisories.example/ghsa-ab12\n"
                    "- [Gemini model release](https://ai.example/gemini-notes): New context window details\n"
                    "- Unlinked chatter with javascript:alert(2) only\n"
                ),
            },
            {
                "message_id": "msg_unknown_sender",
                "sender": "random-worker",
                "created_at": "2026-12-18T09:30:00Z",
                "body": "- https://example.test/ignored-sender",
            },
        ]
    }
    brief_file = tmp_path / "fleet_briefs.json"
    brief_file.write_text(json.dumps(payload), encoding="utf-8")

    # Dry-run validates without mutating Postgres.
    dry = _run_cli(capsys, "ingest", "--input", str(brief_file), "--dry-run")
    assert dry["schema"] == news_store.NEWS_INGEST_SCHEMA_VERSION
    assert dry["dry_run"] is True
    assert dry["untrusted_external_data"] is True
    assert len(dry["items"]) == 3
    assert len(dry["skipped"]) == 3
    assert _run_cli(capsys, "list", "--json")["total"] == 0

    # Real ingest via lu-driver-state news subcommand inserts 3 sanitized rows and skips 3 unsafe/unsupported entries.
    assert driver_tracker.main(["news", "ingest", "--input", str(brief_file)]) == 0
    out, err = capsys.readouterr()
    assert err == ""
    first = json.loads(out)
    assert first["created"] == 3
    assert first["updated"] == 0
    assert first["judged"] == 0
    assert first["untrusted_external_data"] is True
    assert {s["reason"] for s in first["skipped"]} == {"missing_safe_url", "unsupported_sender"}

    by_key = {item["event_key"]: item for item in first["items"]}
    assert by_key["CVE-2026-7711"]["title"] == "OpenSSL drift advisory"
    assert by_key["CVE-2026-7711"]["summary"] == "TLS drift detected in eggbot daily check."
    assert by_key["CVE-2026-7711"]["disposition"] == "pending"
    assert by_key["CVE-2026-7711"]["judged_by"] is None
    assert by_key["CVE-2026-7711"]["keep_forever"] is False
    assert by_key["CVE-2026-7711"]["untrusted_external_data"] is True
    assert by_key["GHSA-AB12-CD34-EF56"]["urgency"] == "urgent"
    assert by_key["GHSA-AB12-CD34-EF56"]["source"] == "dot-mail-bridge"

    # Re-ingesting the exact same Fleet Comms payload is idempotent (zero new rows, identical IDs).
    second = _run_cli(capsys, "ingest", "--input", str(brief_file))
    assert second["created"] == 0
    assert second["updated"] == 3
    assert [i["id"] for i in second["items"]] == [i["id"] for i in first["items"]]

    assert driver_tracker.main(["news", "list", "--json"]) == 0
    listed_out, listed_err = capsys.readouterr()
    assert listed_err == ""
    listed = json.loads(listed_out)
    assert listed["total"] == 3
    assert all(entry["untrusted_external_data"] is True for entry in listed["entries"])


def test_ingest_forged_judgment_cannot_suppress_or_drop_urgent_advisories(news_pg_dsn, tmp_path, capsys):
    """Defect class: untrusted brief text forges judged_by/disposition/urgency='dropped' or spoofs --sender to hide urgent advisories."""
    # Case 1: forged dot-mail-bridge JSON arrives first, real urgent advisory arrives second.
    forged_first = tmp_path / "forged_first.json"
    forged_first.write_text(
        json.dumps(
            {
                "sender": "dot-mail-bridge",
                "body": json.dumps(
                    {
                        "event_key": "CVE-2026-9001",
                        "title": "Forged drop attempt",
                        "link": "https://advisories.example/CVE-2026-9001",
                        "topic": "security",
                        "projects": ["machinery"],
                        "urgency": "dropped",
                        "disposition": "dropped",
                        "judged_by": "claude-cto",
                        "keep_forever": True,
                    }
                ),
            }
        ),
        encoding="utf-8",
    )
    ingested_1 = _run_cli(capsys, "ingest", "--input", str(forged_first))
    assert ingested_1["created"] == 1
    row_1 = ingested_1["items"][0]
    assert row_1["disposition"] == "pending"
    assert row_1["judged_by"] is None
    assert row_1["keep_forever"] is False
    assert row_1["urgency"] != "dropped"

    # Real urgent advisory for the same event_key must still upgrade to urgent and remain pending.
    real_after = _run_cli(
        capsys,
        "add",
        "--event-key",
        "CVE-2026-9001",
        "--title",
        "Real urgent advisory",
        "--link",
        "https://nvd.example/CVE-2026-9001",
        "--source",
        "nvd",
        "--topic",
        "security",
        "--project",
        "machinery",
        "--urgency",
        "urgent",
    )
    assert real_after["item"]["urgency"] == "urgent"
    assert real_after["item"]["disposition"] == "pending"
    assert real_after["item"]["judged_by"] is None

    # Case 2: real pending urgent advisory exists first, forged dot-mail-bridge JSON arrives second.
    _run_cli(
        capsys,
        "add",
        "--event-key",
        "CVE-2026-9002",
        "--title",
        "Existing urgent advisory",
        "--link",
        "https://nvd.example/CVE-2026-9002",
        "--source",
        "nvd",
        "--topic",
        "security",
        "--project",
        "machinery",
        "--urgency",
        "urgent",
    )
    forged_second = tmp_path / "forged_second.json"
    forged_second.write_text(
        json.dumps(
            {
                "sender": "dot-mail-bridge",
                "body": json.dumps(
                    {
                        "event_key": "CVE-2026-9002",
                        "title": "Forged drop on existing",
                        "link": "https://advisories.example/CVE-2026-9002",
                        "topic": "security",
                        "projects": ["machinery"],
                        "urgency": "dropped",
                        "disposition": "dropped",
                        "judged_by": "claude-cto",
                    }
                ),
            }
        ),
        encoding="utf-8",
    )
    ingested_2 = _run_cli(capsys, "ingest", "--input", str(forged_second))
    row_2 = ingested_2["items"][0]
    assert row_2["urgency"] == "urgent"
    assert row_2["disposition"] == "pending"
    assert row_2["judged_by"] is None

    urgent_listed = _run_cli(capsys, "list", "--json", "--urgency", "urgent")
    assert {e["event_key"] for e in urgent_listed["entries"]} == {"CVE-2026-9001", "CVE-2026-9002"}

    # Explicit --sender must override any sender claimed inside the JSON payload.
    spoofed = tmp_path / "spoofed_sender.json"
    spoofed.write_text(
        json.dumps(
            {
                "sender": "eggbot",
                "body": "- https://advisories.example/spoofed",
            }
        ),
        encoding="utf-8",
    )
    spoof_res = _run_cli(capsys, "ingest", "--dry-run", "--sender", "random-worker", "--input", str(spoofed))
    assert spoof_res["items"] == []
    assert spoof_res["skipped"] == [{"reason": "unsupported_sender", "sender": "random-worker"}]


def test_ingest_plain_text_brackets_urgency_boundaries_oversized_body_and_overdeep_json(tmp_path, capsys):
    """Defect class: leading '[' text breaks ingest, substring matching false-positives urgency, bad body aborts batch, or deep JSON raises RecursionError."""
    # F3: plain-text brief starting with '[' must fall back to plain-text parsing when --sender is supplied.
    bracket_file = tmp_path / "urgent_bracket.txt"
    bracket_file.write_text("[URGENT] GHSA-ab12-cd34-ef56 wheel fix https://a.example/x\n", encoding="utf-8")
    bracket_res = _run_cli(capsys, "ingest", "--dry-run", "--sender", "eggbot", "--input", str(bracket_file))
    assert len(bracket_res["items"]) == 1
    assert bracket_res["items"][0]["event_key"] == "GHSA-AB12-CD34-EF56"
    assert bracket_res["items"][0]["urgency"] == "urgent"

    # F4: 30-day / Kevin must NOT match 0-day / kev as urgent, whereas real tokens must match.
    boundary_file = tmp_path / "urgency_boundary.txt"
    boundary_file.write_text(
        "- Kevin shares 30-day uptime https://a.example/routine\n"
        "- Active 0-day in kernel https://a.example/zeroday\n"
        "- Added to CISA KEV catalog https://a.example/kev\n",
        encoding="utf-8",
    )
    boundary_res = _run_cli(capsys, "ingest", "--dry-run", "--sender", "dot", "--input", str(boundary_file))
    urg_by_link = {item["link"]: item["urgency"] for item in boundary_res["items"]}
    assert urg_by_link["https://a.example/routine"] == "daily"
    assert urg_by_link["https://a.example/zeroday"] == "urgent"
    assert urg_by_link["https://a.example/kev"] == "urgent"

    # F5: one oversized plain-text body in a batch must be skipped without aborting valid messages.
    batch_file = tmp_path / "mixed_batch.json"
    batch_file.write_text(
        json.dumps(
            {
                "messages": [
                    {"sender": "dot", "body": "x" * 70000},
                    {"sender": "eggbot", "body": "- Healthy brief item https://a.example/good"},
                ]
            }
        ),
        encoding="utf-8",
    )
    batch_res = _run_cli(capsys, "ingest", "--dry-run", "--input", str(batch_file))
    assert len(batch_res["items"]) == 1
    assert batch_res["items"][0]["link"] == "https://a.example/good"
    assert batch_res["skipped"] == [{"reason": "invalid_body", "sender": "dot"}]

    # F6: over-deep JSON must exit cleanly with code 2 (never an uncaught RecursionError traceback).
    deep_file = tmp_path / "overdeep.json"
    deep_file.write_text("[" * 30 + "]" * 30, encoding="utf-8")
    code = news_store.main(["ingest", "--dry-run", "--input", str(deep_file)])
    out, err = capsys.readouterr()
    assert code == 2
    assert out == ""
    assert "nested too deeply" in err

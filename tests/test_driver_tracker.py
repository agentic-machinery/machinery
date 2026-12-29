"""Public CLI behavior against synthetic tables and task records."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from lu_machinery.control_plane import driver_tracker as tracker

_SCHEMA = Path(__file__).parent / "fixtures" / "driver_tracker" / "schema.sql"


@pytest.fixture
def tracker_db(monkeypatch, tmp_path):
    base_dsn = os.environ.get("LEARN_UKRAINIAN_CP_PG_DSN")
    if not base_dsn:
        pytest.skip("LEARN_UKRAINIAN_CP_PG_DSN unset/empty")
    suffix = uuid4().hex
    database_name = f"tracker_test_{suffix}"
    database = sql.Identifier(database_name)
    role_name = f"tracker_role_{suffix}"
    role = sql.Identifier(role_name)
    dsn = make_conninfo(base_dsn, dbname=database_name)
    with psycopg.connect(base_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE ROLE {}").format(role))
        try:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(database))
            try:
                with psycopg.connect(dsn) as setup:
                    setup.execute(_SCHEMA.read_text(encoding="utf-8"))
                    setup.execute(sql.SQL("GRANT USAGE ON SCHEMA driver_state TO {}").format(role))
                    setup.execute(
                        sql.SQL("GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA driver_state TO {}").format(role)
                    )
                    setup.execute(sql.SQL("GRANT USAGE ON ALL SEQUENCES IN SCHEMA driver_state TO {}").format(role))
                monkeypatch.setenv("LU_DRIVER_STATE_DSN", make_conninfo(dsn, options=f"-c role={role_name}"))
                monkeypatch.setenv("LU_INBOX_WORKER", "fixture-seat")
                monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
                yield
            finally:
                admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(database))
        finally:
            admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(role))


@pytest.mark.postgres
def test_cli_filters_and_retains_history(tracker_db, capsys):
    """Catch duplicate links, lost note/evidence rows and dropped status filters."""

    def run(*args):
        assert tracker.main(list(args)) == 0
        output = capsys.readouterr()
        assert not output.err
        return output.out

    assert (
        run(
            "add",
            "--lane",
            "sample",
            "--kind",
            "commitment",
            "--owner",
            "fixture-seat",
            "--statement",
            "Record the result",
            "--done-when",
            "Evidence exists",
            "--alias",
            "example-item",
        )
        == "C-0001\n"
    )
    run("link", "example-item", "task", "sample-task")
    run("link", "example-item", "task", "sample-task")
    run("note", "example-item", "Progress recorded")
    run("evidence", "example-item", "--claim", "Passed", "--command", "example", "--excerpt", "ok")
    run("status", "example-item", "done", "--reason", "Evidence recorded")
    assert json.loads(run("list", "--lane", "sample", "--json")) == []
    selected = json.loads(run("list", "--lane", "sample", "--status", "done", "--json"))
    assert [row["id"] for row in selected] == ["C-0001"]
    item = json.loads(run("show", "example-item"))
    assert [link["ref"] for link in item["link"]] == ["sample-task"]
    assert [entry["claim"] for entry in item["evidence"]] == ["Passed"]
    assert [event["what"] for event in item["event"]] == ["link", "note", "evidence", "status"]
    assert json.loads(run("check", "--lane", "sample", "--json")) == []
    assert "Generated from Postgres" in run("render", "--lane", "sample")


def test_check_flags_cover_grace_and_terminal_states():
    """Catch flags incorrectly suppressed for stale or overdue active items."""
    now = datetime(2026, 10, 21, tzinfo=UTC)
    row = {
        "status": "open",
        "kind": "next_action",
        "owner": None,
        "created_utc": now - timedelta(hours=13),
        "target_utc": now - timedelta(hours=1),
    }
    assert tracker.flags_for(row, None, 0, now) == ["UNOWNED", "STALE", "OVERDUE"]
    assert tracker.flags_for({**row, "status": "done"}, None, 0, now) == ["DONE_WITHOUT_EVIDENCE"]
    assert tracker.flags_for({**row, "status": "done"}, None, 1, now) == []
    assert tracker.flags_for({**row, "status": "dropped"}, None, 0, now) == []
    assert tracker.flags_for({**row, "owner": " \t"}, now, 0, now) == ["UNOWNED", "OVERDUE"]
    assert tracker.flags_for({**row, "created_utc": now, "target_utc": None}, None, 0, now) == []


def test_owned_item_without_link_is_not_unowned():
    """Catch the UNOWNED check ignoring the stored owner."""
    now = datetime(2026, 12, 4, tzinfo=UTC)
    row = {
        "status": "open",
        "kind": "next_action",
        "created_utc": now - timedelta(hours=3),
        "target_utc": None,
        "owner": "fixture-seat",
    }
    assert tracker.flags_for(row, None, 0, now) == []


def test_record_kinds_never_stale():
    """Catch record kinds flagged as stale solely because of age."""
    now = datetime(2026, 12, 4, tzinfo=UTC)
    row = {
        "status": "open",
        "created_utc": now - timedelta(hours=13),
        "target_utc": None,
        "owner": "fixture-seat",
    }
    for kind in ("operator_order", "standing_order", "decision", "commitment", "handoff_note", "owner_wait"):
        assert tracker.flags_for({**row, "kind": kind}, None, 0, now) == [], kind
    for kind in ("inflight", "next_action", "blocker", "goal"):
        assert tracker.flags_for({**row, "kind": kind}, None, 0, now) == ["STALE"], kind


def test_inflight_add_requires_task_id(monkeypatch, capsys):
    """Catch creation of an inflight item that check can never settle."""
    connection = MagicMock()
    conn = connection.__enter__.return_value
    conn.execute.return_value.fetchone.return_value = {"id": "C-0001"}
    monkeypatch.setattr(tracker, "connect", lambda: connection)
    args = [
        "add",
        "--lane",
        "cto",
        "--kind",
        "inflight",
        "--statement",
        "Track the dispatch",
        "--done-when",
        "The task settles",
    ]
    assert tracker.main([*args, "--owner", "fixture-seat"]) == 2
    assert "--kind inflight requires --task-id" in capsys.readouterr().err
    assert tracker.main([*args, "--owner", "  ", "--task-id", "fixture-task"]) == 2
    assert "--owner must not be blank" in capsys.readouterr().err
    assert tracker.main([*args, "--owner", "fixture-seat", "--task-id", "fixture-task"]) == 0
    assert capsys.readouterr().out == "C-0001\n"
    conn.execute.assert_any_call(
        "INSERT INTO driver_state.link (item_id,kind,ref) VALUES (%s,'task',%s)",
        ("C-0001", "fixture-task"),
    )


def test_public_help_and_explicit_tasks_dir(monkeypatch, tmp_path, capsys):
    """Catch a private default for task files or a leaked importer command."""
    monkeypatch.delenv("LU_TASKS_DIR", raising=False)
    assert tracker.main(["check"]) == 2
    assert "DRIVER_STATE_TASKS_DIR_UNSET" in capsys.readouterr().err
    for verb in ("add", "link", "evidence", "status", "note", "list", "show", "check", "render"):
        with pytest.raises(SystemExit) as exited:
            tracker.main([verb, "--help"])
        assert exited.value.code == 0
        output = capsys.readouterr().out
        assert "lu_machinery.control_plane.driver_tracker" in output
        assert all(label in output for label in ("Example:", "Outputs:", "Exit codes:"))
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "env"))
    assert tracker.parser().parse_args(["check"]).tasks_dir == tmp_path / "env"
    assert tracker.parser().parse_args(["check", "--tasks-dir", str(tmp_path)]).tasks_dir == tmp_path
    for verb in ("import-sqlite", "import-yaml"):
        with pytest.raises(SystemExit) as exited:
            tracker.main([verb])
        assert exited.value.code == 2


def test_empty_tasks_dir_cannot_select_current_directory(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(tracker, "connect", lambda: pytest.fail("empty task directory reached the database"))
    monkeypatch.setenv("LU_TASKS_DIR", "")
    assert tracker.main(["check"]) == 2
    assert "DRIVER_STATE_TASKS_DIR_UNSET" in capsys.readouterr().err

    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    with pytest.raises(SystemExit) as exited:
        tracker.main(["check", "--tasks-dir", ""])
    assert exited.value.code == 2
    assert "DRIVER_STATE_TASKS_DIR_UNSET" in capsys.readouterr().err
    assert tracker.parser().parse_args(["check", "--tasks-dir", "."]).tasks_dir == Path(".")


def test_timestamp_rejects_ambiguous_dates_and_missing_timezone():
    """Catch guessing an instant from an incomplete date."""
    assert tracker.timestamp("2026-10-21T22:00Z").tzinfo == UTC
    for value in ("2026-10-21", "2026-10-21T22:3xZ", "every reset"):
        with pytest.raises(ValueError):
            tracker.timestamp(value)


def test_render_unicode_cannot_exceed_pin_byte_budget():
    row = {
        "id": "C-0001",
        "alias": None,
        "status": "open",
        "owner": "driver",
        "target_utc": None,
        "statement": "x",
        "done_when": "proof",
        "kind": "goal",
    }
    assert "## goal" in tracker.render([row], "sample", all_items=True)
    result = tracker.render([{**row, "statement": "ї" * 3000}] * 100, "sample", all_items=True)
    assert len(result.encode()) <= 40_000
    assert "Omitted items by kind: goal=" in result


def test_cto_startup_check_counts_stale_history_without_echoing_rows(tmp_path, monkeypatch, capsys):
    """Catch the startup check growing by one line per stale or closed historical item."""
    overdue = {"id": "C-0001", "lane": "cto", "owner": "cto", "flag": "OVERDUE"}
    unowned = {"id": "C-0002", "lane": "cto", "owner": None, "flag": "UNOWNED"}
    history = [
        {"id": f"C-{n:04d}", "lane": "cto", "owner": "cto", "flag": "STALE" if n % 2 else "DONE_WITHOUT_EVIDENCE"}
        for n in range(3, 403)
    ]
    flags = [overdue, *history, unowned]
    monkeypatch.setattr(tracker, "connect", MagicMock())
    monkeypatch.setattr(tracker, "settle_inflight", lambda *_: None)
    monkeypatch.setattr(tracker, "check", lambda _, lane: flags)
    command = ["check", "--lane", "cto", "--tasks-dir", str(tmp_path)]

    assert tracker.main(command) == 3
    output = capsys.readouterr().out
    assert len(output.splitlines()) <= 4
    counts = {"DONE_WITHOUT_EVIDENCE": 200, "STALE": 200, "OVERDUE": 1, "UNOWNED": 1}
    assert all(f"{flag}={count}" in output for flag, count in counts.items())
    assert "C-0001 cto cto OVERDUE" in output and "C-0002 cto - UNOWNED" in output
    assert tracker.main([*command, "--all"]) == 3
    assert len(capsys.readouterr().out.splitlines()) == len(flags)
    assert tracker.main([*command, "--json"]) == 3
    assert json.loads(capsys.readouterr().out) == flags


def test_cto_startup_render_preserves_current_state_without_order_history():
    """A growing order backlog should cost IDs, with old notes and closed orders omitted."""
    now = datetime(2026, 12, 12, tzinfo=UTC)
    template = {
        "alias": None,
        "status": "open",
        "owner": "cto",
        "target_utc": None,
        "done_when": "proof",
        "created_utc": now,
    }
    rows = [
        {**template, "id": f"C-{n:04d}", "kind": kind, "statement": statement}
        for n, (kind, statement) in enumerate(
            [
                ("handoff_note", "Handoff body"),
                ("owner_wait", "Blocking decision"),
                ("inflight", "Task details"),
                ("blocker", "Blocker details"),
                ("goal", "Program goal"),
                ("standing_order", "Standing direction"),
            ]
            + [("operator_order", "Order details " + "ї" * 150)] * 300,
            start=1,
        )
    ]
    closed = {**rows[-1], "id": "C-0900", "status": "done"}
    old_note = {**rows[0], "id": "C-0901", "created_utc": now - timedelta(days=1)}
    answers = [{"id": "C-0902", "lane": "infra", "statement": "Prior ask", "utc": now, "answer": "Go"}]
    startup = tracker.render([*rows, closed, old_note], "cto", owner_answers=answers)

    assert startup == tracker.render(rows, "cto", owner_answers=answers)
    assert len(startup.encode()) < 4_000
    assert "Handoff body" in startup and "Blocking decision" in startup
    assert "C-0902" in startup and "Go" in startup
    assert {row["id"] for row in rows} <= set(startup.replace(":", " ").split())
    assert "Order details" not in startup
    assert "Order details" in tracker.render(rows, "cto", verbose=True, owner_answers=answers)


def test_continuity_items_hidden_by_render_truncation():
    """A backlog larger than the startup byte budget must still render."""
    order = (
        "handoff_note",
        "inflight",
        "blocker",
        "goal",
        "next_action",
        "operator_order",
        "standing_order",
        "decision",
        "commitment",
    )
    rows = []
    for kind in order:
        count = {"handoff_note": 2, "operator_order": 900}.get(kind, 80)
        if kind in order[1:4]:
            count = 12
        for n in range(count):
            rows.append(
                {
                    "id": f"C-{len(rows) + 1:04d}",
                    "alias": f"{kind}-{n}",
                    "status": "open",
                    "owner": "driver",
                    "target_utc": None,
                    "statement": f"{kind}-{n} " + "ї" * 1500,
                    "done_when": f"proof-{kind}-{n}",
                    "kind": kind,
                    "created_utc": datetime(2026, 10, 24, tzinfo=UTC) + timedelta(seconds=n),
                }
            )

    startup = tracker.render(list(reversed(rows)), "sample")
    assert len((startup + "\n").encode()) <= tracker.RENDER_LIMIT
    assert rows[1]["statement"] in startup and "proof-handoff_note-1" in startup
    assert rows[0]["statement"] not in startup
    startup_order = sorted(
        (r for r in rows if r["kind"] in {"inflight", "operator_order", "standing_order"} or r is rows[0]),
        key=lambda row: (row["created_utc"], row["id"]),
        reverse=True,
    )
    entries = [line.split()[1] for line in startup.splitlines() if line.startswith("- C-")]
    assert entries == [rows[1]["id"], *(r["id"] for r in startup_order[: len(entries) - 1])]
    omitted = len(startup_order) - len(entries) + 1
    assert omitted > 0
    assert startup.splitlines()[-1] == f"{omitted} more open items omitted; use render --all"

    result = tracker.render(list(reversed(rows)), "sample", all_items=True)
    shown = {line.split()[1] for line in result.splitlines() if line.startswith("- C-")}
    assert len(result.encode()) <= 40_000
    assert "proof-handoff_note-1" in result
    assert "proof-handoff_note-0" not in result
    assert ("- C-0001 handoff_note-0 [open] owner=driver: " + ("handoff_note-0 " + "ї" * 1500)[:200] + "\n") in result
    assert all(row["id"] in shown for row in rows if row["kind"] in order[:4])
    headings = [line.removeprefix("## ") for line in result.splitlines() if line.startswith("## ")]
    assert headings == [kind for kind in order if any(r["id"] in shown for r in rows if r["kind"] == kind)]
    for kind in headings:
        expected = [row["id"] for row in reversed(rows) if row["kind"] == kind and row["id"] in shown]
        section = result.split(f"## {kind}\n", 1)[1].split("\n## ", 1)[0]
        actual = [line.split()[1] for line in section.splitlines() if line.startswith("- C-")]
        assert actual == expected
    counts = {kind: sum(row["id"] not in shown for row in rows if row["kind"] == kind) for kind in order}
    assert any(counts.values())
    expected_counts = ", ".join(f"{kind}={count}" for kind, count in counts.items() if count)
    assert f"Omitted items by kind: {expected_counts}." in result
    assert "lu-driver-state list --lane sample --json" in result
    assert "lu-driver-state show <ID>" in result


def test_actor_defaults_use_worker_then_explicit_environment_and_cli_override(monkeypatch):
    monkeypatch.setenv("LU_DRIVER_STATE_ACTOR", "configured-driver")
    monkeypatch.delenv("LU_INBOX_WORKER", raising=False)
    assert tracker.parser().parse_args(["list"]).actor == "configured-driver"
    monkeypatch.setenv("LU_INBOX_WORKER", "assigned-worker")
    assert tracker.parser().parse_args(["list"]).actor == "assigned-worker"
    assert tracker.parser().parse_args(["list", "--actor", "chosen-driver"]).actor == "chosen-driver"


def test_owner_wait_is_not_flagged_unowned_or_stale():
    """Catch the tracker flagging an ask that only the owner can answer (UNOWNED after 2 h, STALE after 12 h)."""
    now = datetime(2026, 11, 30, tzinfo=UTC)
    row = {
        "status": "open",
        "kind": "owner_wait",
        "owner": None,
        "created_utc": now - timedelta(hours=3),
        "target_utc": None,
    }
    assert tracker.flags_for(row, None, 0, now) == []
    assert tracker.flags_for({**row, "created_utc": now - timedelta(hours=13)}, None, 0, now) == []
    assert tracker.flags_for({**row, "kind": "commitment"}, None, 0, now) == ["UNOWNED"]


@pytest.mark.parametrize(
    "summary",
    [
        'Owner said "ship the release tonight"',
        "Owner said “ship it”",
        "Grant access to /home/ops/learn-ukrainian/.venv",
        "Approve the move of 10.0.0.12",
    ],
)
def test_owner_wait_summary_with_owner_words_or_host_detail_is_refused(monkeypatch, capsys, summary):
    """Catch an owner quote or a host path or address being written into the shared feed's only free text."""
    monkeypatch.setattr(tracker, "connect", lambda: pytest.fail("a refused summary reached the database"))
    with pytest.raises(SystemExit) as exited:
        tracker.main([
            "owner-wait", "add", "--lane", "infra", "--alias", "ask-1", "--subject", "queue-access",
            "--summary", summary,
        ])
    assert exited.value.code == 2
    assert "--summary" in capsys.readouterr().err


def test_owner_wait_blocks_and_lane_accept_only_safe_grammar():
    """Catch free-form blocked refs or lanes (URLs, paths, unknown repositories) that the feed could not project safely."""
    assert tracker.owner_wait_lane("curriculum-upgrade") == "curriculum-upgrade"
    for lane in ("../infra", "Infra lane", "/srv/x", ""):
        with pytest.raises(argparse.ArgumentTypeError):
            tracker.owner_wait_lane(lane)
    for ref in ("C-0001", "machinery#1753", "infra-private#4"):
        assert tracker.owner_wait_block(ref) == ref
    for ref in ("C-1", "https://example.test/x", "nope#1", "machinery#0", "machinery#12 ", "/tmp/x#1"):
        with pytest.raises(argparse.ArgumentTypeError):
            tracker.owner_wait_block(ref)


@pytest.mark.postgres
def test_owner_wait_add_is_atomic_idempotent_and_lists_every_lane(tracker_db, capsys):
    """Catch partial link writes, a repeated alias that fails or duplicates, and lanes missing from the list."""

    def run(*args, code=0):
        assert tracker.main(list(args)) == code
        return capsys.readouterr()

    def wait(lane, alias, *blocks):
        args = [
            "owner-wait", "add", "--lane", lane, "--alias", alias, "--subject", alias,
            "--summary", f"Decide {alias}",
        ]
        for ref in blocks:
            args += ["--blocks", ref]
        return args

    assert run(*wait("infra", "ask-a", "machinery#12")).out == "C-0001\n"
    # A missing blocked item refuses the whole ask: no item and no link survive.
    assert "does not exist: C-0099" in run(*wait("infra", "ask-b", "machinery#13", "C-0099"), code=2).err
    assert run(*wait("infra", "ask-a", "machinery#99")).out == "C-0001\n"
    assert run(*wait("curriculum", "ask-c", "C-0001")).out == "C-0002\n"
    listed = json.loads(run("owner-wait", "list", "--json").out)
    assert listed["schema"] == "owner_wait.v1"
    assert [(row["id"], row["lane"], row["blocks"]) for row in listed["items"]] == [
        ("C-0001", "infra", ["machinery#12"]),
        ("C-0002", "curriculum", ["C-0001"]),
    ]
    assert all(row["resolved_at"] is None for row in listed["items"])
    shown = json.loads(run("show", "ask-a").out)
    assert [(link["kind"], link["ref"]) for link in shown["link"]] == [("blocks", "machinery#12")]
    assert "create owner waits with owner-wait add" in run(
        "add", "--lane", "infra", "--kind", "owner_wait", "--owner", "x", "--statement", "s", "--done-when", "d", code=2
    ).err


@pytest.mark.postgres
def test_owner_wait_repeated_resolve_keeps_the_first_resolution(tracker_db, capsys):
    """Catch a repeated resolve that adds history, moves resolved_at, or leaves the ask in the open list."""

    def run(*args):
        assert tracker.main(list(args)) == 0
        return capsys.readouterr().out

    run(
        "owner-wait", "add", "--lane", "infra", "--alias", "ask-a", "--subject", "grant",
        "--summary", "Decide the grant",
    )
    first = json.loads(run("owner-wait", "resolve", "ask-a", "--reason", "Grant recorded"))
    again = json.loads(run("owner-wait", "resolve", "C-0001", "--reason", "Second click"))
    assert first["resolved_at"] is not None
    assert again == first
    assert json.loads(run("owner-wait", "list", "--json"))["items"] == []
    history = json.loads(run("show", "ask-a"))
    assert [row["claim"] for row in history["evidence"]] == ["The owner resolved the ask"]
    assert [event["to_value"] for event in history["event"] if event["what"] == "status"] == ["done"]


@pytest.mark.postgres
def test_owner_answer_closes_its_ask(tracker_db, capsys):
    """An answer supplies completion evidence for an open ask and appears in the handoff."""

    def run(*args, code=0):
        result = tracker.main(list(args))
        output = capsys.readouterr()
        assert result == code, output.err
        return output

    # An unkeyed ask created before this change can still be answered.
    with tracker.connect() as conn:
        tracker.context(conn, "fixture-seat")
        ask = tracker.add(
            conn, alias="ask-a", lane="curriculum-upgrade", kind="owner_wait",
            statement="Choose the release date", owner="fixture-seat", done_when="Release date chosen",
        )
    assert [row["id"] for row in json.loads(run("owner-wait", "list", "--json").out)["items"]] == [ask]
    answer = "Release on Friday"
    args = ("owner-wait", "answer", "ask-a", "--answer", answer)
    receipt = json.loads(run(*args).out)
    assert receipt["id"] == ask and receipt["resolved_at"] is not None
    assert json.loads(run(*args).out) == receipt
    assert "already recorded" in run(*args[:-1], "Release on Monday", code=2).err
    assert json.loads(run("owner-wait", "list", "--json").out)["items"] == []
    history = json.loads(run("show", ask).out)
    assert history["status"] == "done"
    assert [(row["command"], row["excerpt"]) for row in history["evidence"]] == [("owner-wait answer", answer)]
    assert [event["to_value"] for event in history["event"] if event["what"] == "owner_answer"] == [answer]
    assert [(event["what"], event["to_value"]) for event in history["event"] if event["what"] == "status"] == [
        ("status", "done"),
    ]
    handoff = run("render", "--lane", "cto").out
    assert "Owner answers" in handoff
    assert f"{ask} (curriculum-upgrade) Choose the release date" in handoff
    assert answer in handoff
    assert "cannot reopen" in run("status", ask, "open", "--reason", "Asked again", code=2).err


@pytest.mark.postgres
def test_duplicate_owner_ask_across_lanes_is_not_listed_twice(tracker_db, capsys):
    """Lane-specific aliases and wording cannot create two open rows for one subject."""

    def add(lane, alias, subject, summary, code=0):
        assert tracker.main([
            "owner-wait", "add", "--lane", lane, "--alias", alias, "--subject", subject,
            "--summary", summary, "--blocks", "machinery#12",
        ]) == code
        return capsys.readouterr()

    first = add("cto", "cto-date", "machinery#12/release-date", "Choose the release date").out.strip()
    refused = add("curriculum-upgrade", "curriculum-date", "Machinery#12/release-date", "When may we release?", code=2)
    assert first in refused.err and "already open" in refused.err
    other = add("curriculum-upgrade", "curriculum-scope", "machinery#12/release-scope", "Choose the release scope")
    assert tracker.main(["owner-wait", "list", "--json"]) == 0
    assert [(row["id"], row["lane"]) for row in json.loads(capsys.readouterr().out)["items"]] == [
        (first, "cto"), (other.out.strip(), "curriculum-upgrade"),
    ]

@pytest.mark.parametrize("limit", [4000, 317])
def test_oversize_cto_note_refused_before_superseding_previous_note(tmp_path, monkeypatch, limit, caplog):
    """Count characters, keep the validated limit on reload and leave other lanes alone."""
    from lu_machinery.config_layer import CONFIG_DIR_ENV, ConfigOverrideError, load_config

    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path))
    path = tmp_path / "driver_lanes.json"
    if limit != 4000:
        path.write_text(json.dumps({"cto_note_max_chars": limit}))
    conn = MagicMock()
    conn.execute.return_value.fetchone.return_value = {"id": "C-1"}

    def add(size, lane="cto", kind="handoff_note"):
        return tracker.add(conn, lane=lane, kind=kind, owner="fixture", statement="é" * size)

    assert add(limit) == "C-1"
    if limit != 4000:
        path.write_text('{"cto_note_max_chars": 0}')
        with pytest.raises(ConfigOverrideError, match="cto_note_max_chars"):
            load_config(path.name)
        assert add(limit) == "C-1"
        assert path.name in caplog.text and "cto_note_max_chars" in caplog.text
    conn.reset_mock()
    with pytest.raises(ValueError, match=f"{limit} characters.*background and parked work.*issue"):
        add(limit + 1)
    conn.execute.assert_not_called()
    assert add(limit + 1, lane="infra") == add(limit + 1, kind="goal") == "C-1"


def test_invalid_cold_limit_refuses_only_cto_handoff_writes(tmp_path, monkeypatch):
    from lu_machinery.config_layer import CONFIG_DIR_ENV, ConfigOverrideError

    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path))
    (tmp_path / "driver_lanes.json").write_text('{"cto_note_max_chars": true}')
    with pytest.raises(ConfigOverrideError, match="cto_note_max_chars"):
        tracker.add(MagicMock(), lane="cto", kind="handoff_note", owner="fixture", statement="x")


def test_owner_wait_link_accepts_safe_urls_and_rejects_unsafe_schemes():
    """Defect class: XSS / unsafe link scheme, path traversal, or host-path leakage accepted by owner-wait --link."""
    assert tracker.owner_wait_link("https://github.com/agentic-machinery/machinery/pull/2939") == {
        "label": "github.com/agentic-machinery/machinery/pull/2939",
        "url": "https://github.com/agentic-machinery/machinery/pull/2939",
    }
    assert tracker.owner_wait_link("http://example.test/page?tab=1&mode=a") == {
        "label": "example.test/page",
        "url": "http://example.test/page?tab=1&mode=a",
    }
    assert tracker.owner_wait_link("/projects") == {"label": "/projects", "url": "/projects"}
    assert tracker.owner_wait_link("/journal?since=24h") == {
        "label": "/journal?since=24h",
        "url": "/journal?since=24h",
    }
    assert tracker.owner_wait_link("/machinery#alerts") == {
        "label": "/machinery#alerts",
        "url": "/machinery#alerts",
    }
    assert tracker.owner_wait_link("/files/reports/My%20Report.html") == {
        "label": "/files/reports/My%20Report.html",
        "url": "/files/reports/My%20Report.html",
    }
    assert tracker.owner_wait_link("PR #2939=https://github.com/agentic-machinery/machinery/pull/2939") == {
        "label": "PR #2939",
        "url": "https://github.com/agentic-machinery/machinery/pull/2939",
    }
    assert tracker.owner_wait_link("Projects=/projects") == {"label": "Projects", "url": "/projects"}

    unsafe = (
        "",
        "   ",
        "javascript:alert(1)",
        "JAVASCRIPT:alert(1)",
        "Click=javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "Click=data:text/html;base64,PHNjcmlwdD4=",
        "vbscript:msgbox(1)",
        "file:///etc/passwd",
        "ftp://example.test/file",
        "//evil.example/path",
        "/\\evil.example/path",
        "/../etc/passwd",
        "/projects/../secret",
        "/%2e%2e/secret",
        "/home/ops/secret",
        "/var/lib/machinery/state",
        "/etc/passwd",
        "http://10.0.0.12/admin",
        "https://alice@example.test/page",
        "https://example.test:99999/bad-port",
        "https://example.test/line\nbreak",
        "https://example.test/ctrl\x00byte",
        "https://example.test/bidi\u202etest",
        "relative/path",
        "=https://example.test/no-label",
        'Quoted "label"=https://example.test/page',
        "Host /home/ops/x=https://example.test/page",
        "javascript:x=https://example.test/page",
    )
    for bad in unsafe:
        with pytest.raises(argparse.ArgumentTypeError):
            tracker.owner_wait_link(bad)


@pytest.mark.parametrize(
    "summary",
    [
        "Review the private page before rollout",
        "Check the live page on phone",
        "Approve PR #2939 before merge",
        "Review pull request for monitor waiting list",
        "Read issue #2939 and confirm scope",
        "Approve machinery#2939",
        "Read the design doc before deciding",
        "Check docs/design.md for approval",
        "Inspect the Monitor dashboard layout",
        "Open https://example.test/brief and decide",
        "Check /projects before next release",
        "Look at the homepage before launch",
        "Approve GH-2976",
        "Approve pull 2976",
    ],
)
def test_owner_wait_add_refuses_page_reference_without_link(monkeypatch, capsys, summary):
    """Defect class: AC-01 regression — owner ask naming a page, PR, issue, doc, or URL accepted without --link."""
    monkeypatch.setattr(tracker, "connect", lambda: pytest.fail("a refused ask without --link reached the database"))
    code = tracker.main([
        "owner-wait", "add", "--lane", "infra", "--alias", "ask-page", "--subject", "machinery#2939/review",
        "--summary", summary,
    ])
    assert code == 2
    err = capsys.readouterr().err
    assert tracker.OWNER_WAIT_LINK_REQUIRED_ERROR in err
    assert "--link" in err


def test_owner_wait_summary_without_page_reference_does_not_require_link():
    """Defect class: AC-01 false positive refusing general owner asks that do not reference a page or URL."""
    for summary in (
        "Decide the grant",
        "Choose the release date",
        "When may we release?",
        "Approve pausing new dispatches",
        "Decide 24/7 rotation policy",
        "Approve A1/A2 pacing change",
    ):
        assert tracker.owner_wait_summary_references_page(summary) is False


def test_owner_wait_links_persist_update_and_fallback_on_unmigrated_schema(monkeypatch, capsys):
    """Defect class: persisted owner-wait links dropped, un-updatable on open asks, or crashing on unmigrated schemas."""
    from contextlib import contextmanager

    class FakeCursor:
        def __init__(self, row=None, rows=None):
            self._row = row
            self._rows = rows or []

        def fetchone(self):
            return self._row

        def fetchall(self):
            return self._rows

    class FakeConn:
        def __init__(self, *, has_links_col=True, can_migrate=False):
            self.has_links_col = has_links_col
            self.can_migrate = can_migrate
            self.items: dict[str, dict] = {}
            self.events: list[tuple] = []
            self.isolation_level = None
            self.read_only = False

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        @contextmanager
        def transaction(self):
            yield

        def execute(self, query, params=None):
            q = " ".join(query.split())
            if "information_schema.columns" in q:
                return FakeCursor({"exists": 1} if self.has_links_col else None)
            if q.startswith("ALTER TABLE driver_state.item ADD COLUMN"):
                if not self.can_migrate:
                    raise psycopg.errors.InsufficientPrivilege("permission denied")
                self.has_links_col = True
                return FakeCursor()
            if q.startswith("SELECT set_config") or q.startswith("SELECT pg_advisory_xact_lock"):
                return FakeCursor()
            if q.startswith("SELECT now() AS as_of"):
                return FakeCursor({"as_of": datetime(2026, 12, 18, 12, 0, tzinfo=UTC)})
            if "FROM driver_state.item WHERE id = %s OR alias = %s" in q or "FROM driver_state.item WHERE id=%s OR alias=%s" in q:
                ident = params[0]
                matched = [row for row in self.items.values() if row["id"] == ident or row["alias"] == ident]
                return FakeCursor(matched[0] if matched else None, rows=matched)
            if "WHERE kind='owner_wait' AND source_ref=%s" in q:
                for row in self.items.values():
                    if row["kind"] == "owner_wait" and row["source_ref"] == params[0] and row["status"] not in {"done", "dropped"}:
                        return FakeCursor(row)
                return FakeCursor(None)
            if q.startswith("INSERT INTO driver_state.item"):
                cols = q.split("(", 1)[1].split(")", 1)[0].split(",")
                row_id = f"C-{len(self.items) + 1:04d}"
                data = dict(zip(cols, params, strict=True))
                raw_links = data.get("links")
                links_val = list(raw_links.obj) if hasattr(raw_links, "obj") else []
                self.items[row_id] = {
                    "id": row_id,
                    "alias": data.get("alias"),
                    "lane": data.get("lane"),
                    "kind": data.get("kind"),
                    "statement": data.get("statement"),
                    "source_ref": data.get("source_ref"),
                    "status": "open",
                    "links": links_val,
                    "created_utc": datetime(2026, 12, 18, 11, 0, tzinfo=UTC),
                }
                return FakeCursor({"id": row_id})
            if q.startswith("INSERT INTO driver_state.event"):
                self.events.append(params)
                return FakeCursor()
            if "SELECT kind, status, links FROM driver_state.item WHERE id=%s FOR UPDATE" in q:
                return FakeCursor(self.items.get(params[0]))
            if "SELECT links FROM driver_state.item WHERE id=%s" in q:
                return FakeCursor(self.items.get(params[0]))
            if q.startswith("UPDATE driver_state.item SET links=%s"):
                row = self.items[params[1]]
                row["links"] = list(params[0].obj)
                return FakeCursor()
            if "FROM driver_state.item i WHERE i.kind='owner_wait'" in q:
                rows = [
                    {
                        "id": r["id"],
                        "lane": r["lane"],
                        "what": r["statement"],
                        "since": r["created_utc"],
                        "links": r["links"] if self.has_links_col else [],
                        "resolved_at": None,
                        "blocks": [],
                    }
                    for r in self.items.values()
                    if r["kind"] == "owner_wait" and r["status"] not in {"done", "dropped"}
                ]
                return FakeCursor(rows=rows)
            raise AssertionError(f"Unexpected SQL in fake conn: {q}")

    conn = FakeConn(has_links_col=True)
    monkeypatch.setattr(tracker, "connect", lambda: conn)
    monkeypatch.setenv("LU_INBOX_WORKER", "fixture-seat")

    # Add ask referencing a PR with two links (labeled + relative).
    assert tracker.main([
        "owner-wait", "add", "--lane", "machinery", "--alias", "ask-pr", "--subject", "machinery#2939/pr",
        "--summary", "Review PR #2939 before deploy",
        "--link", "PR #2939=https://github.com/agentic-machinery/machinery/pull/2939",
        "--link", "/projects",
    ]) == 0
    assert capsys.readouterr().out == "C-0001\n"

    # List returns persisted links cleanly.
    assert tracker.main(["owner-wait", "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["items"][0]["links"] == [
        {"label": "PR #2939", "url": "https://github.com/agentic-machinery/machinery/pull/2939"},
        {"label": "/projects", "url": "/projects"},
    ]

    # Attach an additional link to an existing open ask (AC-03) and replace when requested.
    assert tracker.main([
        "owner-wait", "link", "C-0001", "--link", "Live page=https://example.test/live",
    ]) == 0
    updated = json.loads(capsys.readouterr().out)
    assert len(updated["links"]) == 3
    assert updated["links"][2] == {"label": "Live page", "url": "https://example.test/live"}

    assert tracker.main([
        "owner-wait", "link", "ask-pr", "--replace", "--link", "Brief=https://example.test/brief",
    ]) == 0
    replaced = json.loads(capsys.readouterr().out)
    assert replaced["links"] == [{"label": "Brief", "url": "https://example.test/brief"}]

    # F2: Retrying owner-wait add with an existing alias and new --link merges links instead of discarding them.
    assert tracker.main([
        "owner-wait", "add", "--lane", "machinery", "--alias", "ask-pr", "--subject", "machinery#2939/pr",
        "--summary", "Review PR #2939 before deploy", "--link", "Report=/files/reports/My%20Report.html",
    ]) == 0
    assert capsys.readouterr().out == "C-0001\n"
    assert tracker.main(["owner-wait", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["items"][0]["links"] == [
        {"label": "Brief", "url": "https://example.test/brief"},
        {"label": "Report", "url": "/files/reports/My%20Report.html"},
    ]

    # Closed ask cannot have new links attached via owner-wait link or alias retry.
    conn.items["C-0001"]["status"] = "done"
    assert tracker.main(["owner-wait", "link", "C-0001", "--link", "/projects"]) == 2
    assert "closed owner wait" in capsys.readouterr().err
    assert tracker.main([
        "owner-wait", "add", "--lane", "machinery", "--alias", "ask-pr", "--subject", "machinery#2939/pr",
        "--summary", "Review PR #2939 before deploy", "--link", "/projects",
    ]) == 2
    assert "closed owner wait" in capsys.readouterr().err

    # Unmigrated DB under restricted role: list still works with [], non-link add works, --link gives typed error.
    old_conn = FakeConn(has_links_col=False, can_migrate=False)
    monkeypatch.setattr(tracker, "connect", lambda: old_conn)
    assert tracker.main([
        "owner-wait", "add", "--lane", "cto", "--alias", "ask-plain", "--subject", "release-date",
        "--summary", "Choose the release date",
    ]) == 0
    assert capsys.readouterr().out == "C-0001\n"
    assert tracker.main(["owner-wait", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["items"][0]["links"] == []
    assert tracker.main(["owner-wait", "link", "C-0001", "--link", "/projects"]) == 2
    assert tracker.OWNER_WAIT_LINKS_SCHEMA_REQUIRED_ERROR in capsys.readouterr().err

    # Unmigrated DB under privileged role auto-migrates in place cleanly.
    migratable_conn = FakeConn(has_links_col=False, can_migrate=True)
    monkeypatch.setattr(tracker, "connect", lambda: migratable_conn)
    assert tracker.main([
        "owner-wait", "add", "--lane", "cto", "--alias", "ask-mig", "--subject", "machinery#2939/mig",
        "--summary", "Check the live page", "--link", "Live=https://example.test/live",
    ]) == 0
    assert capsys.readouterr().out == "C-0001\n"
    assert migratable_conn.has_links_col is True


@pytest.mark.postgres
def test_owner_wait_links_persist_and_update_in_postgres(tracker_db, capsys):
    """Defect class: Postgres schema, insert, list, or open-ask link updates fail end to end for owner waits."""

    def run(*args, code=0):
        result = tracker.main(list(args))
        out = capsys.readouterr()
        assert result == code, out.err
        return out

    # AC-01: naming a page without --link is refused.
    refused = run(
        "owner-wait", "add", "--lane", "machinery", "--alias", "ask-no-link", "--subject", "machinery#2939/no-link",
        "--summary", "Review PR #2939 before merge",
        code=2,
    )
    assert tracker.OWNER_WAIT_LINK_REQUIRED_ERROR in refused.err

    # Adding with multiple validated links persists and returns them.
    ask_id = run(
        "owner-wait", "add", "--lane", "machinery", "--alias", "ask-links", "--subject", "machinery#2939/links",
        "--summary", "Review PR #2939 and the Monitor page",
        "--link", "PR #2939=https://github.com/agentic-machinery/machinery/pull/2939",
        "--link", "/projects",
    ).out.strip()
    listed = json.loads(run("owner-wait", "list", "--json").out)
    assert listed["items"][0]["id"] == ask_id
    assert listed["items"][0]["links"] == [
        {"label": "PR #2939", "url": "https://github.com/agentic-machinery/machinery/pull/2939"},
        {"label": "/projects", "url": "/projects"},
    ]

    # AC-03: attach a link to an existing open ask, idempotently, and support --replace.
    plain_id = run(
        "owner-wait", "add", "--lane", "cto", "--alias", "ask-existing", "--subject", "rollout-check",
        "--summary", "Approve the rollout plan",
    ).out.strip()
    # F2: retrying owner-wait add on an existing alias with --link attaches the link.
    retried_id = run(
        "owner-wait", "add", "--lane", "cto", "--alias", "ask-existing", "--subject", "rollout-check",
        "--summary", "Approve the rollout plan", "--link", "Report=/files/reports/My%20Report.html",
    ).out.strip()
    assert retried_id == plain_id
    attached = json.loads(
        run("owner-wait", "link", plain_id, "--link", "Private page=https://example.test/private-page").out
    )
    assert attached == {
        "id": plain_id,
        "links": [
            {"label": "Report", "url": "/files/reports/My%20Report.html"},
            {"label": "Private page", "url": "https://example.test/private-page"},
        ],
    }
    replaced = json.loads(
        run("owner-wait", "link", plain_id, "--replace", "--link", "Updated=/journal?since=24h").out
    )
    assert replaced == {"id": plain_id, "links": [{"label": "Updated", "url": "/journal?since=24h"}]}

    # Closing the ask prevents further link mutations.
    run("owner-wait", "resolve", plain_id, "--reason", "Answered")
    assert "closed owner wait" in run("owner-wait", "link", plain_id, "--link", "/projects", code=2).err


def test_journal_default_list_hides_compact_recall_and_legacy_notes_while_preserving_data(
    tmp_path, monkeypatch, capsys
):
    """Defect class: compact_recall and legacy 'Claude compact recall' notes pollute the default journal feed or get deleted."""
    import shutil
    import subprocess
    import sys

    from tests.control_plane.test_news_store import _create_short_pg_socket_dir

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
    db_name = f"journal_recall_{suffix}"
    role_name = f"journal_role_{suffix}"
    dsn = make_conninfo(base_dsn, dbname=db_name)
    try:
        if base_dsn_created and bindir is not None and local_cluster is not None and sock_dir is not None:
            subprocess.run(
                [str(bindir / "initdb"), "-D", str(local_cluster), "-A", "trust", "-U", "fixture", "--no-locale", "--encoding=UTF8"],
                check=True, capture_output=True, timeout=30,
            )
            subprocess.run(
                [str(bindir / "pg_ctl"), "-D", str(local_cluster), "-l", str(log),
                 "-o", f"-F -k {sock_dir} -c listen_addresses=''", "-w", "start"],
                check=True, capture_output=True, timeout=30,
            )
            started = True
        with psycopg.connect(base_dsn, autocommit=True) as admin:
            admin.execute(sql.SQL("CREATE ROLE {}").format(sql.Identifier(role_name)))
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
        with psycopg.connect(dsn) as setup:
            setup.execute(_SCHEMA.read_text(encoding="utf-8"))
            setup.execute(sql.SQL("GRANT USAGE ON SCHEMA driver_state TO {}").format(sql.Identifier(role_name)))
            setup.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA driver_state TO {}").format(sql.Identifier(role_name)))
            setup.execute(sql.SQL("GRANT USAGE ON ALL SEQUENCES IN SCHEMA driver_state TO {}").format(sql.Identifier(role_name)))
        monkeypatch.setenv("LU_DRIVER_STATE_DSN", make_conninfo(dsn, options=f"-c role={role_name}"))
        monkeypatch.setenv("LU_INBOX_WORKER", "claude-cto-session")

        def run(*argv: str) -> str:
            assert tracker.main(list(argv)) == 0
            out, err = capsys.readouterr()
            assert err == ""
            return out

        human_id = int(
            run(
                "journal", "add", "--project", "machinery", "--type", "landed",
                "--headline", "Shipped Monitor UI fixes", "--body", "Human-visible milestone.",
                "--occurred-at", "2026-12-18T10:00:00Z",
            ).strip()
        )
        legacy_id = int(
            run(
                "journal", "add", "--project", "fleet", "--type", "note",
                "--headline", "Claude compact recall",
                "--source-key", "claude-compact:legacy-event-1:result",
                "--body", '{"count":1,"event":"legacy-event-1","score":10,"status":"PASS"}',
                "--occurred-at", "2026-12-18T10:05:00Z",
            ).strip()
        )
        tagged_id = int(
            run(
                "journal", "add", "--project", "fleet", "--type", "compact_recall",
                "--headline", "Claude compact recall",
                "--source-key", "claude-compact:new-event-2:result",
                "--body", '{"count":2,"event":"new-event-2","score":9,"status":"PASS","telemetry_kind":"compact_recall"}',
                "--occurred-at", "2026-12-18T10:10:00Z",
            ).strip()
        )

        # Default human feed excludes both new compact_recall and legacy Claude compact recall notes.
        default_feed = json.loads(run("journal", "list", "--json"))
        assert default_feed["total"] == 1
        assert [e["id"] for e in default_feed["entries"]] == [human_id]

        # Explicit --type note also excludes legacy Claude compact recall telemetry noise by default.
        notes_only = json.loads(run("journal", "list", "--json", "--type", "note"))
        assert notes_only["total"] == 0
        assert notes_only["entries"] == []

        # Explicit --type compact_recall preserves and returns BOTH new and legacy compaction recall rows.
        recall_only = json.loads(run("journal", "list", "--json", "--type", "compact_recall"))
        assert recall_only["total"] == 2
        assert [e["id"] for e in recall_only["entries"]] == [tagged_id, legacy_id]

        # Explicit --include-telemetry returns all rows (human + operational telemetry).
        all_rows = json.loads(run("journal", "list", "--json", "--include-telemetry"))
        assert all_rows["total"] == 3
        assert [e["id"] for e in all_rows["entries"]] == [tagged_id, legacy_id, human_id]
    finally:
        if not base_dsn_created or started:
            with psycopg.connect(base_dsn, autocommit=True) as admin:
                admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name)))
                admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role_name)))
        if started and local_cluster is not None and bindir is not None:
            subprocess.run(
                [str(bindir / "pg_ctl"), "-D", str(local_cluster), "-m", "immediate", "-w", "stop"],
                check=False, capture_output=True, timeout=30,
            )
        if sock_dir is not None:
            shutil.rmtree(sock_dir, ignore_errors=True)


class _OrderFakeCursor:
    def __init__(self, row=None, rows=None, rowcount=1):
        self._row = row
        self._rows = list(rows or ([] if row is None else [row]))
        self.rowcount = rowcount

    def fetchone(self):
        return self._row

    def fetchall(self):
        return list(self._rows)


class _OrderFakeConn:
    """In-memory fake Postgres connection covering item/link/evidence/event/journal operations."""

    def __init__(self, *, now: datetime | None = None):
        self.now = now or datetime(2026, 12, 25, 11, 0, tzinfo=UTC)
        self.items: dict[str, dict] = {}
        self.links: list[dict] = []
        self.evidence: list[dict] = []
        self.events: list[dict] = []
        self.journal: list[dict] = []
        self.seq = 0
        self.isolation_level = None
        self.read_only = False
        self.actor = "test-actor"

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def execute(self, query, params=None):
        q = " ".join(query.split())
        params = tuple(params or ())
        if q.startswith("SELECT set_config"):
            if "'driver_state.actor'" in q and params:
                self.actor = str(params[0])
            return _OrderFakeCursor()
        if q.startswith("SELECT pg_advisory_xact_lock"):
            return _OrderFakeCursor()
        if q == "SELECT now() AS now":
            return _OrderFakeCursor({"now": self.now})
        if q == "SELECT now() AS as_of":
            return _OrderFakeCursor({"as_of": self.now})
        if q == "SELECT id FROM driver_state.item WHERE alias = %s":
            alias = params[0]
            matches = [{"id": row["id"]} for row in self.items.values() if row.get("alias") == alias]
            return _OrderFakeCursor(matches[0] if matches else None, rows=matches)
        if "FROM driver_state.item WHERE id = %s OR alias = %s" in q or "FROM driver_state.item WHERE id=%s OR alias=%s" in q:
            ident = params[0]
            matches = [row for row in self.items.values() if row["id"] == ident or row["alias"] == ident]
            return _OrderFakeCursor(matches[0] if matches else None, rows=matches)
        if q.startswith("INSERT INTO driver_state.item"):
            self.seq += 1
            ident = f"C-{self.seq:04d}"
            cols = [c.strip() for c in q.split("(", 1)[1].split(")", 1)[0].split(",")]
            row = dict(zip(cols, params, strict=True))
            row.setdefault("status", "open")
            row["id"] = ident
            row["created_utc"] = self.now
            row["updated_utc"] = self.now
            self.items[ident] = row
            return _OrderFakeCursor({"id": ident})
        if q.startswith("INSERT INTO driver_state.link"):
            item_id, ref = params[0], params[1]
            kind = "issue" if "'issue'" in q else ("task" if "'task'" in q else params[1])
            if "'issue'" not in q and "'task'" not in q:
                item_id, kind, ref = params[0], params[1], params[2]
            entry = {"item_id": item_id, "kind": kind, "ref": ref, "added_utc": self.now}
            if not any(l["item_id"] == item_id and l["kind"] == kind and l["ref"] == ref for l in self.links):
                self.links.append(entry)
                return _OrderFakeCursor({"item_id": item_id})
            return _OrderFakeCursor(None)
        if q.startswith("INSERT INTO driver_state.evidence"):
            item_id, claim, command, excerpt, sha = params
            self.evidence.append({
                "item_id": item_id, "claim": claim, "command": command,
                "excerpt": excerpt, "excerpt_sha256": sha, "utc": self.now,
            })
            return _OrderFakeCursor()
        if q.startswith("INSERT INTO driver_state.event"):
            item_id, what, to_value, reason = params
            self.events.append({
                "item_id": item_id,
                "actor": self.actor,
                "what": what,
                "to_value": to_value,
                "reason": reason,
                "utc": self.now,
            })
            return _OrderFakeCursor()
        if q.startswith("SELECT * FROM driver_state.item WHERE id=%s"):
            row = self.items.get(params[0])
            return _OrderFakeCursor(dict(row) if row is not None else None)
        if q.startswith("SELECT * FROM driver_state.link WHERE item_id=%s"):
            rows = [dict(l) for l in self.links if l["item_id"] == params[0]]
            return _OrderFakeCursor(rows[0] if rows else None, rows=rows)
        if q.startswith("SELECT * FROM driver_state.evidence WHERE item_id=%s"):
            rows = sorted([dict(e) for e in self.evidence if e["item_id"] == params[0]], key=lambda r: r["utc"])
            return _OrderFakeCursor(rows[0] if rows else None, rows=rows)
        if q.startswith("SELECT * FROM driver_state.event WHERE item_id=%s"):
            rows = sorted([dict(e) for e in self.events if e["item_id"] == params[0]], key=lambda r: r["utc"])
            return _OrderFakeCursor(rows[0] if rows else None, rows=rows)
        if q.startswith("SELECT item_id, actor, to_value, reason, utc FROM driver_state.event WHERE what = %s"):
            what = params[0]
            rows = sorted(
                [e for e in self.events if e["what"] == what],
                key=lambda r: r["utc"],
            )
            return _OrderFakeCursor(rows=rows)
        if q.startswith("SELECT kind, statement, done_when, lane, source_ref, alias FROM driver_state.item WHERE id=%s"):
            row = self.items.get(params[0])
            return _OrderFakeCursor(row)
        if q.startswith("SELECT kind, status FROM driver_state.item WHERE id=%s FOR UPDATE"):
            row = self.items.get(params[0])
            return _OrderFakeCursor(row)
        if q.startswith("SELECT claim, command, excerpt, excerpt_sha256, utc FROM driver_state.evidence WHERE item_id=%s"):
            rows = sorted([e for e in self.evidence if e["item_id"] == params[0]], key=lambda r: r["utc"], reverse=True)
            return _OrderFakeCursor(rows[0] if rows else None, rows=rows)
        if q.startswith("SELECT to_value, utc FROM driver_state.event WHERE item_id=%s AND what=%s"):
            rows = sorted(
                [e for e in reversed(self.events) if e["item_id"] == params[0] and e["what"] == params[1]],
                key=lambda r: r["utc"], reverse=True,
            )
            return _OrderFakeCursor(rows[0] if rows else None, rows=rows[:1])
        if q.startswith("UPDATE driver_state.item SET kind='standing_order' WHERE id=%s"):
            ident = params[0]
            if ident in self.items:
                self.items[ident]["kind"] = "standing_order"
                return _OrderFakeCursor(rowcount=1)
            return _OrderFakeCursor(rowcount=0)
        if q.startswith("UPDATE driver_state.item SET status=%s WHERE id=%s"):
            status, ident = params[0], params[1]
            if ident in self.items:
                item = self.items[ident]
                if "COALESCE(alias, '') <> %s" in q and item.get("alias") == params[2]:
                    return _OrderFakeCursor(rowcount=0)
                if "kind='owner_wait' AND status IN ('done','dropped')" in q and item["kind"] == "owner_wait" and item["status"] in {"done", "dropped"}:
                    return _OrderFakeCursor(rowcount=0)
                old_status = item["status"]
                item["status"] = status
                if old_status != status:
                    self.events.append({
                        "item_id": ident, "actor": self.actor, "what": "status", "to_value": status, "reason": "", "utc": self.now,
                    })
                return _OrderFakeCursor(rowcount=1)
            return _OrderFakeCursor(rowcount=0)
        if q.startswith("SELECT id, alias, kind, status FROM driver_state.item WHERE id = ANY(%s) OR alias = ANY(%s)"):
            tokens = set(params[0]) | set(params[1])
            rows = sorted(
                (row for row in self.items.values() if row["id"] in tokens or row.get("alias") in tokens),
                key=lambda r: r["id"],
            )
            return _OrderFakeCursor(rows=rows)
        if "FROM driver_state.item WHERE created_utc <= %s" in q:
            rows = sorted(
                (row for row in self.items.values() if row["created_utc"] <= params[0]),
                key=lambda r: (r["created_utc"], r["id"]),
            )
            return _OrderFakeCursor(rows=rows)
        if "FROM driver_state.link WHERE item_id = ANY(%s)" in q:
            ids = set(params[0])
            return _OrderFakeCursor(rows=[l for l in self.links if l["item_id"] in ids])
        if "FROM driver_state.evidence WHERE item_id = ANY(%s)" in q:
            ids = set(params[0])
            rows = sorted([e for e in self.evidence if e["item_id"] in ids], key=lambda r: r["utc"], reverse=True)
            return _OrderFakeCursor(rows=rows)
        if "FROM driver_state.event WHERE item_id = ANY(%s)" in q:
            ids = set(params[0])
            whats = set(params[1:])
            rows = sorted(
                [e for e in self.events if e["item_id"] in ids and e["what"] in whats],
                key=lambda r: r["utc"],
            )
            return _OrderFakeCursor(rows=rows)
        if q.startswith("SELECT id, occurred_at FROM driver_state.journal_entries"):
            entries = [e for e in self.journal if e["source_key"].startswith("owner-orders-digest:")]
            return _OrderFakeCursor(max(entries, key=lambda e: e["occurred_at"], default=None))
        if "INSERT INTO driver_state.journal_entries" in q:
            source_key = params[7]
            for existing in self.journal:
                if source_key is not None and existing["source_key"] == source_key:
                    return _OrderFakeCursor(None)
            entry_id = len(self.journal) + 1
            self.journal.append({
                "id": entry_id, "project": params[1], "type": params[2],
                "occurred_at": params[0] or self.now,
                "headline": params[3], "body": params[4], "author_seat": params[6], "source_key": source_key,
            })
            return _OrderFakeCursor({"id": entry_id})
        if "SELECT id FROM driver_state.journal_entries WHERE source_key = %s" in q:
            for existing in self.journal:
                if existing["source_key"] == params[0]:
                    return _OrderFakeCursor({"id": existing["id"]})
            return _OrderFakeCursor(None)
        raise AssertionError(f"Unexpected query in _OrderFakeConn: {q}")


def test_operator_order_and_actionable_decision_require_issue_unless_standing(monkeypatch, capsys):
    """Defect class: unfiled operator_order or actionable decision accepted without a linked repo#N issue (#3024 AC-01)."""
    conn = _OrderFakeConn()
    monkeypatch.setattr(tracker, "connect", lambda: conn)
    monkeypatch.setattr(tracker, "_fleet_repo_maps", lambda: ({"machinery", "learn-ukrainian"}, {"agentic-machinery/machinery": "machinery"}))

    # 1. operator_order without --issue is refused.
    assert tracker.main([
        "add", "--lane", "cto", "--kind", "operator_order", "--owner", "claude-cto",
        "--statement", "Ship the new order watch endpoint", "--done-when", "Endpoint merged and live",
    ]) == 2
    assert tracker.ORDER_ISSUE_REQUIRED_ERROR in capsys.readouterr().err

    # 2. Actionable decision without --issue is also refused.
    assert tracker.main([
        "add", "--lane", "cto", "--kind", "decision", "--owner", "claude-cto",
        "--statement", "Run teacher review on changed pages", "--done-when", "Workflow PR merged and first run logged",
    ]) == 2
    assert tracker.ORDER_ISSUE_REQUIRED_ERROR in capsys.readouterr().err

    # 3. Passive decision (routing card or recorded-only) does NOT require --issue.
    assert tracker.main([
        "add", "--lane", "bio", "--kind", "decision", "--owner", "bio",
        "--statement", "ROUTING_CARD_V1 for sample task", "--done-when", "Recorded",
    ]) == 0
    assert capsys.readouterr().out.strip() == "C-0001"

    # 4. operator_order with --issue machinery#3024 succeeds and links the issue in the same transaction.
    assert tracker.main([
        "add", "--lane", "cto", "--kind", "operator_order", "--owner", "claude-cto",
        "--statement", "Ship order watch", "--done-when", "Endpoint merged",
        "--issue", "machinery#3024",
    ]) == 0
    assert capsys.readouterr().out.strip() == "C-0002"
    assert any(l["item_id"] == "C-0002" and l["kind"] == "issue" and l["ref"] == "machinery#3024" for l in conn.links)

    # 5. standing_order, standing_rule alias, and --standing-check are exempt from --issue.
    assert tracker.main([
        "add", "--lane", "cto", "--kind", "standing_rule", "--owner", "claude-cto",
        "--statement", "Never close orders without proof", "--done-when", "standing",
    ]) == 0
    assert capsys.readouterr().out.strip() == "C-0003"
    assert conn.items["C-0003"]["kind"] == "standing_order"

    assert tracker.main([
        "add", "--lane", "cto", "--kind", "decision", "--owner", "claude-cto",
        "--statement", "Teacher review runs after every content deploy",
        "--done-when", "Latest deploy pages reviewed",
        "--standing-check", "check teacher review receipts", "--period-hours", "24",
    ]) == 0
    assert capsys.readouterr().out.strip() == "C-0004"
    assert any(e["item_id"] == "C-0004" and e["what"] == tracker.STANDING_CHECK_EVENT for e in conn.events)


def test_order_close_requires_qualifying_proof_and_fresh_standing_proof(monkeypatch, capsys):
    """Defect class: closing an operator_order, actionable decision, or stale standing step without qualifying proof (#3024 AC-01)."""
    now = datetime(2026, 12, 25, 11, 0, tzinfo=UTC)
    conn = _OrderFakeConn(now=now)
    monkeypatch.setattr(tracker, "connect", lambda: conn)
    monkeypatch.setattr(tracker, "_fleet_repo_maps", lambda: ({"machinery"}, {"agentic-machinery/machinery": "machinery"}))

    # Create an order and an actionable decision with linked issues.
    assert tracker.main([
        "add", "--lane", "cto", "--kind", "operator_order", "--owner", "claude-cto",
        "--statement", "Add owner orders route", "--done-when", "Merged", "--issue", "machinery#3024",
    ]) == 0
    capsys.readouterr()

    # Closing with zero evidence is refused.
    assert tracker.main(["status", "C-0001", "done", "--reason", "Done"]) == 2
    assert tracker.ORDER_PROOF_REQUIRED_ERROR in capsys.readouterr().err

    # Closing with placeholder 'manual' evidence is refused.
    assert tracker.main(["evidence", "C-0001", "--claim", "Done", "--command", "manual", "--excerpt", "checked"]) == 0
    capsys.readouterr()
    assert tracker.main(["status", "C-0001", "done", "--reason", "Manual check"]) == 2
    assert tracker.ORDER_PROOF_REQUIRED_ERROR in capsys.readouterr().err

    # Closing with merged PR SHA alone (in any common command spelling) is REFUSED: only observed working proof counts.
    merge_only_cases = (
        ("PR merged on main", "gh pr view 3550 --json state,mergeCommit", "MERGED 19654b62215b04d08fd867806abdf9f28c81d5cd"),
        ("PR 3550 merged at abc1234", "gh -R agentic-machinery/machinery pr view 3550", "MERGED abc1234"),
        ("PR merged", "gh api repos/agentic-machinery/machinery/pulls/3550 --jq .merged", "true"),
        ("PR merged", "gh pr list --state merged", "#3550 merged"),
        ("PR merged", "git -C /repo log -1", "19654b62215b04d08fd867806abdf9f28c81d5cd"),
        ("PR merged", "cd /repo && GH_TOKEN=x /usr/bin/gh pr view 3550", "MERGED"),
    )
    for claim, cmd, excerpt in merge_only_cases:
        assert tracker.main([
            "evidence", "C-0001", "--claim", claim, "--command", cmd, "--excerpt", excerpt,
        ]) == 0
        capsys.readouterr()
        assert tracker.main(["status", "C-0001", "done", "--reason", "PR merged"]) == 2
        assert tracker.ORDER_PROOF_REQUIRED_ERROR in capsys.readouterr().err

    # Closing with observed working proof (live check command + output excerpt + SHA-256 digest) succeeds.
    assert tracker.main([
        "evidence", "C-0001",
        "--claim", "Live endpoint returns HTTP 200 with owner_orders.v1",
        "--command", "curl -fsS http://127.0.0.1:8765/api/state/owner-orders/v1",
        "--excerpt", '{"response_schema_version":"owner_orders.v1","availability":"available"}',
    ]) == 0
    capsys.readouterr()
    assert tracker.main(["status", "C-0001", "done", "--reason", "Seen working live"]) == 0
    assert conn.items["C-0001"]["status"] == "done"

    # A recorded decision is not exempt from proof just because its goal sounds passive.
    conn.items["C-0001"].update(kind="decision", status="open", done_when="recorded")
    conn.evidence.clear()
    assert tracker.main(["status", "C-0001", "done", "--reason", "Recorded"]) == 2
    assert tracker.ORDER_PROOF_REQUIRED_ERROR in capsys.readouterr().err

    # Standing step with proof older than its period refuses close until fresh proof is recorded.
    assert tracker.main([
        "add", "--lane", "cto", "--kind", "decision", "--owner", "claude-cto",
        "--statement", "Teacher reads every changed page", "--done-when", "Checked after each deploy",
        "--standing-check", "verify teacher review receipts", "--period-hours", "24",
    ]) == 0
    capsys.readouterr()
    conn.now = now - timedelta(hours=48)
    assert tracker.main([
        "evidence", "C-0002",
        "--claim", "Checked once two days ago",
        "--command", "gh run view 1234",
        "--excerpt", "2 pages verified",
    ]) == 0
    capsys.readouterr()
    conn.now = now
    assert tracker.main(["status", "C-0002", "done", "--reason", "Done once"]) == 2
    assert tracker.STANDING_PROOF_STALE_ERROR in capsys.readouterr().err

    # Recording fresh proof allows close.
    assert tracker.main([
        "evidence", "C-0002",
        "--claim", "Checked today",
        "--command", "gh run view 1234",
        "--excerpt", "all live pages verified",
    ]) == 0
    capsys.readouterr()
    assert tracker.main(["status", "C-0002", "done", "--reason", "Verified within period"]) == 0
    assert conn.items["C-0002"]["status"] == "done"


def test_owner_orders_list_counts_reduces_joins_and_turns_stale_standing_step_red(monkeypatch):
    """Defect class: standing step done once stays green past period, duplicates/children flood top 10, or owner quotes leak."""
    now = datetime(2026, 12, 25, 11, 0, tzinfo=UTC)
    conn = _OrderFakeConn(now=now)
    monkeypatch.setattr(tracker, "_fleet_repo_maps", lambda: ({"machinery"}, {"agentic-machinery/machinery": "machinery"}))

    def seed(ident, *, kind, age_days, statement, done_when, parent_id=None, target_utc=None, status="open", alias=None):
        conn.items[ident] = {
            "id": ident, "alias": alias, "lane": "cto", "kind": kind, "parent_id": parent_id,
            "statement": statement, "source_ref": None, "owner": "claude-cto",
            "target_utc": target_utc, "done_when": done_when, "status": status,
            "created_utc": now - timedelta(days=age_days), "updated_utc": now - timedelta(days=age_days),
        }

    # 1. Standing step done once 48h ago with 24h period -> RED and ranked #1.
    seed("C-0001", kind="decision", age_days=4, statement="Teacher reads every changed live page", done_when="After each deploy")
    conn.events.append({
        "item_id": "C-0001", "what": tracker.STANDING_CHECK_EVENT,
        "to_value": json.dumps({"check": "verify-teacher-reads", "period_hours": 24}),
        "reason": "registered", "utc": now - timedelta(days=4),
    })
    conn.evidence.append({
        "item_id": "C-0001", "claim": "Done once", "command": "gh run view 1201",
        "excerpt": "ok", "excerpt_sha256": hashlib.sha256(b"ok").hexdigest(),
        "utc": now - timedelta(hours=48),
    })

    # 2. Standing step with fresh proof (6h ago, 24h period) -> GREEN (counted in proven_standing_steps, not red).
    seed("C-0002", kind="standing_order", age_days=10, statement="Daily audit runs every morning", done_when="Checked daily")
    conn.events.append({
        "item_id": "C-0002", "what": tracker.STANDING_CHECK_EVENT,
        "to_value": json.dumps({"check": "daily-audit", "period_hours": 24}),
        "reason": "registered", "utc": now - timedelta(days=10),
    })
    conn.evidence.append({
        "item_id": "C-0002", "claim": "Fresh check", "command": "gh run view 1200",
        "excerpt": "all green", "excerpt_sha256": hashlib.sha256(b"all green").hexdigest(),
        "utc": now - timedelta(hours=6),
    })

    # 3. An unverified standing order must remain visible.
    seed("C-0003", kind="standing_order", age_days=20, statement="Keep names list untouched", done_when="never reopened")
    # 4. Non-actionable routing card decision -> non_actionable_decisions.
    seed("C-0004", kind="decision", age_days=5, statement="ROUTING_CARD_V1 task-a", done_when="Recorded")
    # 5. Recent order <3d -> recent_under_3d.
    seed("C-0005", kind="operator_order", age_days=1, statement="New work started yesterday", done_when="PR merged")
    # 6. Proven open order (observed working check) -> proven_pending_close.
    seed("C-0006", kind="operator_order", age_days=8, statement="Verified work pending close", done_when="Seen working")
    conn.evidence.append({
        "item_id": "C-0006", "claim": "Observed live page working",
        "command": "curl -fsS http://127.0.0.1:8765/api/health",
        "excerpt": '{"status":"ok"}', "excerpt_sha256": hashlib.sha256(b'{"status":"ok"}').hexdigest(),
        "utc": now - timedelta(days=1),
    })

    # 7. Parent + child unproven orders + duplicate on same issue + quoted owner words + overflow (>10).
    seed("C-0010", kind="operator_order", age_days=15, statement='OWNER: "never quote my words" fix /home/ops/secret', done_when="Fixed", alias="secret-order")
    conn.links.append({"item_id": "C-0010", "kind": "issue", "ref": "machinery#3024", "added_utc": now})
    seed("C-0011", kind="operator_order", age_days=14, statement="Child of C-0010", done_when="Fixed", parent_id="C-0010")
    seed("C-0012", kind="operator_order", age_days=12, statement="Duplicate on machinery#3024", done_when="Fixed")
    conn.links.append({"item_id": "C-0012", "kind": "issue", "ref": "machinery#3024", "added_utc": now})
    for idx in range(13, 25):
        seed(f"C-{idx:04d}", kind="operator_order", age_days=4 + idx, statement=f"Unproven backlog item {idx}", done_when="Merged")

    report = tracker.owner_orders_list(conn, scan_owner_messages=False)
    counts = report["counts"]
    disp = counts["dispositions"]
    assert counts["unproven_total"] == len(conn.items) - 3  # Two proven rows and a routing card.
    assert counts["total_active"] == len(conn.items)
    assert disp["red_standing_steps"] == 1
    assert disp["proven_standing_steps"] == 1
    assert disp["standing_rules_apart"] == 0
    assert disp["non_actionable_decisions"] == 1
    assert disp["recent_under_3d"] == 1
    assert disp["proven_pending_close"] == 1
    assert disp["joined_duplicates_and_children"] == 2
    assert len(report["items"]) == 10
    assert counts["overflow"] == counts["groups_total"] - 10
    assert counts["overflow"] > 0

    # Stale standing step is ranked #1 and carries standing_proof_stale.
    first = report["items"][0]
    assert first["id"] == "C-0001"
    assert "standing_proof_stale" in first["red_flags"]
    assert first["standing_check"]["stale"] is True
    assert first["standing_check"]["check"] == "verify-teacher-reads"

    # C-0010 joined C-0011 and C-0012, and withheld owner quotes + host path.
    c10 = next(item for item in report["items"] if item["id"] == "C-0010")
    assert c10["joined_ids"] == ["C-0011", "C-0012"]
    assert c10["summary_withheld"] is True
    assert "never quote my words" not in c10["summary"]
    assert "/home/ops/secret" not in c10["summary"]


@pytest.mark.parametrize(
    ("field", "text"), [("headline", ""), ("headline", "x" * 141), ("body", "x" * 2001)],
    ids=["empty-headline", "long-headline", "long-body"],
)
def test_add_journal_rejects_bad_lengths_without_cli_validation(field, text):
    """Direct callers must get the offending field before any SQL runs."""
    conn = _OrderFakeConn()
    args = argparse.Namespace(
        occurred_at=conn.now, project="fleet", type="note", headline="Progress", body="", link=[],
        author_seat="fixture-seat", source_key=None, source_item=None, corrects=None,
    )
    setattr(args, field, text)
    with pytest.raises(ValueError, match=field):
        tracker.add_journal(conn, args)
    assert not conn.journal


@pytest.mark.parametrize(("slot", "rows"), [("morning", 6), ("evening", 7)])
def test_owner_orders_digest_formats_max_10_lines_and_publishes_idempotently(monkeypatch, slot, rows):
    """Headings, reminder and full-list command must fit within the ten delivered lines."""
    now = datetime(2026, 12, 25, 6, 30, tzinfo=UTC)
    conn = _OrderFakeConn(now=now)
    monkeypatch.setattr(tracker, "connect", lambda: conn)
    monkeypatch.setattr(tracker, "_fleet_repo_maps", lambda: ({"machinery"}, {"agentic-machinery/machinery": "machinery"}))

    for idx in range(1, 15):
        conn.items[f"C-{idx:04d}"] = {
            "id": f"C-{idx:04d}", "alias": None, "lane": "cto", "kind": "operator_order", "parent_id": None,
            "statement": f"Track follow-through work item {idx}", "source_ref": None, "owner": "claude-cto",
            "target_utc": None, "done_when": "Verified live", "status": "open",
            "created_utc": now - timedelta(days=5 + idx), "updated_utc": now - timedelta(days=5 + idx),
        }

    conn.items["C-0011"]["parent_id"] = "C-0010"
    for idx in (1, 2):
        conn.items[f"C-{idx:04d}"]["source_ref"] = "machinery#3024"
    published: list[tuple[list[str], str]] = []
    seen_keys: dict[str, str] = {}

    def fake_run(cmd, *, input=b"", **_kwargs):
        body_text = input.decode("utf-8")
        key = cmd[cmd.index("--idempotency-key") + 1]
        if key in seen_keys and seen_keys[key] != body_text:
            return MagicMock(returncode=3, stdout=b"", stderr=b"idempotency_key_reused_with_different_payload")
        if key not in seen_keys:
            seen_keys[key] = body_text
            published.append((list(cmd), body_text))
        return MagicMock(returncode=0, stdout=b'{"message_id":"msg-1"}', stderr=b"")

    monkeypatch.setattr(tracker.subprocess, "run", fake_run)
    monkeypatch.setenv(tracker.OWNER_MESSAGES_DIR_ENV, "/nonexistent-owner-messages-dir")
    res = tracker.owner_orders_digest(conn, publish=True, sender="devops", slot=slot)
    assert res["published"] is True
    assert res["journal_id"] == 1
    assert len(published) == 1
    cmd, body = published[0]
    assert "--recipient" in cmd and "claude-cto" in cmd
    assert "--idempotency-key" in cmd and "owner-orders-digest-2026-12-25" in cmd
    lines = body.splitlines()
    assert len(lines) <= 10
    assert "14 unproven" in body and "missing issue" in body
    assert "lu-driver-state owner-orders list --all --json" in body
    assert [line.split()[1] for line in lines if line[0].isdigit()] == [
        f"C-{n:04d}" for n in range(14, 14 - rows, -1)
    ]
    assert conn.journal[0]["type"] == "escalation"
    assert conn.journal[0]["source_key"] == "owner-orders-digest:2026-12-25"

    # A changed list cannot splice a second version into the day's delivery.
    conn.now = now + timedelta(seconds=60)
    tracker.record_evidence(conn, "C-0014", "checked", "gh run view 123", "success")
    retry_res = tracker.owner_orders_digest(conn, publish=True, sender="devops", slot=slot)
    assert retry_res["published"] is False
    assert len(seen_keys) == 1
    assert retry_res["journal_id"] == 1
    assert len(conn.journal) == 1
    assert len(published) == 1


def test_owner_orders_replay_dec21_to_dec25_turns_teacher_reading_red_by_dec22_evening(tmp_path, monkeypatch):
    """Defect class: standing step done once on Dec 21 fails to turn red by Dec 22 evening, unrelated routing card hides unentered message, or UTC midnight split drops a match."""
    conn = _OrderFakeConn(now=datetime(2026, 12, 21, 8, 36, tzinfo=UTC))
    monkeypatch.setattr(tracker, "_fleet_repo_maps", lambda: ({"machinery"}, {"agentic-machinery/machinery": "machinery"}))

    # Synthetic private owner-messages/2026-12-21.md (never real messages, never committed to git).
    msg_dir = tmp_path / "owner-messages"
    msg_dir.mkdir()
    secret_phrase = "PRIVATE_OWNER_WORDS_MUST_NEVER_LEAK"
    (msg_dir / "2026-12-21.md").write_text(
        "08:36Z Teacher reading is now a fixed workflow step after each content deploy on every changed live page.\n\n"
        f"10:15Z Make sure we always run the audio smoke check on every lesson before shipping ({secret_phrase}).\n\n"
        "23:50Z Always verify the mobile layout before shipping the new home page banner.\n",
        encoding="utf-8",
    )

    # C-12563 entered at 08:36Z (matches 08:36Z message); 10:15Z message was NEVER entered in tracker.
    conn.items["C-12563"] = {
        "id": "C-12563", "alias": None, "lane": "cto", "kind": "decision", "parent_id": None,
        "statement": "independent reader review is now a fixed workflow step: after each content deploy on each changed live page",
        "source_ref": "MSG-20261221-0836", "owner": "claude-cto", "target_utc": None,
        "done_when": "first run after next deploy", "status": "open",
        "created_utc": datetime(2026, 12, 21, 8, 36, tzinfo=UTC),
        "updated_utc": datetime(2026, 12, 21, 8, 36, tzinfo=UTC),
    }
    # Unrelated bio ROUTING_CARD_V1 created 30 min after 10:15Z must NOT hide the unentered 10:15Z message!
    conn.items["C-12570"] = {
        "id": "C-12570", "alias": None, "lane": "bio", "kind": "decision", "parent_id": None,
        "statement": "ROUTING_CARD_V1 for unrelated bio worker",
        "source_ref": None, "owner": "bio", "target_utc": None,
        "done_when": "Recorded", "status": "open",
        "created_utc": datetime(2026, 12, 21, 10, 45, tzinfo=UTC),
        "updated_utc": datetime(2026, 12, 21, 10, 45, tzinfo=UTC),
    }
    # Cross-midnight cto order entered at 2026-12-22 00:02Z matches the 2026-12-21 23:50Z message!
    conn.items["C-12599"] = {
        "id": "C-12599", "alias": None, "lane": "cto", "kind": "operator_order", "parent_id": None,
        "statement": "Verify mobile layout before shipping home page banner",
        "source_ref": "MSG-20261221-2350", "owner": "claude-cto", "target_utc": None,
        "done_when": "Screenshot verified at 390px", "status": "open",
        "created_utc": datetime(2026, 12, 22, 0, 2, tzinfo=UTC),
        "updated_utc": datetime(2026, 12, 22, 0, 2, tzinfo=UTC),
    }
    # Done ONCE at 2026-12-21 14:00Z.
    conn.evidence.append({
        "item_id": "C-12563", "claim": "Teacher read Stepaniv live page",
        "command": "curl -fsS https://example.org/biographies/stepaniv",
        "excerpt": "teacher review completed with 0 blocking issues",
        "excerpt_sha256": hashlib.sha256(b"teacher review completed with 0 blocking issues").hexdigest(),
        "utc": datetime(2026, 12, 21, 14, 0, tzinfo=UTC),
    })

    # Replay every morning (06:30Z) and evening (18:30Z) from 21 to 25 December.
    slots = [
        datetime(2026, 12, 21, 6, 30, tzinfo=UTC),
        datetime(2026, 12, 21, 18, 30, tzinfo=UTC),
        datetime(2026, 12, 22, 6, 30, tzinfo=UTC),
        datetime(2026, 12, 22, 18, 30, tzinfo=UTC),
        datetime(2026, 12, 23, 6, 30, tzinfo=UTC),
        datetime(2026, 12, 23, 18, 30, tzinfo=UTC),
        datetime(2026, 12, 24, 6, 30, tzinfo=UTC),
        datetime(2026, 12, 24, 18, 30, tzinfo=UTC),
        datetime(2026, 12, 25, 6, 30, tzinfo=UTC),
        datetime(2026, 12, 25, 18, 30, tzinfo=UTC),
    ]
    results = {
        slot: tracker.owner_orders_list(conn, as_of=slot, owner_messages_dir=msg_dir)
        for slot in slots
    }

    # Messages are counted apart, never inside items or unproven_total.
    assert results[slots[2]]["counts"]["messages_not_looked_at"]["count"] == 1
    assert results[slots[2]]["counts"]["messages_not_looked_at"]["oldest"]["id"] == "MSG-20261221-1015"
    assert all(i["category"] != "not_entered" for i in results[slots[2]]["items"])
    conn.items["C-12599"]["source_ref"] = None
    unmatched = tracker.owner_orders_list(conn, as_of=slots[-1], owner_messages_dir=msg_dir)
    assert unmatched["counts"]["messages_not_looked_at"]["count"] == 2
    assert "MSG-20261221-2350" not in {i["id"] for i in unmatched["items"]}
    # Before 24h elapses after the 14:00Z Dec 21 run, C-12563 is proven (not in red list).
    assert "C-12563" not in [i["id"] for i in results[datetime(2026, 12, 21, 18, 30, tzinfo=UTC)]["items"]]
    assert "C-12563" not in [i["id"] for i in results[datetime(2026, 12, 22, 6, 30, tzinfo=UTC)]["items"]]

    # By evening of 22 December (18:30Z = 28.5h after 14:00Z Dec 21) and every slot through Dec 25,
    # C-12563 MUST be red, MSG-20261221-1015 MUST be counted apart in messages_not_looked_at (never in items),
    # and MSG-20261221-2350 MUST be matched across UTC midnight by C-12599!
    for slot in slots[3:]:
        rep = results[slot]
        by_id = {item["id"]: item for item in rep["items"]}
        assert "C-12563" in by_id, f"C-12563 missing at {slot}"
        assert "standing_proof_stale" in by_id["C-12563"]["red_flags"]
        assert "MSG-20261221-1015" not in by_id
        assert rep["counts"]["messages_not_looked_at"]["count"] == 1
        assert rep["counts"]["messages_not_looked_at"]["oldest"]["id"] == "MSG-20261221-1015"
        assert "messages not looked at for orders: 1, oldest 2026-12-21" in rep["counts"]["owner_line"]
        assert "MSG-20261221-2350" not in by_id, f"cross-midnight message falsely unentered at {slot}"
        assert secret_phrase not in json.dumps(rep)


@pytest.mark.parametrize("path", ["issues/12#note", "pull/34/files"])
def test_summary_withholds_private_github_urls_without_hiding_public_links(monkeypatch, path):
    slugs = {"org/internal": "ops", "org/open": "public"}
    monkeypatch.setattr(tracker, "_fleet_repo_maps", lambda: (set(slugs.values()), slugs))
    for repo in ("INTERNAL", "unlisted"):
        raw = f"Investigate https://GitHub.com/Org/{repo}/{path}"
        summary, withheld = tracker.sanitize_public_order_summary(raw, item_id="C-0001", public_keys={"public"})
        assert withheld and repo not in summary
    public = f"Investigate https://github.com/org/open/{path}"
    assert tracker.sanitize_public_order_summary(public, item_id="C-0001", public_keys={"public"}) == (public, False)


def test_private_github_url_cannot_leak_through_fallback_alias_or_standing_check(monkeypatch):
    monkeypatch.setattr(tracker, "_fleet_repo_maps", lambda: ({"ops"}, {"org/internal": "ops"}))
    now = datetime(2026, 12, 25, tzinfo=UTC)
    conn = _OrderFakeConn(now=now)
    url = "https://github.com/org/internal/pull/42"
    conn.items["C-0001"] = {
        "id": "C-0001", "alias": url, "lane": "test", "kind": "standing_order", "parent_id": None,
        "statement": 'Review "the page"', "source_ref": None, "owner": "tester", "target_utc": None,
        "done_when": "Review complete", "status": "open", "created_utc": now - timedelta(days=5), "updated_utc": now,
    }
    conn.events.append({
        "item_id": "C-0001", "what": tracker.STANDING_CHECK_EVENT, "utc": now,
        "to_value": json.dumps({"check": f"check {url}", "period_hours": 24}),
    })
    report = tracker.owner_orders_list(conn, scan_owner_messages=False)
    assert report["items"][0]["summary_withheld"]
    assert "org/internal" not in json.dumps(report)
    assert "org/internal" not in tracker.format_owner_orders_digest(report)["fleet_body"]


def test_order_listing_reads_the_registry_once_and_still_withholds_every_private_order(monkeypatch):
    """Defect class: one registry file read for each order, so the listing grows slower with every order."""
    reads = []
    monkeypatch.setattr(
        tracker, "_fleet_repo_maps", lambda: reads.append(1) or ({"ops", "public"}, {"org/internal": "ops", "org/open": "public"}),
    )
    monkeypatch.setattr(tracker, "_public_repo_keys", lambda: {"public"})
    now = datetime(2026, 12, 25, tzinfo=UTC)
    conn = _OrderFakeConn(now=now)
    for number, slug in enumerate(("org/internal", "org/open", "org/internal"), start=1):
        ident = f"C-{number:04d}"
        conn.items[ident] = {
            "id": ident, "alias": None, "lane": "test", "kind": "operator_order", "parent_id": None,
            "statement": f"Ship part {number} of https://github.com/{slug}/pull/{number}", "source_ref": None,
            "owner": "tester", "target_utc": None, "done_when": "Merged", "status": "open",
            "created_utc": now - timedelta(days=5), "updated_utc": now,
        }
    report = tracker.owner_orders_list(conn, include_all=True, scan_owner_messages=False)
    assert {item["id"]: item["summary_withheld"] for item in report["items"]} == {
        "C-0001": True, "C-0002": False, "C-0003": True,
    }
    assert len(reads) == 1


def test_order_preview_prepares_public_text_for_the_shown_orders_only(monkeypatch):
    """Defect class: every open order scanned for text that is never shown, or a shown private alias left uncleared."""
    monkeypatch.setattr(tracker, "_fleet_repo_maps", lambda: ({"ops", "public"}, {"org/internal": "ops", "org/open": "public"}))
    monkeypatch.setattr(tracker, "_public_repo_keys", lambda: {"public"})
    prepared = []
    prepare = tracker.sanitize_public_order_summary
    monkeypatch.setattr(tracker, "sanitize_public_order_summary",
                        lambda *args, **kwargs: prepared.append(kwargs["item_id"]) or prepare(*args, **kwargs))
    now = datetime(2026, 12, 25, tzinfo=UTC)
    conn = _OrderFakeConn(now=now)
    aliases = ("plain-alias", "https://github.com/org/internal", "third-alias")
    for number, alias in enumerate(aliases, start=1):
        ident = f"C-{number:04d}"
        conn.items[ident] = {
            "id": ident, "alias": alias, "lane": "test", "kind": "operator_order", "parent_id": None,
            "statement": f"Ship part {number} of the plan", "source_ref": None, "owner": "tester", "target_utc": None,
            "done_when": "Merged", "status": "open", "created_utc": now - timedelta(days=9 - number), "updated_utc": now,
        }
    report = tracker.owner_orders_list(conn, limit=2, scan_owner_messages=False)
    assert [(item["id"], item["alias"], item["summary_withheld"]) for item in report["items"]] == [
        ("C-0001", "plain-alias", False), ("C-0002", None, False),
    ]
    assert prepared == ["C-0001", "C-0002"]
    assert report["counts"]["unproven_total"] == 3


@pytest.mark.parametrize("kind", ["operator_order", "standing_order"])
def test_nonlead_order_covers_one_message_but_unattributed_goal_does_not(tmp_path, kind):
    now = datetime(2026, 12, 25, tzinfo=UTC)
    (tmp_path / "2026-12-24.md").write_text(
        "08:00Z Always check the example page after release.\n"
        "12:00Z Always check the second page after release.\n", encoding="utf-8",
    )
    tracked = [
        {"id": "C-0001", "lane": "other", "kind": kind, "statement": "Verify first page", "source_ref": "MSG-20261224-0800", "created_utc": now - timedelta(hours=16)},
        {"id": "C-0002", "lane": "other", "kind": "goal", "statement": "Verify second page", "created_utc": now - timedelta(hours=12)},
    ]
    missing, _ = tracker._scan_unentered_owner_messages(tmp_path, tracked, now)
    assert [entry["id"] for entry in missing] == ["MSG-20261224-1200"]
    tracked[0]["source_ref"] = "MSG-20261224-1200"
    remaining, _ = tracker._scan_unentered_owner_messages(tmp_path, tracked, now)
    assert [entry["id"] for entry in remaining] == ["MSG-20261224-0800"]


def _watch_item(conn, number, *, kind="operator_order", age=5, **fields):
    ident = f"C-{number:04d}"
    created = conn.now - timedelta(days=age)
    conn.items[ident] = {
        "id": ident, "alias": None, "lane": "cto", "kind": kind, "parent_id": None,
        "statement": f"Inspect release {number}", "source_ref": None, "owner": "claude-cto",
        "target_utc": None, "done_when": "Recorded", "status": "open",
        "created_utc": created, "updated_utc": created, **fields,
    }
    return ident


@pytest.mark.parametrize("kind", ["next_action", "decision", "goal", "blocker", "commitment", "standing_order",
                                  "inflight", "handoff_note"])
def test_cto_order_cannot_hide_behind_kind_or_recorded_goal(kind):
    conn = _OrderFakeConn()
    ident = _watch_item(conn, 1, kind=kind, source_ref="owner MSG-20261215-1100")
    _watch_item(conn, 2, kind="next_action", lane="other")
    _watch_item(conn, 3, kind="handoff_note")
    report = tracker.owner_orders_list(conn, scan_owner_messages=False)
    assert [item["id"] for item in report["items"]] == [ident]
    with pytest.raises(ValueError, match=tracker.ORDER_PROOF_REQUIRED_ERROR):
        tracker.change_status(conn, ident, "done", "Recorded")


@pytest.mark.parametrize("command", ["echo ok", "curl https://example.org || true"])
def test_unsupported_proof_cannot_clear_a_watch_or_permit_close(command):
    conn = _OrderFakeConn()
    ident = _watch_item(conn, 1)
    tracker.record_evidence(conn, ident, "success", command, "ok")
    report = tracker.owner_orders_list(conn, scan_owner_messages=False)
    assert [item["id"] for item in report["items"]] == [ident]
    with pytest.raises(ValueError, match=tracker.ORDER_PROOF_REQUIRED_ERROR):
        tracker.change_status(conn, ident, "done", "Done")
    conn.items[ident]["status"] = "done"  # Already closed under the old evidence rule.
    assert tracker.owner_orders_list(conn, scan_owner_messages=False)["counts"]["unproven_total"] == 1


def test_tampered_receipt_must_not_hide_order_and_valid_run_or_file_can_clear_it():
    conn = _OrderFakeConn()
    for number, (command, output) in enumerate([
        ("gh run view 123", "success"), ("sha256sum page.html", "a" * 64 + "  page.html"),
        ("curl -fsS https://example.org/page", "visible"),
    ], 1):
        ident = _watch_item(conn, number)
        tracker.record_evidence(conn, ident, "verified", command, output)
        row = conn.evidence[-1]
        assert not tracker.qualifying_order_evidence({**row, "excerpt": "different"})
        assert tracker.qualifying_order_evidence(row)
    assert tracker.owner_orders_list(conn, scan_owner_messages=False)["items"] == []


@pytest.mark.parametrize("body", [
    "Sol should look at the new page.", "Sol must read it too.", "Could Sol read it too?",
    "From now on every change must have a second reader before publication.",
])
def test_directive_needs_its_own_reference_even_with_nearby_cto_work(tmp_path, body):
    now = datetime(2026, 12, 25, tzinfo=UTC)
    conn = _OrderFakeConn(now=now)
    (tmp_path / "2026-12-24.md").write_text(f"08:00Z {body}\n", encoding="utf-8")
    nearby = _watch_item(conn, 1, created_utc=now - timedelta(hours=15), statement="Schedule meeting at 08:00Z")
    report = tracker.owner_orders_list(conn, owner_messages_dir=tmp_path)
    assert "MSG-20261224-0800" not in {item["id"] for item in report["items"]}
    assert report["counts"]["messages_not_looked_at"] == {
        "count": 1,
        "oldest": {"id": "MSG-20261224-0800", "since": "2026-12-24T08:00:00Z"},
    }
    assert report["counts"]["unproven_total"] == 1
    assert body not in json.dumps(report)
    conn.items[nearby]["source_ref"] = "MSG-20261224-0800"
    matched = tracker.owner_orders_list(conn, owner_messages_dir=tmp_path)
    assert matched["counts"]["messages_not_looked_at"] == {"count": 0, "oldest": None}
    assert matched["counts"]["dispositions"]["not_entered_owner_messages"] == 0


def test_same_minute_and_old_messages_keep_distinct_names_until_explicitly_tracked(tmp_path):
    now = datetime(2026, 12, 25, tzinfo=UTC)
    (tmp_path / "2026-10-24.md").write_text("08:00Z Check one\n08:00Z Check two\n08:01Z Check three\n")
    missing, _ = tracker._scan_unentered_owner_messages(tmp_path, [], now)
    assert [item["id"] for item in missing] == ["MSG-20261024-0800", "MSG-20261024-0800-2", "MSG-20261024-0801"]
    tracked = [{"id": "C-0001", "lane": "cto", "kind": "decision", "statement": "MSG-20261024-0800-2",
                "created_utc": now}]
    remaining, _ = tracker._scan_unentered_owner_messages(tmp_path, tracked, now)
    assert [item["id"] for item in remaining] == ["MSG-20261024-0800", "MSG-20261024-0801"]


def test_morning_reminder_keeps_oldest_and_each_unanswered_question_even_without_orders(monkeypatch, tmp_path):
    conn = _OrderFakeConn(now=datetime(2026, 12, 25, 6, 30, tzinfo=UTC))
    monkeypatch.setenv(tracker.OWNER_MESSAGES_DIR_ENV, str(tmp_path))
    _watch_item(conn, 1, kind="owner_wait", age=20, lane="other")
    _watch_item(conn, 2, kind="owner_wait", age=3)
    _watch_item(conn, 3, kind="owner_wait", status="done")
    first = tracker.owner_orders_digest(conn, slot="morning")
    line = first["digest"]["fleet_body"].splitlines()[0]
    assert "C-0001" in line and "2026-12-05" in line and "C-0002" in line and "2026-12-22" in line
    assert "C-0003" not in line and first["counts"]["unproven_total"] == 0
    _watch_item(conn, 4, age=10)
    _watch_item(conn, 5, age=5, status="blocked")
    second = tracker.owner_orders_digest(conn, slot="morning")
    line = second["digest"]["fleet_body"].splitlines()[0]
    assert "C-0004" in line and "2026-12-15" in line and second["counts"]["unproven_total"] == 2
    assert "C-0001" not in tracker.owner_orders_digest(conn, slot="evening")["digest"]["fleet_body"]


def test_first_standing_period_stays_visible_without_a_premature_overdue_alarm():
    conn = _OrderFakeConn()
    ident = _watch_item(conn, 1, kind="standing_order", age=0, statement="Check the report every morning")
    conn.events.append({
        "item_id": ident, "what": tracker.STANDING_CHECK_EVENT, "utc": conn.now,
        "to_value": json.dumps({"check": "verify reports", "period_hours": 24}),
    })
    report = tracker.owner_orders_list(conn, scan_owner_messages=False)
    assert report["items"][0]["id"] == ident
    assert report["counts"]["dispositions"]["red_standing_steps"] == 0
    conn.now += timedelta(hours=24)
    due = tracker.owner_orders_list(conn, scan_owner_messages=False)
    assert due["items"][0]["id"] == ident and "standing_proof_missing" in due["items"][0]["red_flags"]


def test_false_success_or_help_cannot_qualify_as_a_run_or_page_receipt():
    conn = _OrderFakeConn()
    for command in ("gh run view 123 --version", "curl https://api.github.com/repos/example/site/pulls/9"):
        tracker.record_evidence(conn, "C-0001", "checked", command, "ok")
        assert not tracker.qualifying_order_evidence(conn.evidence[-1])


def test_handoff_inventory_cannot_consume_unentered_messages(tmp_path):
    conn = _OrderFakeConn()
    (tmp_path / "2026-12-20.md").write_text("09:10Z Check one\n10:00Z Check two\n")
    names = ["MSG-20261220-0910", "MSG-20261220-1000"]
    note = _watch_item(conn, 1, kind="handoff_note", status="done", statement="Unentered " + ", ".join(names))
    report = tracker.owner_orders_list(conn, owner_messages_dir=tmp_path, include_all=True)
    assert report["items"] == []
    assert report["counts"]["messages_not_looked_at"] == {
        "count": 2,
        "oldest": {"id": names[0], "since": "2026-12-20T09:10:00Z"},
    }
    conn.items[note]["source_ref"] = names[0]
    linked = tracker.owner_orders_list(conn, owner_messages_dir=tmp_path, include_all=True)
    assert {row["id"] for row in linked["items"]} == {note}
    assert linked["counts"]["messages_not_looked_at"] == {
        "count": 1,
        "oldest": {"id": names[1], "since": "2026-12-20T10:00:00Z"},
    }


def test_learning_ledger_closes_without_mistaking_an_internal_correction_for_a_directive():
    conn = _OrderFakeConn(now=datetime(2026, 12, 26, 11, 0, tzinfo=UTC))
    ident = _watch_item(conn, 1, kind="commitment", alias="ML-example")
    tracker.record_evidence(conn, ident, "landed", "gh pr view 9 --json state,mergeCommit", "MERGED abc1234")
    tracker.change_status(conn, ident, "done", "Fixed")
    assert tracker.owner_orders_list(conn, scan_owner_messages=False)["items"] == []
    conn.items[ident]["source_ref"] = "MSG-20261220-0300"
    assert tracker.owner_orders_list(conn, scan_owner_messages=False)["items"][0]["id"] == ident


def test_run_receipt_with_repository_and_output_flags_after_id_is_not_lost():
    conn = _OrderFakeConn()
    ident = _watch_item(conn, 1)
    tracker.record_evidence(conn, ident, "run succeeded", "gh run view 55 -R org/repo --json conclusion --jq .conclusion", "success")
    tracker.change_status(conn, ident, "done", "verified")
    assert conn.items[ident]["status"] == "done"


def test_real_order_without_issue_stays_red_while_messages_and_pre_3536_done_count_apart(tmp_path):
    """Defect class: real open order without an issue stops being red, messages inflate open orders, or pre-#3536 done leaks into headline (#3539 AC-01/AC-02)."""
    now = datetime(2026, 12, 28, 16, 0, tzinfo=UTC)
    conn = _OrderFakeConn(now=now)
    (tmp_path / "2026-12-20.md").write_text("09:00Z Please check the menu spacing.\n10:00Z Also fix footer text.\n", encoding="utf-8")

    # 1. Real open order without an issue -> MUST stay red in items and unproven_total.
    open_no_issue = _watch_item(conn, 1, age=6, statement="Fix the footer link on the landing page")

    # 2. Entry finished BEFORE #3536 merge (2026-12-25T12:20:12Z) without qualifying proof -> counted apart.
    old_done = _watch_item(conn, 2, age=10, status="done", statement="Older completed cleanup")
    conn.events.append({
        "item_id": old_done, "what": "status", "to_value": "done", "reason": "done before #3536",
        "utc": tracker.ORDER_PROOF_RULE_MERGED_UTC - timedelta(minutes=5),
    })

    report = tracker.owner_orders_list(conn, owner_messages_dir=tmp_path, include_all=True)
    counts = report["counts"]
    disp = counts["dispositions"]

    assert [item["id"] for item in report["items"]] == [open_no_issue]
    assert "missing_issue" in report["items"][0]["red_flags"]
    assert counts["unproven_total"] == 1
    assert counts["oldest"] == {"id": open_no_issue, "since": report["items"][0]["created_utc"]}
    assert counts["messages_not_looked_at"] == {
        "count": 2,
        "oldest": {"id": "MSG-20261220-0900", "since": "2026-12-20T09:00:00Z"},
    }
    assert disp["finished_without_later_proof"] == 1
    assert disp["not_entered_owner_messages"] == 0
    assert "1 open order" in counts["owner_line"]
    assert "messages not looked at for orders: 2, oldest 2026-12-20" in counts["owner_line"]
    assert "finished without the later proof: 1" in counts["owner_line"]


def test_finished_order_after_3536_without_proof_stays_red_including_reclosed_entry():
    """Defect class: entry finished on or after #3536 without qualifying proof is hidden from red orders (#3539 AC-02)."""
    now = datetime(2026, 12, 28, 16, 0, tzinfo=UTC)
    conn = _OrderFakeConn(now=now)

    # Closed strictly before #3536 -> apart.
    pre_id = _watch_item(conn, 1, age=10, status="done", statement="Finished before rule merge")
    conn.events.append({
        "item_id": pre_id, "what": "status", "to_value": "done", "reason": "legacy close",
        "utc": tracker.ORDER_PROOF_RULE_MERGED_UTC - timedelta(seconds=1),
    })

    # Closed exactly at #3536 merge -> STAYS RED.
    at_id = _watch_item(conn, 2, age=8, status="done", statement="Finished at rule merge without proof")
    conn.events.append({
        "item_id": at_id, "what": "status", "to_value": "done", "reason": "closed at merge",
        "utc": tracker.ORDER_PROOF_RULE_MERGED_UTC,
    })

    # Closed after #3536 without proof -> STAYS RED.
    post_id = _watch_item(conn, 3, age=2, status="done", statement="Finished after rule merge without proof")
    conn.events.append({
        "item_id": post_id, "what": "status", "to_value": "done", "reason": "closed after merge",
        "utc": tracker.ORDER_PROOF_RULE_MERGED_UTC + timedelta(hours=4),
    })

    # Closed before #3536, reopened and re-closed after #3536 without proof -> STAYS RED.
    reclosed_id = _watch_item(conn, 4, age=12, status="done", statement="Reclosed after rule merge without proof")
    conn.events.extend([
        {"item_id": reclosed_id, "what": "status", "to_value": "done", "reason": "old close", "utc": tracker.ORDER_PROOF_RULE_MERGED_UTC - timedelta(days=2)},
        {"item_id": reclosed_id, "what": "status", "to_value": "open", "reason": "reopened", "utc": tracker.ORDER_PROOF_RULE_MERGED_UTC + timedelta(hours=1)},
        {"item_id": reclosed_id, "what": "status", "to_value": "done", "reason": "reclosed", "utc": tracker.ORDER_PROOF_RULE_MERGED_UTC + timedelta(hours=2)},
    ])

    report = tracker.owner_orders_list(conn, include_all=True, scan_owner_messages=False)
    listed_ids = {item["id"] for item in report["items"]}
    assert listed_ids == {at_id, post_id, reclosed_id}
    assert pre_id not in listed_ids
    assert report["counts"]["unproven_total"] == 3
    assert report["counts"]["dispositions"]["finished_without_later_proof"] == 1


@pytest.mark.parametrize(
    ("bad_line", "operator_ref", "err_match"),
    [
        ("C-9999\tPAST\tNo longer applies\t\t", "yes of 2026-12-28 16:09Z", "unknown item id"),
        ("C-0002\tPAST\t\t\t", "yes of 2026-12-28 16:09Z", "missing reason"),
        ("C-0002\tOPEN\tStill needed\t\t", "yes of 2026-12-28 16:09Z", "OPEN requires an issue"),
        ("C-0002\tBOGUS\tInvalid verdict\t\t", "yes of 2026-12-28 16:09Z", "invalid verdict"),
        ("C-0002\tREPLACED\tSuperseded\tC-9998\t", "yes of 2026-12-28 16:09Z", "unknown replacement id"),
        ("C-0002\tREPLACED\tSelf replace\tC-0002\t", "yes of 2026-12-28 16:09Z", "cannot replace itself"),
        ("C-0001\tPAST\tDuplicate entry\t\t", "yes of 2026-12-28 16:09Z", "duplicate item id"),
        ("C-0002\tPAST\tMissing operator ref\t\t", None, "--operator-ref"),
        ("C-0002\tONLY_TWO_COLS", "yes of 2026-12-28 16:09Z", "3 to 5 tab-separated columns"),
    ],
)
def test_owner_orders_apply_refuses_entire_file_on_one_bad_line_without_partial_writes(
    tmp_path, monkeypatch, capsys, bad_line, operator_ref, err_match,
):
    """Defect class: a TSV file with one bad line is applied in part instead of refusing the whole file atomically (#3539 AC-02)."""
    conn = _OrderFakeConn(now=datetime(2026, 12, 28, 16, 0, tzinfo=UTC))
    monkeypatch.setattr(tracker, "connect", lambda: conn)
    monkeypatch.setattr(tracker, "_fleet_repo_maps", lambda: ({"machinery"}, {"agentic-machinery/machinery": "machinery"}))
    _watch_item(conn, 1, statement="First valid order")
    _watch_item(conn, 2, statement="Second valid order")

    tsv = tmp_path / "batch.tsv"
    tsv.write_text(f"C-1\tHOLDS\tStanding policy rule\t\t\n{bad_line}\n", encoding="utf-8")

    argv = ["owner-orders", "apply", str(tsv), "--apply"]
    if operator_ref is not None:
        argv.extend(["--operator-ref", operator_ref])
    assert tracker.main(argv) == 2
    assert err_match in capsys.readouterr().err
    # Neither C-0001 nor C-0002 was modified in part.
    assert conn.items["C-0001"]["kind"] == "operator_order"
    assert conn.items["C-0001"]["status"] == "open"
    assert conn.items["C-0002"]["status"] == "open"
    assert conn.events == []
    assert conn.links == []


def test_owner_orders_apply_trial_writes_nothing_apply_sets_each_verdict_and_reopen_restores(
    tmp_path, monkeypatch, capsys,
):
    """Defect class: trial mode mutates DB, verdicts write wrong state, UNKNOWN mutates, or one-command reopen fails (#3539 AC-03)."""
    conn = _OrderFakeConn(now=datetime(2026, 12, 28, 16, 0, tzinfo=UTC))
    monkeypatch.setattr(tracker, "connect", lambda: conn)
    monkeypatch.setattr(tracker, "_fleet_repo_maps", lambda: ({"machinery"}, {"agentic-machinery/machinery": "machinery"}))
    for n in range(1, 8):
        _watch_item(conn, n, statement=f"Synthetic order {n}", status="blocked" if n == 1 else "open")

    tsv = tmp_path / "triage.tsv"
    tsv.write_text(
        "C-1\tHOLDS\tKeep this policy active\t\t\n"
        "C-2\tREPLACED\tSuperseded by newer rule\tC-7\t\n"
        "C-3\tDOUBLE\tDuplicate of C-7\tC-7\t\n"
        "C-4\tPAST\tOne-time work already obsolete\t\t\n"
        "C-5\tOPEN\tStill active work\t\tmachinery#3539\n"
        "C-6\tUNKNOWN\tNeeds further inspection\t\t\n",
        encoding="utf-8",
    )

    # 1. Default trial mode writes nothing.
    assert tracker.main(["owner-orders", "apply", str(tsv), "--operator-ref", "yes of 2026-12-28 16:09Z"]) == 0
    trial = json.loads(capsys.readouterr().out)
    assert trial["schema"] == tracker.OWNER_ORDERS_APPLY_SCHEMA_VERSION
    assert trial["mode"] == "trial"
    assert trial["applied"] is False
    assert trial["total"] == 6
    assert trial["changed"] == 5
    assert trial["unchanged"] == 1
    assert conn.events == []
    assert conn.links == []
    assert conn.items["C-0001"]["status"] == "blocked"
    assert all(conn.items[f"C-{n:04d}"]["status"] == "open" for n in range(2, 8))

    # 2. --apply updates each verdict in one transaction.
    assert tracker.main(["owner-orders", "apply", str(tsv), "--operator-ref", "yes of 2026-12-28 16:09Z", "--apply"]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["mode"] == "apply"
    assert applied["applied"] is True
    assert conn.items["C-0001"]["kind"] == "standing_order"
    assert conn.items["C-0001"]["status"] == "open"
    assert conn.items["C-0002"]["status"] == "dropped"
    assert conn.items["C-0003"]["status"] == "dropped"
    assert conn.items["C-0004"]["status"] == "dropped"
    assert conn.items["C-0005"]["status"] == "open"
    assert any(l["item_id"] == "C-0005" and l["kind"] == "issue" and l["ref"] == "machinery#3539" for l in conn.links)
    # UNKNOWN changed nothing.
    assert conn.items["C-0006"]["status"] == "open"
    assert conn.items["C-0006"]["kind"] == "operator_order"
    assert not any(e["item_id"] == "C-0006" for e in conn.events)

    # Open list now holds only C-0005 (OPEN), C-0006 (UNKNOWN), and C-0007 (untouched); HOLDS is apart.
    after = tracker.owner_orders_list(conn, include_all=True, scan_owner_messages=False)
    assert {item["id"] for item in after["items"]} == {"C-0005", "C-0006", "C-0007"}
    assert after["counts"]["dispositions"]["standing_rules_apart"] == 1
    c5 = next(item for item in after["items"] if item["id"] == "C-0005")
    assert c5["issues"] == ["machinery#3539"]
    assert "missing_issue" not in c5["red_flags"]

    # Repeating --apply on the same file is idempotent (0 changes, 0 new events).
    ev_count_after_apply = len(conn.events)
    assert tracker.main(["owner-orders", "apply", str(tsv), "--operator-ref", "yes of 2026-12-28 16:09Z", "--apply"]) == 0
    retry_out = json.loads(capsys.readouterr().out)
    assert retry_out["changed"] == 0
    assert retry_out["unchanged"] == 6
    assert len(conn.events) == ev_count_after_apply

    # 3. One command reopens a closed entry (C-0004) and a HOLDS entry (C-0001).
    conn.now += timedelta(minutes=1)
    assert tracker.main(["status", "C-0004", "open", "--reason", "Reopened after review"]) == 0
    capsys.readouterr()
    assert tracker.main(["status", "C-0001", "open", "--reason", "Needs active rework"]) == 0
    capsys.readouterr()
    reopened = tracker.owner_orders_list(conn, include_all=True, scan_owner_messages=False)
    assert {item["id"] for item in reopened["items"]} == {"C-0001", "C-0004", "C-0005", "C-0006", "C-0007"}
    assert reopened["counts"]["dispositions"]["standing_rules_apart"] == 0


def test_message_no_order_verdict_removes_message_without_modifying_file_or_echoing_text(
    tmp_path, monkeypatch, capsys,
):
    """Defect class: NO_ORDER fails to remove message from count, writes in trial mode, edits message file, or leaks message words (#3539 AC-01/AC-02/AC-03)."""
    conn = _OrderFakeConn(now=datetime(2026, 12, 28, 16, 0, tzinfo=UTC))
    monkeypatch.setattr(tracker, "connect", lambda: conn)
    monkeypatch.setattr(tracker, "_fleet_repo_maps", lambda: ({"machinery"}, {"agentic-machinery/machinery": "machinery"}))

    msg_dir = tmp_path / "owner-messages"
    msg_dir.mkdir()
    secret_phrase = "invented-canary-blue-lantern-7419"
    msg_file = msg_dir / "2026-12-20.md"
    original_bytes = (
        f"09:10Z Should we keep {secret_phrase} in the fixture?\n"
        "10:25Z Check the second synthetic fixture.\n"
    ).encode()
    msg_file.write_bytes(original_bytes)

    before = tracker.owner_orders_list(conn, owner_messages_dir=msg_dir, include_all=True)
    assert before["counts"]["messages_not_looked_at"] == {
        "count": 2,
        "oldest": {"id": "MSG-20261220-0910", "since": "2026-12-20T09:10:00Z"},
    }

    tsv = tmp_path / "msg_verdicts.tsv"
    tsv.write_text("MSG-20261220-0910\tNO_ORDER\tShort answer in chat\n", encoding="utf-8")

    # Trial mode validates without creating the anchor item or recording any event.
    assert tracker.main([
        "owner-orders", "apply", str(tsv),
        "--operator-ref", "yes of 2026-12-28 16:09Z",
        "--owner-messages-dir", str(msg_dir),
    ]) == 0
    trial_raw = capsys.readouterr().out
    assert secret_phrase not in trial_raw
    trial = json.loads(trial_raw)
    assert trial["mode"] == "trial"
    assert trial["applied"] is False
    assert trial["changed"] == 1
    assert trial["counts"]["NO_ORDER"] == 1
    assert conn.items == {}
    assert conn.events == []

    # Apply records NO_ORDER via tracker event on dropped anchor without editing the message file.
    assert tracker.main([
        "owner-orders", "apply", str(tsv),
        "--operator-ref", "yes of 2026-12-28 16:09Z",
        "--owner-messages-dir", str(msg_dir),
        "--apply",
    ]) == 0
    apply_raw = capsys.readouterr().out
    assert secret_phrase not in apply_raw
    applied = json.loads(apply_raw)
    assert applied["mode"] == "apply"
    assert applied["applied"] is True
    assert applied["changed"] == 1
    assert applied["entries"][0]["id"] == "MSG-20261220-0910"
    assert applied["entries"][0]["verdict"] == "NO_ORDER"
    assert applied["entries"][0]["entry_id"] is None
    assert msg_file.read_bytes() == original_bytes
    assert secret_phrase not in json.dumps(conn.events, default=str)
    assert secret_phrase not in json.dumps(conn.items, default=str)

    # Anchor item stays dropped so it never enters active orders or tracker counts.
    anchor = next(item for item in conn.items.values() if item.get("alias") == tracker.OWNER_MESSAGE_VERDICTS_ALIAS)
    assert anchor["status"] == "dropped"
    assert tracker.main(["status", tracker.OWNER_MESSAGE_VERDICTS_ALIAS, "open", "--reason", "try reopen"]) == 2
    capsys.readouterr()

    after = tracker.owner_orders_list(conn, owner_messages_dir=msg_dir, include_all=True)
    assert after["counts"]["unproven_total"] == 0
    assert after["counts"]["messages_not_looked_at"] == {
        "count": 1,
        "oldest": {"id": "MSG-20261220-1025", "since": "2026-12-20T10:25:00Z"},
    }

    # Unreviewed messages command lists only the remaining message ID and never owner words.
    assert tracker.main(["owner-orders", "messages", "--json", "--owner-messages-dir", str(msg_dir)]) == 0
    msgs_raw = capsys.readouterr().out
    assert secret_phrase not in msgs_raw
    msgs_out = json.loads(msgs_raw)
    assert [m["id"] for m in msgs_out["messages"]] == ["MSG-20261220-1025"]

    # Re-applying the same file is idempotent.
    ev_count = len(conn.events)
    assert tracker.main([
        "owner-orders", "apply", str(tsv),
        "--operator-ref", "yes of 2026-12-28 16:09Z",
        "--owner-messages-dir", str(msg_dir),
        "--apply",
    ]) == 0
    repeat = json.loads(capsys.readouterr().out)
    assert repeat["changed"] == 0
    assert repeat["unchanged"] == 1
    assert len(conn.events) == ev_count


def test_message_entered_verdict_removes_message_and_links_to_existing_entry(
    tmp_path, monkeypatch, capsys,
):
    """Defect class: ENTERED verdict fails to exclude message or link it to the existing tracker entry (#3539 AC-01/AC-02/AC-03)."""
    conn = _OrderFakeConn(now=datetime(2026, 12, 28, 16, 0, tzinfo=UTC))
    monkeypatch.setattr(tracker, "connect", lambda: conn)
    monkeypatch.setattr(tracker, "_fleet_repo_maps", lambda: ({"machinery"}, {"agentic-machinery/machinery": "machinery"}))
    entry_id = _watch_item(conn, 1, statement="Synthetic tracked widget order")

    msg_dir = tmp_path / "owner-messages"
    msg_dir.mkdir()
    secret_phrase = "invented-canary-amber-bridge-3321"
    msg_file = msg_dir / "2026-12-20.md"
    original_bytes = (
        f"09:10Z Fix {secret_phrase} in the sample page.\n"
        "09:10Z Please check the second message in the same minute.\n"
    ).encode()
    msg_file.write_bytes(original_bytes)

    tsv = tmp_path / "entered.tsv"
    tsv.write_text("MSG-20261220-0910-2\tENTERED\tAlready tracked as C-1\tC-1\n", encoding="utf-8")

    # ENTERED links to an existing entry (and works without --operator-ref, like OPEN/HOLDS).
    assert tracker.main(["owner-orders", "apply", str(tsv), "--owner-messages-dir", str(msg_dir), "--apply"]) == 0
    raw = capsys.readouterr().out
    assert secret_phrase not in raw
    out = json.loads(raw)
    assert out["applied"] is True
    assert out["changed"] == 1
    assert out["entries"][0]["id"] == "MSG-20261220-0910-2"
    assert out["entries"][0]["verdict"] == "ENTERED"
    assert out["entries"][0]["entry_id"] == entry_id
    assert msg_file.read_bytes() == original_bytes

    # The verdict event is recorded directly on the linked tracker entry and visible in `show`.
    assert tracker.main(["show", entry_id]) == 0
    shown = json.loads(capsys.readouterr().out)
    verdict_events = [e for e in shown["event"] if e["what"] == tracker.OWNER_MESSAGE_VERDICT_EVENT]
    assert len(verdict_events) == 1
    payload = json.loads(verdict_events[0]["to_value"])
    assert payload["message_id"] == "MSG-20261220-0910-2"
    assert payload["verdict"] == "ENTERED"
    assert payload["entry_id"] == entry_id
    assert secret_phrase not in json.dumps(shown, default=str)

    # Message is out of messages_not_looked_at while the other message in the same minute remains.
    after = tracker.owner_orders_list(conn, owner_messages_dir=msg_dir, include_all=True)
    assert after["counts"]["messages_not_looked_at"] == {
        "count": 1,
        "oldest": {"id": "MSG-20261220-0910", "since": "2026-12-20T09:10:00Z"},
    }


def test_message_counts_again_when_text_changes_after_verdict(tmp_path, monkeypatch, capsys):
    """Defect class: message whose text changed after NO_ORDER or ENTERED stays hidden instead of counting again (#3539 AC-02)."""
    conn = _OrderFakeConn(now=datetime(2026, 12, 28, 16, 0, tzinfo=UTC))
    monkeypatch.setattr(tracker, "connect", lambda: conn)
    monkeypatch.setattr(tracker, "_fleet_repo_maps", lambda: ({"machinery"}, {"agentic-machinery/machinery": "machinery"}))
    _watch_item(conn, 1, statement="Synthetic tracked entry")

    msg_dir = tmp_path / "owner-messages"
    msg_dir.mkdir()
    msg_file = msg_dir / "2026-12-20.md"
    msg_file.write_text(
        "09:00Z Should we keep synthetic draft alpha?\n"
        "10:00Z Fix synthetic draft beta.\n",
        encoding="utf-8",
    )

    tsv = tmp_path / "both.tsv"
    tsv.write_text(
        "MSG-20261220-0900\tNO_ORDER\tShort question only\n"
        "MSG-20261220-1000\tENTERED\tTracked in C-1\tC-1\n",
        encoding="utf-8",
    )
    assert tracker.main([
        "owner-orders", "apply", str(tsv),
        "--operator-ref", "yes of 2026-12-28 16:09Z",
        "--owner-messages-dir", str(msg_dir),
        "--apply",
    ]) == 0
    capsys.readouterr()

    # Both messages are excluded while unchanged.
    clean = tracker.owner_orders_list(conn, owner_messages_dir=msg_dir, include_all=True)
    assert clean["counts"]["messages_not_looked_at"] == {"count": 0, "oldest": None}

    # Edit BOTH messages' text in the file: checksum mismatch makes both count again!
    edited_phrase = "invented-canary-edited-crimson-9091"
    msg_file.write_text(
        f"09:00Z Must fix {edited_phrase} before release.\n"
        "10:00Z Fix synthetic draft beta and also add header tests.\n",
        encoding="utf-8",
    )
    changed = tracker.owner_orders_list(conn, owner_messages_dir=msg_dir, include_all=True)
    assert changed["counts"]["messages_not_looked_at"] == {
        "count": 2,
        "oldest": {"id": "MSG-20261220-0900", "since": "2026-12-20T09:00:00Z"},
    }

    assert tracker.main(["owner-orders", "verdicts", "--json", "--owner-messages-dir", str(msg_dir)]) == 0
    verdicts_raw = capsys.readouterr().out
    assert edited_phrase not in verdicts_raw
    verdicts = json.loads(verdicts_raw)
    assert verdicts["total"] == 2
    assert {v["message_id"]: v["state"] for v in verdicts["verdicts"]} == {
        "MSG-20261220-0900": "text_changed",
        "MSG-20261220-1000": "text_changed",
    }


def test_message_verdicts_can_be_listed_and_taken_back_in_one_command(tmp_path, monkeypatch, capsys):
    """Defect class: message verdicts cannot be listed or taken back in one command so the message counts again (#3539 AC-02)."""
    conn = _OrderFakeConn(now=datetime(2026, 12, 28, 16, 0, tzinfo=UTC))
    monkeypatch.setattr(tracker, "connect", lambda: conn)
    monkeypatch.setattr(tracker, "_fleet_repo_maps", lambda: ({"machinery"}, {"agentic-machinery/machinery": "machinery"}))
    _watch_item(conn, 1, statement="Synthetic tracked entry")

    msg_dir = tmp_path / "owner-messages"
    msg_dir.mkdir()
    secret_phrase = "invented-canary-silver-compass-5512"
    (msg_dir / "2026-12-20.md").write_text(
        f"09:00Z Should we skip {secret_phrase}?\n"
        "10:00Z Check synthetic panel width.\n",
        encoding="utf-8",
    )

    tsv = tmp_path / "triage.tsv"
    tsv.write_text(
        "MSG-20261220-0900\tNO_ORDER\tShort reply\n"
        "MSG-20261220-1000\tENTERED\tLinked to C-1\tC-1\n",
        encoding="utf-8",
    )
    assert tracker.main([
        "owner-orders", "apply", str(tsv),
        "--operator-ref", "yes of 2026-12-28 16:09Z",
        "--owner-messages-dir", str(msg_dir),
        "--apply",
    ]) == 0
    capsys.readouterr()

    # List verdicts (both text and JSON).
    assert tracker.main(["owner-orders", "verdicts", "--owner-messages-dir", str(msg_dir)]) == 0
    text_out = capsys.readouterr().out
    assert "MSG-20261220-0900 NO_ORDER active" in text_out
    assert "MSG-20261220-1000 ENTERED C-0001 active" in text_out
    assert secret_phrase not in text_out

    assert tracker.main(["owner-orders", "verdicts", "--json", "--owner-messages-dir", str(msg_dir)]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["schema"] == tracker.OWNER_MESSAGE_VERDICTS_SCHEMA_VERSION
    assert listed["total"] == 2

    # Take back NO_ORDER in one command -> message immediately counts again.
    conn.now += timedelta(minutes=1)
    assert tracker.main([
        "owner-orders", "retract-verdict", "MSG-20261220-0900",
        "--reason", "Re-read as a real order",
    ]) == 0
    retracted_no = json.loads(capsys.readouterr().out)
    assert retracted_no["retracted"] is True
    assert retracted_no["previous_verdict"] == "NO_ORDER"
    assert retracted_no["previous_entry_id"] is None

    mid = tracker.owner_orders_list(conn, owner_messages_dir=msg_dir, include_all=True)
    assert mid["counts"]["messages_not_looked_at"] == {
        "count": 1,
        "oldest": {"id": "MSG-20261220-0900", "since": "2026-12-20T09:00:00Z"},
    }

    # Take back ENTERED in one command -> both messages count again.
    conn.now += timedelta(minutes=1)
    assert tracker.main([
        "owner-orders", "retract-verdict", "MSG-20261220-1000",
        "--reason", "Wrong entry link",
    ]) == 0
    retracted_ent = json.loads(capsys.readouterr().out)
    assert retracted_ent["retracted"] is True
    assert retracted_ent["previous_verdict"] == "ENTERED"
    assert retracted_ent["previous_entry_id"] == "C-0001"

    restored = tracker.owner_orders_list(conn, owner_messages_dir=msg_dir, include_all=True)
    assert restored["counts"]["messages_not_looked_at"]["count"] == 2

    # Default verdicts list is now empty; --all includes the retracted history.
    assert tracker.main(["owner-orders", "verdicts", "--json", "--owner-messages-dir", str(msg_dir)]) == 0
    assert json.loads(capsys.readouterr().out)["verdicts"] == []
    assert tracker.main(["owner-orders", "verdicts", "--all", "--json", "--owner-messages-dir", str(msg_dir)]) == 0
    all_v = json.loads(capsys.readouterr().out)["verdicts"]
    assert {v["message_id"]: v["state"] for v in all_v} == {
        "MSG-20261220-0900": "retracted",
        "MSG-20261220-1000": "retracted",
    }

    # Retracting a message with no active verdict fails cleanly with exit 2.
    assert tracker.main(["owner-orders", "retract-verdict", "MSG-20261220-0900", "--reason", "Already undone"]) == 2
    assert "no active verdict" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("bad_line", "operator_ref", "err_match"),
    [
        ("MSG-20261220-2359\tNO_ORDER\tUnknown message id", "yes of 2026-12-28 16:09Z", "unknown message id"),
        ("MSG-20261220-0900\tENTERED\tMissing entry column\t", "yes of 2026-12-28 16:09Z", "ENTERED requires an existing tracker entry id"),
        ("MSG-20261220-0900\tENTERED\tMissing entry\tC-9999", "yes of 2026-12-28 16:09Z", "unknown entry id"),
        ("MSG-20261220-0900\tNO_ORDER\tMissing operator ref", None, "--operator-ref"),
        ("MSG-20261220-0900\tNO_ORDER\tnone", "yes of 2026-12-28 16:09Z", "reason must explain"),
        ("MSG-20261220-0900\tNO_ORDER\tUnexpected col4\tC-1", "yes of 2026-12-28 16:09Z", "entry id is only allowed for ENTERED"),
        ("MSG-20261220-0900\tNO_ORDER\tUnexpected issue\t\tmachinery#3539", "yes of 2026-12-28 16:09Z", "issue column is not used"),
        ("MSG-20261220-0900\tPAST\tWrong verdict for message", "yes of 2026-12-28 16:09Z", "invalid verdict for message id"),
        ("C-1\tNO_ORDER\tWrong verdict for item", "yes of 2026-12-28 16:09Z", "invalid verdict"),
        ("MSG-20261220-1000\tNO_ORDER\tDuplicate message line", "yes of 2026-12-28 16:09Z", "duplicate message id"),
    ],
)
def test_owner_orders_apply_refuses_bad_message_lines_atomically(
    tmp_path, monkeypatch, capsys, bad_line, operator_ref, err_match,
):
    """Defect class: a batch file with one bad message line writes earlier valid order or message lines in part (#3539 AC-01/AC-05)."""
    conn = _OrderFakeConn(now=datetime(2026, 12, 28, 16, 0, tzinfo=UTC))
    monkeypatch.setattr(tracker, "connect", lambda: conn)
    monkeypatch.setattr(tracker, "_fleet_repo_maps", lambda: ({"machinery"}, {"agentic-machinery/machinery": "machinery"}))
    _watch_item(conn, 1, statement="First valid order")
    _watch_item(conn, 2, statement="Second valid order")

    msg_dir = tmp_path / "owner-messages"
    msg_dir.mkdir()
    secret_phrase = "invented-canary-cobalt-ridge-8841"
    (msg_dir / "2026-12-20.md").write_text(
        f"09:00Z Check {secret_phrase}.\n"
        "10:00Z Check synthetic footer alignment.\n",
        encoding="utf-8",
    )

    tsv = tmp_path / "mixed_bad.tsv"
    tsv.write_text(
        "C-2\tHOLDS\tValid standing policy\n"
        "MSG-20261220-1000\tENTERED\tValid entered message\tC-1\n"
        f"{bad_line}\n",
        encoding="utf-8",
    )
    argv = ["owner-orders", "apply", str(tsv), "--owner-messages-dir", str(msg_dir), "--apply"]
    if operator_ref is not None:
        argv.extend(["--operator-ref", operator_ref])
    assert tracker.main(argv) == 2
    err = capsys.readouterr().err
    assert err_match in err
    assert secret_phrase not in err
    # Whole file refused: neither C-0002 nor MSG-20261220-1000 was modified and no anchor was created.
    assert conn.items["C-0002"]["kind"] == "operator_order"
    assert conn.items["C-0002"]["status"] == "open"
    assert set(conn.items) == {"C-0001", "C-0002"}
    assert conn.events == []
    assert conn.links == []


def test_owner_orders_list_legacy_done_returns_exact_pre_3536_finished_entries(monkeypatch, capsys):
    """Defect class: --legacy-done fails to list the exact pre-#3536 finished entries behind finished_without_later_proof (#3539 AC-04)."""
    now = datetime(2026, 12, 28, 16, 0, tzinfo=UTC)
    conn = _OrderFakeConn(now=now)
    monkeypatch.setattr(tracker, "connect", lambda: conn)
    _watch_item(conn, 1, age=5, statement="Open synthetic order")
    pre_id = _watch_item(conn, 2, age=10, status="done", statement="Pre-rule synthetic done order")
    conn.events.append({
        "item_id": pre_id, "actor": "a", "what": "status", "to_value": "done", "reason": "legacy",
        "utc": tracker.ORDER_PROOF_RULE_MERGED_UTC - timedelta(hours=2),
    })
    post_id = _watch_item(conn, 3, age=2, status="done", statement="Post-rule synthetic done order")
    conn.events.append({
        "item_id": post_id, "actor": "a", "what": "status", "to_value": "done", "reason": "recent",
        "utc": tracker.ORDER_PROOF_RULE_MERGED_UTC + timedelta(hours=2),
    })

    assert tracker.main(["owner-orders", "list", "--legacy-done", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [item["id"] for item in out["items"]] == [pre_id]
    assert out["counts"]["dispositions"]["finished_without_later_proof"] == 1
    assert out["counts"]["unproven_total"] == 2
    assert out["counts"]["shown"] == 1
    assert out["counts"]["overflow"] == 0

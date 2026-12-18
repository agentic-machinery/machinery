"""Public CLI behavior against synthetic tables and task records."""

from __future__ import annotations

import argparse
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

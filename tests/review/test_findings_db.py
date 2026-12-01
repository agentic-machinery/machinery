"""The findings database (#8430 R2b-A): schema, lossless rows, settle items, budgets, parameters."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
import yaml

from lu_machinery.review import findings_db as db

FINDING = {
    "id": "F-01",
    "status": "active",
    "locations": [{"tab": "urok", "quote": "q"}],
    "dimension": "language",
    "sub_dimension": "calque",
    "severity": "MINOR",
    "claim": "A claim.",
    "unsupported_by_source": {
        "searches": [{"receipt": "r-1", "outcome": "no_hits"}, {"receipt": "r-2", "outcome": "hits_but_no_support"}]
    },
    "could_be_a_gate": "yes - a script could look it up",
}


def attempt_row(**overrides) -> dict:
    row = {
        "review_id": "R1",
        "attempt_id": "A1",
        "kind": "lesson",
        "level": "a1",
        "slug": "m",
        "lesson_n": 2,
        "manifest_sha256": "ab" * 32,
        "reviewer_model": "claude-sonnet-5",
        "reviewer_family": "anthropic",
        "harness": "claude",
        "prompt_sha256": "cd" * 32,
        "verdict": "REVISE",
        "validated_at": "2026-09-25T00:00:00+00:00",
        "task_id": "t-1",
    }
    row.update(overrides)
    return row


@pytest.fixture
def conn(tmp_path: Path):
    connection = db.connect(tmp_path / "a1.sqlite")
    yield connection
    connection.close()


def test_the_database_has_the_contracts_tables_and_a_schema_version(conn: sqlite3.Connection) -> None:
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {
        "attempts",
        "findings",
        "budgets",
        "settle_items",
        "agreement",
        "schema_version",
        "review_failure_grants",
    } <= tables
    assert [row[0] for row in conn.execute("SELECT version FROM schema_version")] == [db.SCHEMA_VERSION]
    columns = {row[1] for row in conn.execute("PRAGMA table_info(attempts)")}
    assert {"rejection_codes_json", "task_id", "reviewer_family", "validated_at"} <= columns
    assert {"receipts_json", "finding_json", "layer", "seed_id"} <= {
        row[1] for row in conn.execute("PRAGMA table_info(findings)")
    }
    assert "receipt_id" not in {row[1] for row in conn.execute("PRAGMA table_info(findings)")}
    assert {"item_id", "opened_at", "outcome"} <= {row[1] for row in conn.execute("PRAGMA table_info(settle_items)")}


def test_opening_twice_is_idempotent_and_keeps_the_rows(tmp_path: Path) -> None:
    path = tmp_path / "a1.sqlite"
    first = db.connect(path)
    with db.transaction(first):
        db.insert_attempt(first, attempt_row())
    first.close()
    second = db.connect(path)
    assert second.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 1
    assert second.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0] == 1
    second.close()


def test_a_database_with_another_schema_version_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "a1.sqlite"
    db.connect(path).close()
    raw = sqlite3.connect(path)
    raw.execute("UPDATE schema_version SET version = ?", (db.SCHEMA_VERSION + 1,))
    raw.commit()
    raw.close()
    with pytest.raises(db.VersionMismatch, match="refusing to open"):
        db.connect(path)


def test_tables_without_a_version_are_refused_not_adopted(tmp_path: Path) -> None:
    path = tmp_path / "a1.sqlite"
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE attempts (x INTEGER)")
    raw.commit()
    raw.close()
    with pytest.raises(db.VersionMismatch):
        db.connect(path)


def test_the_path_is_per_level_under_batch_state(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LU_STATE_ROOT", str(tmp_path))
    assert db.db_path("a1", tmp_path) == tmp_path / "batch_state" / "review-findings" / "a1.sqlite"
    with pytest.raises(db.FindingsDbError):
        db.db_path("../a1", tmp_path)


def test_a_finding_is_stored_whole_with_every_receipt(conn: sqlite3.Connection) -> None:
    with db.transaction(conn):
        db.insert_attempt(conn, attempt_row())
        db.insert_finding(conn, "R1", "A1", FINDING, layer="pack", seed_id=None)
    row = conn.execute("SELECT * FROM findings").fetchone()
    assert json.loads(row["finding_json"]) == FINDING
    assert json.loads(row["receipts_json"]) == ["r-1", "r-2"]
    assert (
        row["evidence_kind"] == "unsupported_by_source" and row["layer"] == "pack" and row["sub_dimension"] == "calque"
    )
    assert row["could_be_a_gate"] == FINDING["could_be_a_gate"]
    conflict = {
        **{k: v for k, v in FINDING.items() if k != "unsupported_by_source"},
        "id": "F-02",
        "source_conflict": {"a": {"receipt": "x"}, "b": {"receipt": "y"}},
    }
    assert db.cited_receipts(conflict) == ["x", "y"]
    assert db.cited_receipts({"id": "F-3", "evidence": {"receipt": "z"}}) == ["z"]
    with pytest.raises(db.FindingsDbError):
        db.evidence_kind({"id": "F-4"})


def test_an_attempt_and_its_finding_are_unique_and_a_finding_needs_its_attempt(conn: sqlite3.Connection) -> None:
    with db.transaction(conn):
        db.insert_attempt(conn, attempt_row())
    with pytest.raises(sqlite3.IntegrityError), db.transaction(conn):
        db.insert_attempt(conn, attempt_row())
    with pytest.raises(sqlite3.IntegrityError), db.transaction(conn):
        db.insert_finding(conn, "R9", "A9", FINDING, layer=None, seed_id=None)  # no such attempt
    with pytest.raises(sqlite3.IntegrityError), db.transaction(conn):
        db.insert_attempt(conn, attempt_row(attempt_id="A2", verdict="MAYBE"))


def test_a_failed_transaction_leaves_nothing(conn: sqlite3.Connection) -> None:
    with pytest.raises(RuntimeError), db.transaction(conn):
        db.insert_attempt(conn, attempt_row())
        raise RuntimeError("boom")
    assert conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 0


def test_counters_are_keyed_by_level_slug_and_lesson(conn: sqlite3.Connection) -> None:
    with db.transaction(conn):
        assert db.bump_budget(conn, "a1", "m", 2, "revise_rounds") == 1
        assert db.bump_budget(conn, "a1", "m", 2, "revise_rounds") == 2
        db.bump_budget(conn, "a1", "m", 2, "regenerations")
        db.bump_budget(conn, "a1", "m", 3, "review_failures")
        db.bump_budget(conn, "a1", "other", 2, "revise_rounds")
    budgets = db.module_budgets(conn, "a1", "m")
    assert budgets[2] == {"revise_rounds": 2, "regenerations": 1, "review_failures": 0, "disputed": None}
    assert budgets[3]["review_failures"] == 1 and set(budgets) == {2, 3}
    with pytest.raises(db.FindingsDbError):
        db.bump_budget(conn, "a1", "m", 2, "x; DROP TABLE budgets")


def open_item(conn: sqlite3.Connection, ref: str = "R1/A1/F-01", kind: str = "unsupported_by_source") -> int:
    with db.transaction(conn):
        return db.open_settle_item(
            conn, ref=ref, kind=kind, level="a1", slug="m", lesson_n=2, manifest_sha256="ab" * 32, opened_at="t0"
        )


def test_a_finding_opens_exactly_one_item_of_a_kind(conn: sqlite3.Connection) -> None:
    first = open_item(conn)
    assert open_item(conn) == first
    assert open_item(conn, kind="second_seat_disagreement") != first  # another kind of item on the same finding
    [item] = [row for row in db.module_settle_items(conn, "a1", "m") if row["kind"] == "unsupported_by_source"]
    assert db.is_open(item) and not db.is_waiting_for_operator(item)


def test_an_item_takes_exactly_one_outcome(conn: sqlite3.Connection) -> None:
    item = open_item(conn)
    db.record_settle_outcome(conn, item, "refuted", ["r-3"], "settle-seat", decided_at="t1")
    row = db.module_settle_items(conn, "a1", "m")[0]
    assert (
        row["outcome"] == "refuted"
        and json.loads(row["receipts_json"]) == ["r-3"]
        and row["decided_by"] == "settle-seat"
    )
    assert not db.is_open(row) and not db.is_waiting_for_operator(row)
    with pytest.raises(db.SettleAlreadyDecided):
        db.record_settle_outcome(conn, item, "supported_defect", [], "settle-seat")
    assert db.module_settle_items(conn, "a1", "m")[0]["outcome"] == "refuted"
    with pytest.raises(db.FindingsDbError, match="no settle item"):
        db.record_settle_outcome(conn, 999, "refuted", [], "x")
    with pytest.raises(db.FindingsDbError, match="unknown settle outcome"):
        db.record_settle_outcome(conn, open_item(conn, "R1/A1/F-02"), "maybe", [], "x")


@pytest.mark.parametrize("outcome", ["source_conflict", "unresolved"])
def test_conflict_and_unresolved_go_to_the_operator_until_decided(conn: sqlite3.Connection, outcome: str) -> None:
    item = open_item(conn)
    db.record_settle_outcome(conn, item, outcome, ["r-1"], "settle-seat")
    row = db.module_settle_items(conn, "a1", "m")[0]
    assert db.is_waiting_for_operator(row)
    db.record_operator_decision(conn, item, "keep the construction")
    row = db.module_settle_items(conn, "a1", "m")[0]
    assert not db.is_waiting_for_operator(row) and row["operator_decision"] == "keep the construction"
    with pytest.raises(db.FindingsDbError, match="not waiting"):
        db.record_operator_decision(conn, item, "again")


def test_the_operator_cannot_decide_an_item_the_seat_has_not_sent(conn: sqlite3.Connection) -> None:
    item = open_item(conn)
    with pytest.raises(db.FindingsDbError):
        db.record_operator_decision(conn, item, "x")
    db.record_settle_outcome(conn, item, "refuted", [], "settle-seat")
    with pytest.raises(db.FindingsDbError):
        db.record_operator_decision(conn, item, "x")


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d["second_seat_divisor"].pop("decided"),
        lambda d: d["second_seat_divisor"].update(decided="soon"),
        lambda d: d["second_seat_divisor"].update(value=0),
        lambda d: d["second_seat_divisor"].update(value="10"),
        lambda d: d["max_revise_rounds"].update(basis=" "),
        lambda d: d.pop("settle_call_budget"),
        lambda d: d.update(parameters_schema=2),
        lambda d: d["gate_candidate_pattern"].update(value="(unclosed"),
    ],
)
def test_a_parameter_without_a_date_a_basis_or_a_sane_value_is_refused(tmp_path: Path, mutate) -> None:
    document = yaml.safe_load(db.PARAMETERS_PATH.read_text(encoding="utf-8"))
    mutate(document)
    path = tmp_path / "p.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    with pytest.raises(db.FindingsDbError):
        db.load_parameters(path)


# --- sequence, latest and moot ------------------------------------------------------------------------


def test_latest_accepted_is_the_highest_sequence_and_ignores_seeds_seconds_and_rejections(
    conn: sqlite3.Connection,
) -> None:
    rows = [
        attempt_row(attempt_id="A1", verdict="APPROVE", validated_at="2031-01-01T00:00:00+00:00"),
        attempt_row(
            attempt_id="A2", verdict="REVISE", validated_at="2020-01-01T00:00:00+00:00"
        ),  # later, earlier clock
        attempt_row(attempt_id="A3", verdict="REJECTED"),
        attempt_row(attempt_id="A4", verdict="APPROVE", role="second"),
        attempt_row(attempt_id="A5", verdict="APPROVE", seed_id="seed-1"),
        attempt_row(attempt_id="A6", verdict="APPROVE", lesson_n=3),
    ]
    with db.transaction(conn):
        for row in rows:
            db.insert_attempt(conn, row)
    latest = db.latest_accepted(conn, "a1", "m", "lesson", 2)
    assert latest["attempt_id"] == "A2"
    assert db.latest_accepted(conn, "a1", "m", "plan", None) is None
    assert [row["seq"] for row in conn.execute("SELECT seq FROM attempts ORDER BY seq")] == [1, 2, 3, 4, 5, 6]


def test_a_settle_seat_cannot_decide_moot_superseded(conn: sqlite3.Connection) -> None:
    with db.transaction(conn):
        item = db.open_settle_item(
            conn, ref="R/A/F-1", kind="unsupported_by_source", level="a1", slug="m", lesson_n=2,
            manifest_sha256="a" * 64, opened_at="t",
        )  # fmt: skip
    with pytest.raises(db.FindingsDbError, match="unknown settle outcome"):
        db.record_settle_outcome(conn, item, db.MOOT_SUPERSEDED, [], "settle-seat")


def test_close_superseded_items_closes_only_older_open_items_of_that_target(conn: sqlite3.Connection) -> None:
    def open_item(ref: str, manifest: str, lesson_n: int = 2, slug: str = "m") -> int:
        return db.open_settle_item(
            conn, ref=ref, kind="unsupported_by_source", level="a1", slug=slug, lesson_n=lesson_n,
            manifest_sha256=manifest, opened_at="t",
        )  # fmt: skip

    with db.transaction(conn):
        old = open_item("R/A/F-1", "a" * 64)
        current = open_item("R/B/F-1", "b" * 64)
        other_lesson = open_item("R/C/F-1", "a" * 64, lesson_n=3)
        other_module = open_item("R/D/F-1", "a" * 64, slug="n")
        decided = open_item("R/E/F-1", "a" * 64)
    db.record_settle_outcome(conn, decided, "refuted", ["r-1"], "settle-seat")
    with db.transaction(conn):
        closed = db.close_superseded_items(
            conn, level="a1", slug="m", lesson_n=2, current_manifest_sha256="b" * 64, superseded_by="B",
            decided_at="now",
        )  # fmt: skip
    assert closed == [old]
    by_id = {row["item_id"]: row for row in db.module_settle_items(conn, "a1", "m")} | {
        row["item_id"]: row for row in db.module_settle_items(conn, "a1", "n")
    }
    assert by_id[old]["outcome"] == db.MOOT_SUPERSEDED and by_id[old]["superseded_by"] == "B"
    assert by_id[old]["needs_operator"] == 0 and by_id[old]["decided_at"] == "now"
    assert by_id[current]["outcome"] is None and by_id[other_lesson]["outcome"] is None
    assert by_id[other_module]["outcome"] is None and by_id[decided]["outcome"] == "refuted"


# --- schema migrations -----------------------------------------------------------------------------


_BUDGET_PARAMS = {"max_revise_rounds": 100, "regeneration_factor": 100}


def _build_legacy_db(path: Path, *, version: int, include_budget_decisions: bool, include_measurement: bool) -> None:
    """A database file as it would exist on disk at an earlier schema version, with real rows in it."""
    raw = sqlite3.connect(path)
    try:
        for statement in db._statements(db._TABLES):
            if include_budget_decisions or "budget_decisions" not in statement:
                raw.execute(statement)
        if include_measurement:
            for statement in db._statements(db._TABLES_V3):
                raw.execute(statement)
        if version == 5:
            raw.execute(
                "ALTER TABLE attempts ADD COLUMN access TEXT NOT NULL DEFAULT 'isolated'"
                " CHECK (access IN ('full', 'isolated'))"
            )
        raw.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))
        row = attempt_row()
        raw.execute(
            f"INSERT INTO attempts ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})", tuple(row.values())
        )
        db.bump_budget(raw, "a1", "m", 2, "revise_rounds")
        if include_budget_decisions:
            raw.execute(
                "INSERT INTO budget_decisions (level, slug, lesson_n, budget, counted, decision, decided_by,"
                " decided_at) VALUES ('a1', 'm', 1, 'revise_rounds', 1, 'legacy decision', 'operator', 't0')"
            )
        if include_measurement:
            db.record_seed_identity(
                raw,
                {
                    "seed_id": "seed-1",
                    "writer_family": "anthropic",
                    "planter_model": "claude-sonnet-5",
                    "planter_family": "anthropic",
                    "gold_checker_model": "claude-opus-5-5",
                    "gold_checker_family": "anthropic",
                    "gold_verdict": "pass",
                },
            )
        raw.commit()
    finally:
        raw.close()


@pytest.mark.parametrize(
    ("include_budget_decisions", "include_measurement"),
    [
        (False, False),  # a v2 database from before #8774: no budget_decisions
        (True, False),  # a v2 database from after #8774: has budget_decisions
        (False, True),  # a v3 database from before this branch merged main: R3 tables, no budget_decisions
    ],
    ids=["v2-pre-8774", "v2-post-8774", "v3-pre-merge"],
)
def test_every_earlier_state_reaches_v6_with_budget_decisions_and_rows_intact(
    tmp_path: Path, include_budget_decisions: bool, include_measurement: bool
) -> None:
    path = tmp_path / "a1.sqlite"
    _build_legacy_db(
        path,
        version=3 if include_measurement else 2,
        include_budget_decisions=include_budget_decisions,
        include_measurement=include_measurement,
    )
    conn = db.connect(path)
    try:
        assert [row[0] for row in conn.execute("SELECT version FROM schema_version")] == [6]
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert set(db._TABLE_NAMES) <= tables

        # existing rows survived the migration
        assert conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 1
        assert (
            conn.execute(
                "SELECT revise_rounds FROM budgets WHERE level = 'a1' AND slug = 'm' AND lesson_n = 2"
            ).fetchone()[0]
            == 1
        )
        if include_budget_decisions:
            assert conn.execute("SELECT COUNT(*) FROM budget_decisions").fetchone()[0] == 1
        if include_measurement:
            assert db.get_seed_identity(conn, "seed-1") is not None

        # the reviewer's failing calls (#8774 merge review, R3-A fix round 10): budget_decisions must exist
        assert db.revise_budget_terminal(conn, "a1", "m", 2, _BUDGET_PARAMS) is False
        db.record_budget_operator_decision(conn, "a1", "m", 9, "one more round", "operator")
        assert conn.execute("SELECT COUNT(*) FROM budget_decisions WHERE lesson_n = 9").fetchone()[0] == 1
    finally:
        conn.close()


def test_v4_migration_adds_isolated_access_without_changing_attempts(tmp_path):
    path = tmp_path / "v4.sqlite"
    conn = sqlite3.connect(path)
    for statement in (*db._statements(db._TABLES), *db._statements(db._TABLES_V3)):
        conn.execute(statement)
    conn.execute("INSERT INTO schema_version VALUES (4)")
    row = attempt_row()
    conn.execute(f"INSERT INTO attempts ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})", tuple(row.values()))
    conn.commit()
    conn.close()
    migrated = db.connect(path)
    try:
        [attempt] = migrated.execute("SELECT * FROM attempts").fetchall()
        assert attempt["access"] == "isolated"
        assert {key: attempt[key] for key in row} == row
        assert migrated.execute("SELECT version FROM schema_version").fetchone()[0] == 6
    finally:
        migrated.close()


def test_v5_migration_keeps_all_existing_rows(tmp_path: Path) -> None:
    """The additive migration cannot lose any existing review, budget or measurement row."""
    path = tmp_path / "v5.sqlite"
    _build_legacy_db(path, version=5, include_budget_decisions=True, include_measurement=True)
    legacy = sqlite3.connect(path, isolation_level=None)
    try:
        db.insert_attempt(legacy, attempt_row(attempt_id="A2", access="full"))
        db.insert_finding(legacy, "R1", "A1", FINDING, layer="pack", seed_id=None)
        open_item(legacy)
        db.insert_agreement(
            legacy, level="a1", slug="m", lesson_n=2, attempt_a="A1", attempt_b="A2", agreed=True, disagreed=[]
        )
        measure = dict(review_id="R1", attempt_id="A1", mapping=[], adjudicator_model="m", adjudicator_family="f")
        db.insert_seed_result(legacy, seed_id="seed-1", planted_found=True, planted_blocking=False, **measure)
        db.insert_clean_result(legacy, clean_id="clean-1", false_findings=0, falsely_blocked=False, **measure)
        before = {
            table: legacy.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for (table,) in legacy.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name != 'schema_version'"
            )
        }
        assert all(before.values())
    finally:
        legacy.close()

    migrated = db.connect(path)
    try:
        assert migrated.execute("SELECT version FROM schema_version").fetchone()[0] == 6
        assert migrated.execute("SELECT * FROM review_failure_grants").fetchall() == []
        for table, rows in before.items():
            assert [tuple(row) for row in migrated.execute(f"SELECT * FROM {table} ORDER BY rowid")] == rows
    finally:
        migrated.close()


_FAILURE_PARAMS = {"review_failures_terminal_at": 3}


def _record_failures(conn: sqlite3.Connection, lesson_n: int, *attempt_ids: str) -> None:
    kind, attempt_n = ("plan", None) if lesson_n == db.PLAN_LESSON_N else ("lesson", lesson_n)
    with db.transaction(conn):
        for attempt_id in attempt_ids:
            db.insert_attempt(conn, attempt_row(attempt_id=attempt_id, kind=kind, lesson_n=attempt_n, verdict="FAILED"))
            db.bump_budget(conn, "a1", "m", lesson_n, "review_failures")


def test_grant_allows_one_more_plan_attempt_even_if_it_succeeds(tmp_path: Path) -> None:
    """An accepted plan retry clears the stop while keeping failures and refusing reuse on a later failure."""
    path = tmp_path / "a1.sqlite"
    conn = db.connect(path)
    try:
        assert not db.review_failure_terminal(conn, "a1", "m", 0, _FAILURE_PARAMS)
        with pytest.raises(db.FindingsDbError, match="require the failure threshold"):
            db.record_review_failure_grant(conn, "a1", "m", 0, "route-only failures", "operator")
        _record_failures(conn, 0, "A1", "A2", "A3")
        assert db.review_failure_terminal(conn, "a1", "m", 0, _FAILURE_PARAMS)
        with pytest.raises(db.FindingsDbError, match="require the failure threshold"):
            db.record_review_failure_grant(
                conn, "a1", "m", 0, "route-only failures", "operator", params={"review_failures_terminal_at": 4}
            )
        with pytest.raises(db.FindingsDbError, match="who decided it"):
            db.record_review_failure_grant(conn, "a1", "m", 0, "route-only failures", " ")
        db.record_review_failure_grant(conn, "a1", "m", 0, "route-only failures", "operator")
        with pytest.raises(db.FindingsDbError, match="unspent"):
            db.record_review_failure_grant(conn, "a1", "m", 0, "another approval", "operator")
    finally:
        conn.close()

    reopened = db.connect(path)
    try:
        with db.transaction(reopened):
            assert not db.review_failure_terminal(reopened, "a1", "m", 0, _FAILURE_PARAMS)
            db.insert_attempt(reopened, attempt_row(attempt_id="A4", kind="plan", lesson_n=None, verdict="APPROVE"))
        assert not db.review_failure_terminal(reopened, "a1", "m", 0, _FAILURE_PARAMS)
        with pytest.raises(db.FindingsDbError, match="accepted retry"):
            db.record_review_failure_grant(reopened, "a1", "m", 0, "not terminal", "operator")
        assert db.module_budgets(reopened, "a1", "m")[0]["review_failures"] == 3
        assert [tuple(row) for row in reopened.execute("SELECT attempt_id, verdict FROM attempts ORDER BY seq")] == [
            ("A1", "FAILED"),
            ("A2", "FAILED"),
            ("A3", "FAILED"),
            ("A4", "APPROVE"),
        ]
        grant = reopened.execute("SELECT after_attempt_seq, reason, decided_by FROM review_failure_grants").fetchone()
        assert tuple(grant) == (3, "route-only failures", "operator")
        _record_failures(reopened, 0, "A5")
        assert db.review_failure_terminal(reopened, "a1", "m", 0, _FAILURE_PARAMS)
        assert db.module_budgets(reopened, "a1", "m")[0]["review_failures"] == 4
    finally:
        reopened.close()


def test_failure_after_granted_retry_is_terminal_again(conn: sqlite3.Connection) -> None:
    """A failed retry must restore the stop without clearing the accumulated failures."""
    _record_failures(conn, 2, "A1", "A2", "A3")
    assert db.review_failure_terminal(conn, "a1", "m", 2, _FAILURE_PARAMS)
    db.record_review_failure_grant(conn, "a1", "m", 2, "route-only failures", "operator")
    assert not db.review_failure_terminal(conn, "a1", "m", 2, _FAILURE_PARAMS)

    _record_failures(conn, 2, "A4")
    assert db.review_failure_terminal(conn, "a1", "m", 2, _FAILURE_PARAMS)
    assert db.module_budgets(conn, "a1", "m")[2]["review_failures"] == 4
    assert len(db.module_attempts(conn, "a1", "m", verdicts=("FAILED",))) == 4

    with db.transaction(conn):
        db.insert_attempt(conn, attempt_row(attempt_id="A5", verdict="APPROVE"))
    assert db.review_failure_terminal(conn, "a1", "m", 2, _FAILURE_PARAMS)

    assert db.record_review_failure_grant(conn, "a1", "m", 2, "second retry", "operator") == 5
    assert not db.review_failure_terminal(conn, "a1", "m", 2, _FAILURE_PARAMS)
    with db.transaction(conn):
        db.insert_attempt(conn, attempt_row(attempt_id="A6", verdict="APPROVE", failure_reason="timeout"))
    assert db.review_failure_terminal(conn, "a1", "m", 2, _FAILURE_PARAMS)


@pytest.mark.parametrize(
    ("lesson_n", "accepted_verdict"),
    [(db.PLAN_LESSON_N, "APPROVE"), (db.PLAN_LESSON_N, "REVISE"), (2, "APPROVE"), (2, "REVISE")],
    ids=["plan-approve", "plan-revise", "lesson-approve", "lesson-revise"],
)
def test_accepted_attempt_after_retry_grant_clears_review_failure_stop(
    tmp_path: Path, lesson_n: int, accepted_verdict: str
) -> None:
    """Defect class: an accepted attempt after a spent grant still reported terminal (#1866)."""
    kind, attempt_n = ("plan", None) if lesson_n == db.PLAN_LESSON_N else ("lesson", lesson_n)
    conn = db.connect(tmp_path / "a1.sqlite")
    try:
        _record_failures(conn, lesson_n, "A1", "A2", "A3")
        assert db.review_failure_terminal(conn, "a1", "m", lesson_n, _FAILURE_PARAMS)

        assert db.record_review_failure_grant(conn, "a1", "m", lesson_n, "one more attempt", "operator") == 3
        assert not db.review_failure_terminal(conn, "a1", "m", lesson_n, _FAILURE_PARAMS)

        with db.transaction(conn):
            db.insert_attempt(
                conn,
                attempt_row(
                    attempt_id="A4", kind=kind, lesson_n=attempt_n, verdict=accepted_verdict, failure_reason=None
                ),
            )
        assert not db.review_failure_terminal(conn, "a1", "m", lesson_n, _FAILURE_PARAMS)
        assert db.module_budgets(conn, "a1", "m")[lesson_n]["review_failures"] == 3

        _record_failures(conn, lesson_n, "A5")
        assert db.review_failure_terminal(conn, "a1", "m", lesson_n, _FAILURE_PARAMS)
        assert db.module_budgets(conn, "a1", "m")[lesson_n]["review_failures"] == 4
        assert [tuple(row) for row in conn.execute("SELECT attempt_id, verdict FROM attempts ORDER BY seq")] == [
            ("A1", "FAILED"),
            ("A2", "FAILED"),
            ("A3", "FAILED"),
            ("A4", accepted_verdict),
            ("A5", "FAILED"),
        ]
    finally:
        conn.close()


def test_a_grant_only_applies_to_its_target_and_budgeted_attempts(conn: sqlite3.Connection) -> None:
    """A different lesson must neither borrow a grant nor consume it with its own attempt."""
    _record_failures(conn, 2, "A1", "A2", "A3")
    _record_failures(conn, 3, "B1", "B2", "B3")
    db.record_review_failure_grant(conn, "a1", "m", 2, "route-only failures", "operator")
    assert db.review_failure_terminal(conn, "a1", "m", 3, _FAILURE_PARAMS)

    _record_failures(conn, 3, "B4")
    db.insert_attempt(conn, attempt_row(attempt_id="S1", role="second"))
    db.insert_attempt(conn, attempt_row(attempt_id="S2", seed_id="seed-1"))
    assert not db.review_failure_terminal(conn, "a1", "m", 2, _FAILURE_PARAMS)

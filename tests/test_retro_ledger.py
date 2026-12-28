"""Tests for lu_machinery.retro_ledger: the v2 rules and the ``validate`` command (machinery#2309)."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from lu_machinery import retro_ledger


def _row(decision_id: str, status: str = "in_progress", **fields: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": decision_id,
        "change": "Ship the change",
        "repo": "agentic-machinery/machinery",
        "milestone": None,
        "issues": [],
        "owner": "claude-cto",
        "status": status,
        "status_reason": "why this status and date",
        "evidence": ["https://github.com/agentic-machinery/machinery/pull/1"],
        "updated": date(2026, 12, 9),
        "review_by": date(2026, 12, 13) if status in retro_ledger.OPEN_STATUSES else None,
        "successor_ids": [],
    }
    row.update(fields)
    return row


def _ledger(base: Path, retro: str, rows: list[dict[str, Any]], schema: str = retro_ledger.SCHEMA_V2) -> Path:
    folder = base / retro
    folder.mkdir(parents=True, exist_ok=True)
    document = {"schema": schema, "retro_date": date.fromisoformat(retro), "decisions": rows}
    dumper = type("NoAliases", (yaml.SafeDumper,), {"ignore_aliases": lambda self, data: True})
    path = folder / "decisions.yaml"
    path.write_text(yaml.dump(document, Dumper=dumper, sort_keys=False), encoding="utf-8")
    return path


def _failures(lines: list[str]) -> list[str]:
    return [line for line in lines if line.startswith("invalid ")]


def test_open_row_past_review_by_is_due_without_github_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: activity proxies (a recent PR elsewhere) mask an idle decision; only review_by decides."""

    def no_network(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("validate must not read GitHub or the network")

    monkeypatch.setattr("socket.socket.connect", no_network)
    monkeypatch.setattr("subprocess.run", no_network)
    # R20261206-5 sits at the end of the calendar: its review window must not overflow.
    last = _row("R20261206-5", updated=date.max - timedelta(days=1), review_by=date.max)
    _ledger(tmp_path, "2026-12-06", [_row("R20261206-3"), _row("R20261206-4", review_by=date(2026, 12, 20)), last])

    code, lines = retro_ledger.validate(tmp_path, require_schema="v2", as_of=date(2026, 12, 13))

    assert code == 1
    assert any(line.startswith("open R20261206-3 in_progress review_by 2026-12-13 DUE ") for line in lines)
    assert any(line.startswith("open R20261206-4 in_progress review_by 2026-12-20 owner ") for line in lines)
    assert any(line.startswith("open R20261206-5 in_progress review_by 9999-12-31 owner ") for line in lines)
    assert lines[-1].endswith("1 due as of 2026-12-13")
    assert retro_ledger.validate(tmp_path, require_schema="v2", as_of=date(2026, 12, 12))[0] == 0
    # A v1 open row has no review date: however recent its update, it is due (fail closed).
    v1_row = {key: value for key, value in _row("R20261129-1").items() if key not in {"review_by", "successor_ids"}}
    _ledger(tmp_path, "2026-11-29", [v1_row], schema=retro_ledger.SCHEMA_V1)
    code, lines = retro_ledger.validate(tmp_path, as_of=date(2026, 12, 12))
    assert code == 1
    assert any(line.startswith("open R20261129-1 in_progress review_by none DUE ") for line in lines)


def test_new_retro_ledger_refuses_unreconciled_due_row(tmp_path: Path) -> None:
    """Defect class: a retro closes without a disposition for a row that was due by it (rule V7, clock-free)."""
    unreconciled = [
        "invalid unreconciled 2026-12-06/decisions.yaml decisions[0].review_by: must be after the newest retro "
        "folder date; disposition the row or re-date it with evidence"
    ]
    _ledger(tmp_path, "2026-12-06", [_row("R20261206-3")])
    assert retro_ledger.validate(tmp_path, require_schema="v2")[0] == 0
    # The next retro's documents land without its ledger: the due row is still unreconciled.
    (tmp_path / "2026-12-13").mkdir()
    (tmp_path / "2026-12-13" / "changes.md").write_text("changes\n", encoding="utf-8")
    code, lines = retro_ledger.validate(tmp_path, require_schema="v2")
    assert code == 2
    assert _failures(lines) == unreconciled

    _ledger(tmp_path, "2026-12-13", [_row("R20261213-1", "not_started", evidence=[], updated=date(2026, 12, 13),
                                          review_by=date(2026, 12, 20))])
    code, lines = retro_ledger.validate(tmp_path, require_schema="v2")

    assert code == 2
    assert _failures(lines) == unreconciled
    _ledger(tmp_path, "2026-12-06", [_row("R20261206-3", updated=date(2026, 12, 13), review_by=date(2026, 12, 20))])
    assert retro_ledger.validate(tmp_path, require_schema="v2")[0] == 0


@pytest.mark.parametrize(
    ("successors", "reason"),
    [
        ([], None),
        (["R20261213-9"], "successor_unknown"),
        (["R20261206-2"], "successor_not_later"),
        (["R20261129-1"], "successor_not_later"),
    ],
    ids=["none", "unknown", "same-date", "earlier"],
)
def test_carried_over_requires_existing_strictly_later_successor(
    tmp_path: Path, successors: list[str], reason: str | None
) -> None:
    """Defect class: a free-text carry loses its remainder (rules V2 and V3)."""
    _ledger(tmp_path, "2026-11-29", [_row("R20261129-1", "done")])
    _ledger(
        tmp_path,
        "2026-12-06",
        [_row("R20261206-1", "carried_over", successor_ids=successors), _row("R20261206-2", "done")],
    )
    _ledger(tmp_path, "2026-12-13", [_row("R20261213-1", updated=date(2026, 12, 13), review_by=date(2026, 12, 20))])

    code, lines = retro_ledger.validate(tmp_path, require_schema="v2")

    assert code == 2
    if reason is None:
        assert _failures(lines) == [
            "invalid decisions_invalid 2026-12-06/decisions.yaml: "
            "decisions[0].successor_ids: must name the successor of a carried_over decision"
        ]
    else:
        assert _failures(lines) == [
            f"invalid {reason} 2026-12-06/decisions.yaml decisions[0].successor_ids[0]: "
            + ("must be a decision of a later retro" if reason == "successor_not_later" else "no ledger holds this decision")
        ]
    _ledger(tmp_path, "2026-12-06", [_row("R20261206-1", "carried_over", successor_ids=["R20261213-1"]),
                                     _row("R20261206-2", "done")])
    assert retro_ledger.validate(tmp_path, require_schema="v2")[0] == 0


def test_partial_carry_stays_open_and_due(tmp_path: Path) -> None:
    """Defect class: a partial carry closes the source, so its unmoved remainder is never reviewed again."""
    _ledger(tmp_path, "2026-11-22", [_row("R20261122-7", successor_ids=["R20261129-5"])])
    _ledger(tmp_path, "2026-11-29", [_row("R20261129-5")])

    code, lines = retro_ledger.validate(tmp_path, require_schema="v2", as_of=date(2026, 12, 13))

    assert code == 1
    assert _failures(lines) == []
    assert any(line.startswith("open R20261122-7 in_progress review_by 2026-12-13 DUE ") for line in lines)
    for status in ("done", "rejected"):
        _ledger(tmp_path, "2026-11-22", [_row("R20261122-7", status, successor_ids=["R20261129-5"])])
        assert _failures(retro_ledger.validate(tmp_path)[1]) == [
            "invalid decisions_invalid 2026-11-22/decisions.yaml: "
            "decisions[0].successor_ids: must be empty when the status is done or rejected"
        ]


@pytest.mark.parametrize("broken", ["malformed", "symlink", "schema-not-string"])
def test_unreadable_ledger_is_unresolved_never_zero_due(tmp_path: Path, broken: str) -> None:
    """Defect class: unreadable input reads as clean, so a broken ledger reports zero due rows."""
    retros = tmp_path / "retros"
    _ledger(retros, "2026-11-29", [_row("R20261129-5", "carried_over", successor_ids=["R20261206-3"])])
    later = _ledger(retros, "2026-12-06", [_row("R20261206-3", review_by=date(2026, 12, 20))])
    if broken == "symlink":
        real = tmp_path / "elsewhere.yaml"
        real.write_bytes(later.read_bytes())
        later.unlink()
        later.symlink_to(real)
    elif broken == "schema-not-string":
        later.write_text(later.read_text(encoding="utf-8").replace("schema: retro-decisions.v2", "schema: [x]"))
    else:
        later.write_text("schema: retro-decisions.v2\nretro_date: 2026-12-06\ndecisions: [\n", encoding="utf-8")

    code, lines = retro_ledger.validate(retros, as_of=date(2026, 12, 8))

    assert code == 2
    assert lines[-1] == f"result: invalid, {len(_failures(lines))} failure(s); the due list is unresolved"
    assert not any(" 0 due" in line for line in lines)
    reason = "decisions_unreadable" if broken == "symlink" else "decisions_invalid"
    assert any(line.startswith(f"invalid {reason} 2026-12-06/decisions.yaml: ") for line in lines)
    assert (
        "invalid successor_unresolvable 2026-11-29/decisions.yaml decisions[0].successor_ids[0]: "
        "its ledger is unreadable or invalid"
    ) in lines
    assert str(tmp_path) not in "\n".join(lines)


def test_missed_weekly_retro_is_reported(tmp_path: Path) -> None:
    """Defect class: a missing weekly run reads as nothing due."""
    _ledger(tmp_path, "2026-12-06", [_row("R20261206-1", "done")])

    missed = retro_ledger.validate(tmp_path, require_schema="v2", as_of=date(2026, 12, 15))
    on_time = retro_ledger.validate(tmp_path, require_schema="v2", as_of=date(2026, 12, 13))

    assert missed[0] == 1
    assert "retro_missed: newest retro 2026-12-06 is more than 7 days before 2026-12-15" in missed[1]
    assert on_time == (0, ["result: valid, 1 ledger(s), 0 open, 0 due as of 2026-12-13"])
    assert retro_ledger.validate(tmp_path / "2026-12-06", as_of=date(2026, 12, 8))[0] == 2


@pytest.mark.parametrize(
    ("change", "detail"),
    [
        ({"review_by": None}, "decisions[0].review_by: required while the status is open"),
        ({"review_by": date(2026, 12, 9)}, "decisions[0].review_by: must be after updated and at most 28 days later"),
        ({"review_by": date(2027, 1, 7)}, "decisions[0].review_by: must be after updated and at most 28 days later"),
        (
            {"status": "done", "review_by": date(2026, 12, 13)},
            "decisions[0].review_by: must be null once the status is closed",
        ),
        ({"status_reason": " "}, "decisions[0].status_reason: must not be empty"),
        ({"evidence": []}, "decisions[0].evidence: must not be empty unless the status is not_started"),
        ({"successor_ids": ["see R20261213-1"]}, "decisions[0].successor_ids[0]: must be a decision id R<YYYYMMDD>-<n>"),
        ({"id": "R20261129-1"}, "decisions[0].id: must be R<retro date YYYYMMDD>-<n>"),
    ],
    ids=["V1-missing", "V1-not-after-updated", "V1-past-window", "V1-closed", "V4", "V5", "V2-format", "V6"],
)
def test_v2_field_rules_give_typed_reasons(tmp_path: Path, change: dict[str, Any], detail: str) -> None:
    """Defect class: schema drift; each v2 rule refuses with a typed reason naming file, index and field."""
    secret_value = "R20261129-1" if "id" in change else None
    _ledger(tmp_path, "2026-11-29", [_row("R20261129-1", "done")])
    # V6: a later ledger repeating an earlier retro's id is refused by the id-date rule.
    _ledger(tmp_path, "2026-12-06", [_row("R20261206-1", **change)])

    code, lines = retro_ledger.validate(tmp_path)

    assert code == 2
    assert _failures(lines) == [f"invalid decisions_invalid 2026-12-06/decisions.yaml: {detail}"]
    if secret_value is not None:
        assert secret_value not in _failures(lines)[0]
    v1_row = {key: value for key, value in _row("R20261206-1").items() if key not in {"review_by", "successor_ids"}}
    _ledger(tmp_path, "2026-12-06", [v1_row], schema=retro_ledger.SCHEMA_V1)
    assert retro_ledger.validate(tmp_path)[0] == 0
    assert _failures(retro_ledger.validate(tmp_path, require_schema="v2")[1]) == [
        "invalid schema_mismatch 2026-12-06/decisions.yaml: schema must be retro-decisions.v2"
    ]


def _intake(base: Path, *, taken: int, finished: int) -> tuple[int, list[str]]:
    """Validate a retro of 2027-01-05 with ``taken`` new rows, ``finished`` rows done since 2026-12-29."""
    since = {"updated": date(2027, 1, 4)}
    # None of these three was finished since the last retro: too early, dropped, or still open.
    others = [
        _row("R20261219-1", "done", updated=date(2026, 12, 29)),
        _row("R20261219-2", "rejected", **since),
        _row("R20261219-3", review_by=date(2027, 1, 12), **since),
    ]
    _ledger(base, "2026-12-19", others + [_row(f"R20261219-{n + 4}", "done", **since) for n in range(finished)])
    _ledger(base, "2026-12-29", [])
    new = {"evidence": [], "updated": date(2027, 1, 5), "review_by": date(2027, 1, 12)}
    _ledger(base, "2027-01-05", [_row(f"R20270105-{n + 1}", "not_started", **new) for n in range(taken)])
    return retro_ledger.validate(base, require_schema="v2")


def test_new_retro_with_more_than_five_changes_is_refused(tmp_path: Path) -> None:
    """Defect class: a retro after a productive week takes more changes than can be followed (rule V8)."""
    code, lines = _intake(tmp_path, taken=6, finished=7)

    assert code == 2
    [failure] = _failures(lines)
    assert failure.startswith("invalid too_many_changes 2027-01-05/decisions.yaml decisions: takes 6 change(s), but 7 ")
    assert _intake(tmp_path, taken=5, finished=7)[0] == 0


def test_new_retro_with_more_changes_than_finished_is_refused(tmp_path: Path) -> None:
    """Defect class: the open list grows faster than decisions are finished (rule V8)."""
    code, lines = _intake(tmp_path, taken=3, finished=2)

    assert code == 2
    [failure] = _failures(lines)
    assert failure.startswith("invalid too_many_changes 2027-01-05/decisions.yaml decisions: takes 3 change(s), but 2 ")
    assert _intake(tmp_path, taken=2, finished=2)[0] == 0
    assert _intake(tmp_path, taken=1, finished=0)[0] == 2
    assert _intake(tmp_path, taken=0, finished=0)[0] == 0


def test_retro_up_to_the_merge_day_keeps_its_changes(tmp_path: Path) -> None:
    """Defect class: a new rule turns the recorded ledgers invalid, so the due list is never read again."""
    open_row = {"updated": date(2026, 12, 23), "review_by": date(2027, 1, 5)}
    rows = [_row(f"R20261228-{n}", **open_row) for n in range(1, 11)]
    _ledger(tmp_path, "2026-12-28", rows)
    assert retro_ledger.validate(tmp_path, require_schema="v2")[0] == 0

    for row in rows:
        row["id"] = row["id"].replace("20261228", "20261229")
    _ledger(tmp_path, "2026-12-28", [])
    _ledger(tmp_path, "2026-12-29", rows)
    assert retro_ledger.validate(tmp_path, require_schema="v2")[0] == 2

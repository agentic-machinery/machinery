"""The daily list of undecided warnings and failure groups (#2897).

Defect class: a warning or failure group without a decision, or with a passed date, is left out of the daily report,
or a source that cannot be read looks like "all is decided".
"""

from __future__ import annotations

import http.client
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.config_layer import ConfigOverrideError, load_config
from lu_machinery.config_layer.schemas import _validate_health_round
from lu_machinery.ops import health_round

NOW = datetime(2026, 11, 29, 6, 0, tzinfo=UTC)
CARD = """
| Warning | Decision | Owner | By |
| --- | --- | --- | --- |
| `DecidedAlert` | repair | claude-cto | 2026-11-29 |
| `LateAlert`, two rows | repair | driver-a | 2026-11-20 |
| `run:no_commits` | look | claude-cto | 2026-11-01 |
| `run:no_commits` | look again | claude-cto | 2026-12-01 |
"""


def _fetch(alerts: list[dict[str, str]], failures: dict[str, int]) -> Any:
    def fetch(url: str, _timeout: float) -> Mapping[str, Any]:
        if url.endswith("/api/ops/v1/alerts"):
            return {"status": "ok", "alerts": alerts}
        return {"result": {"failures_by_code": failures}}

    return fetch


WINDOWS = ("[1d:1h]", "[7d:1h] offset 1d", "[30d:1h] offset 1d")


def _values(*values: float | None, hours: int = 700) -> Any:
    """A Prometheus stand-in: every reading's last day, week before and month before, each with ``hours`` samples."""

    def query(text: str) -> list[dict[str, Any]]:
        average, wanted = text.split(" and count")
        value = values[next(i for i, window in enumerate(WINDOWS) if average.endswith(f"){window})"))]
        return [] if value is None or hours < int(wanted.rpartition(">= ")[2]) else [{"value": [0, str(value)]}]

    return query


FLAT = _values(1.0, 1.0, 1.0)


def _alert(name: str, starts_at: str) -> dict[str, str]:
    return {"alertname": name, "starts_at": starts_at}


def test_only_undecided_and_overdue_keys_are_listed() -> None:
    """Defect class: an undecided or overdue key is missing, or a decided one or a wait is listed as a fault."""
    alerts = [
        _alert("NewAlert", "2026-11-29T01:00:00+00:00"),
        _alert("OldAlert", "2026-11-29T02:00:00+00:00"),
        _alert("OldAlert", "2026-11-26T02:00:00+00:00"),
        _alert("DecidedAlert", "2026-11-20T02:00:00+00:00"),
        _alert("LateAlert", "2026-11-19T02:00:00+00:00"),
    ]
    failures = {
        "run:work_not_pushed": 5,
        "run:no_commits": 9,
        "admission:lane_full": 70,
        "run:cancelled": 3,
        "run:orchestrator_handoff": 6,
        "run:orchestrator_blocked": 1,
    }
    text = health_round.section(now=NOW, fetch=_fetch(alerts, failures), card_body=lambda *_: CARD, query=FLAT)
    assert text.splitlines() == [
        "Decisions due: 5. Write each into the table of agentic-machinery/machinery#2897.",
        "- LateAlert: warning since 19 Nov 02:00 UTC. Its date has passed: 2026-11-20, owner driver-a.",
        "- OldAlert: warning since 26 Nov 02:00 UTC. OLDER THAN A DAY, no decision.",
        "- NewAlert: warning since 29 Nov 01:00 UTC. New, no decision.",
        "- run:work_not_pushed: 5 in 24 hours. New, no decision.",
        "- run:orchestrator_blocked: 1 in 24 hours. New, no decision.",
        "Readings that got clearly worse: none.",
    ]


def test_a_long_list_says_how_many_it_leaves_out() -> None:
    """Defect class: the list is cut without a word."""
    failures = {f"run:cause_{number}": 1 for number in range(23)}
    lines = health_round.section(now=NOW, fetch=_fetch([], failures), card_body=lambda *_: "", query=FLAT).splitlines()
    assert lines[0].startswith("Decisions due: 23.") and lines[-2] == "- and 3 more" and len(lines) == 23


def _raising(error: Exception) -> Any:
    def read(*_: object) -> Any:
        raise error

    return read


@pytest.mark.parametrize(
    ("fetch", "card", "source"),
    [
        (lambda _url, _timeout: {"status": "unavailable", "alerts": []}, lambda *_: CARD, "the warnings"),
        (
            lambda url, _timeout: {"status": "ok", "alerts": []} if "alerts" in url else {},
            lambda *_: CARD,
            "the failed runs",
        ),
        (_raising(http.client.IncompleteRead(b"private")), lambda *_: CARD, "the warnings"),
        (_fetch([], {}), _raising(sqlite3.OperationalError("private")), "the decisions on the card"),
        (_fetch([], {}), lambda *_: "| `A` | x | y | 2026-13-01 |", "the decisions on the card"),
    ],
)
def test_an_unreadable_source_is_named(fetch: Any, card: Any, source: str) -> None:
    """Defect class: a source that cannot be read is reported as "none due"."""
    text = health_round.section(now=NOW, fetch=fetch, card_body=card, query=FLAT)
    assert text.startswith(f"Decisions due: UNKNOWN, {source} could not be read (") and "private" not in text


@pytest.mark.parametrize("fetch", [_fetch([], {}), _raising(TimeoutError("private"))])
def test_the_catalog_review_is_announced_a_week_before_it_blocks_releases(
    monkeypatch: pytest.MonkeyPatch, fetch: Any
) -> None:
    """Defect class: the catalog's review expires unannounced, or a Monitor that is down hides the notice."""

    def text(reviewed_on: str) -> str:
        catalog = {"reviewed_on": reviewed_on, "refresh_after_days": 30}
        monkeypatch.setattr(health_round, "load_model_catalog", lambda: catalog)
        return health_round.section(now=NOW, fetch=fetch, card_body=lambda *_: CARD, query=FLAT)

    assert "model catalog" not in text("2026-11-07")  # eight days left
    due = "- model catalog: review it again by 2026-12-06; after that no release can be installed. Owner claude-cto."
    assert due in text("2026-11-06").splitlines() and "Decisions due: none" not in text("2026-11-06")
    assert "review it again by 2026-11-28;" in text("2026-10-29")  # already expired


def test_all_decided_is_said_in_words() -> None:
    """Defect class: an empty section cannot be told from a section that did not run."""
    assert health_round.section(now=NOW, fetch=_fetch([], {}), card_body=lambda *_: CARD, query=FLAT).startswith(
        "Decisions due: none."
    )


def _readings(query: Any, card: str = "") -> list[str]:
    text = health_round.section(now=NOW, fetch=_fetch([], {}), card_body=lambda *_: card, query=query)
    return text.splitlines()[1:]


@pytest.mark.parametrize("values", [(0.5, 0.2, 0.2), (0.4, 0.38, 0.1), (0.4, 0.1, 0.38), (1.0, 0.0, 0.0)])
def test_a_reading_above_the_week_or_the_month_is_named(values: tuple[float, ...]) -> None:
    """Defect class: a slow rise hides because the last week rose with it, or a rise from zero is skipped."""
    lines = _readings(_values(*values), "| `reading:waste_share` | repair | driver-a | 2026-12-01 |")
    assert lines[0] == "Readings that got clearly worse: 5." and len(lines) == 6
    assert lines[1].startswith(f"- reading:waste_share, token waste share (7 days): {values[0]:.3g}. The 7 days before")
    assert lines[1].endswith("Owner driver-a, by 2026-12-01.")
    assert lines[2].endswith("Owner claude-cto, no decision yet.")


def test_a_usual_change_is_not_named() -> None:
    """Defect class: normal movement is reported as worse each day."""
    assert _readings(_values(1.1, 1.0, 1.0)) == ["Readings that got clearly worse: none."]


@pytest.mark.parametrize(
    ("query", "shown"),
    [
        (_values(None, 1.0, 1.0), "UNKNOWN. The 7 days before 1, the 30 days before 1."),
        (_values(1.0, None, 1.0), "1. The 7 days before UNKNOWN, the 30 days before 1."),
        (_values(float("nan"), 1.0, 1.0), "UNKNOWN. The 7 days before 1, the 30 days before 1."),
        (_values(9.0, 1.0, 1.0, hours=50), "9. The 7 days before UNKNOWN, the 30 days before UNKNOWN."),
    ],
)
def test_a_reading_that_cannot_be_judged_is_unknown(query: Any, shown: str) -> None:
    """Defect class: a missing average looks healthy, or a few samples pass as a whole week and name a false rise."""
    lines = _readings(query)
    assert lines[:2] == ["Readings that got clearly worse: none.", "Readings that could not be judged fully: 5."]
    assert len(lines) == 7 and all(line.endswith(shown) for line in lines[2:])


def test_a_rise_is_named_although_one_average_is_missing() -> None:
    """Defect class: a gap in one average hides a rise that the other one proves."""
    lines = _readings(_values(5.0, None, 1.0))
    assert lines[0] == "Readings that got clearly worse: 5." and "The 7 days before UNKNOWN" in lines[1]


def test_one_failed_query_leaves_the_other_readings() -> None:
    """Defect class: one timeout removes every reading, and the decisions too."""

    def query(text: str) -> list[dict[str, Any]]:
        if "lu:token_waste_share" in text:
            raise TimeoutError("private")
        return _values(5.0, 1.0, 1.0)(text)

    text = health_round.section(now=NOW, fetch=_fetch([], {}), card_body=lambda *_: CARD, query=query)
    assert text.startswith("Decisions due: none.") and "private" not in text
    assert "Readings that got clearly worse: 4." in text and "Readings that could not be judged fully: 1." in text


@pytest.mark.parametrize(
    ("card", "owner"),
    [
        (lambda *_: "| `reading:waste_share` | repair | driver-a | 2026-12-01 |", "driver-a, by 2026-12-01."),
        (_raising(OSError("private")), "claude-cto, the card could not be read."),
    ],
)
def test_the_owner_of_a_reading_does_not_depend_on_the_warnings(card: Any, owner: str) -> None:
    """Defect class: a Monitor that is down turns a decided reading into an undecided one."""
    text = health_round.section(
        now=NOW, fetch=_raising(TimeoutError("private")), card_body=card, query=_values(5.0, 1.0, 1.0)
    )
    waste = next(line for line in text.splitlines() if "reading:waste_share" in line)
    assert text.startswith("Decisions due: UNKNOWN") and waste.endswith(f"Owner {owner}")


def test_settings_without_a_reading_are_refused() -> None:
    """Defect class: an empty watch list reports that nothing got worse."""
    settings = {**load_config("health_round.yaml").data, "readings": {}}
    with pytest.raises(ConfigOverrideError, match="at least one reading"):
        _validate_health_round(settings, Path("health_round.yaml"))

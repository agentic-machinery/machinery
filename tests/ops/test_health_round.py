"""The daily list of undecided warnings and failure groups (#2897).

Defect class: a warning or failure group without a decision, or with a passed date, is left out of the daily report,
or a source that cannot be read looks like "all is decided".
"""

from __future__ import annotations

import http.client
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import pytest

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
    text = health_round.section(now=NOW, fetch=_fetch(alerts, failures), card_body=lambda *_: CARD)
    assert text.splitlines() == [
        "Decisions due: 5. Write each into the table of agentic-machinery/machinery#2897.",
        "- LateAlert: warning since 19 Nov 02:00 UTC. Its date has passed: 2026-11-20, owner driver-a.",
        "- OldAlert: warning since 26 Nov 02:00 UTC. OLDER THAN A DAY, no decision.",
        "- NewAlert: warning since 29 Nov 01:00 UTC. New, no decision.",
        "- run:work_not_pushed: 5 in 24 hours. New, no decision.",
        "- run:orchestrator_blocked: 1 in 24 hours. New, no decision.",
    ]


def test_a_long_list_says_how_many_it_leaves_out() -> None:
    """Defect class: the list is cut without a word."""
    failures = {f"run:cause_{number}": 1 for number in range(23)}
    lines = health_round.section(now=NOW, fetch=_fetch([], failures), card_body=lambda *_: "").splitlines()
    assert lines[0].startswith("Decisions due: 23.") and lines[-1] == "- and 3 more" and len(lines) == 22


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
    text = health_round.section(now=NOW, fetch=fetch, card_body=card)
    assert text.startswith(f"Decisions due: UNKNOWN, {source} could not be read (") and "private" not in text


def test_all_decided_is_said_in_words() -> None:
    """Defect class: an empty section cannot be told from a section that did not run."""
    assert health_round.section(now=NOW, fetch=_fetch([], {}), card_body=lambda *_: CARD).startswith(
        "Decisions due: none."
    )

"""The calendar of the regular prompts: what starts, what waits, what is late (#3729)."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from lu_machinery import regular_prompts as rp
from lu_machinery.api import page_history
from lu_machinery.signals.detectors.regular_prompts import WATCHER_OUTCOMES, detect_regular_prompts
from lu_machinery.signals.registry import load_registry
from lu_machinery.signals.types import ReadingStatus

NIGHT = datetime(2026, 12, 27, 0, 30, tzinfo=UTC)
NEW_YEAR = datetime(2027, 1, 2, 0, 5, tzinfo=UTC)


def _dated(name: str, **fields: Any) -> dict[str, Any]:
    return {"id": name, "name": name.title(), "rhythm": "every week", "when": "date", "next": "2027-01-02",
            "every": {"days": 7}, "families": ["gpt", "claude", "gemini"], "order": f"orders/{name}.md",
            "start": ["--repo", "machinery", "--path", f"docs/{name}"], **fields}


def _listed(task: str, prompt: str | None, **fields: Any) -> dict[str, Any]:
    return {"task": task, "prompt": prompt, "run": "2026-12-27", "not_before": "2026-12-27T00:10:00Z",
            "args": ["--task", task], **fields}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """A batch_state with two weekly prompts, one without a date and tonight's list."""
    (tmp_path / "tasks").mkdir()
    orders = tmp_path / rp.DIR_NAME / "orders"
    orders.mkdir(parents=True)
    for name in ("walk", "silent"):
        (orders / f"{name}.md").write_text(
            "Card: agentic-machinery/machinery#1\nX-Agent: AGENT/{{task}}\nTask-ID: {{task}}\nAfter {{last_task}}, run {{run}}\n")
    _save(tmp_path, {"schema_version": rp.SCHEMA_VERSION, "models": {
        "gpt": "gpt-6.3-astra", "claude": "claude-opus-5-6", "gemini": "gemini-4-neon-high"},
        "prompts": [_dated("walk", runs=[{"run": "2026-12-26", "day": "2026-12-26", "models": ["gpt-6.3-astra"], "short": "11"}]),
                    _dated("silent"), {"id": "diet", "name": "Diet", "rhythm": "first run", "when": "hand"}],
        "list": [_listed("cto-first", "diet"), _listed("cto-repair", None), _listed("cto-second", "diet")]})
    return tmp_path


def _save(root: Path, document: dict[str, Any]) -> None:
    (root / rp.DIR_NAME / "calendar.json").write_text(json.dumps(document), encoding="utf-8")


def _edit(root: Path, prompt: str, **fields: Any) -> None:
    document = rp.read(root)
    next(item for item in document["prompts"] if item["id"] == prompt).update(fields)
    _save(root, document)


def _task(root: Path, task: str, status: str = "running", **fields: Any) -> Path:
    path = root / "tasks" / f"{task}.json"
    path.write_text(json.dumps({"task_id": task, "run_nonce": "d" * 32, "status": status, "repo": "machinery",
                                "resolved_model": "gpt-6.3-astra", "running_at": "2026-12-27T00:20:00Z", **fields}))
    return path


def _ready(root: Path, now: datetime) -> list[str]:
    return [entry["task"] for entry in rp.tick(root, {}, now)["ready"]]


def test_the_list_keeps_its_order_and_waits_for_its_hour(root: Path) -> None:
    """Defect class: tonight's list starts early, in another order, or before the prompts with a date are told apart."""
    assert _ready(root, NIGHT - timedelta(minutes=30)) == []
    assert _ready(root, NIGHT) == ["cto-first", "cto-repair", "cto-second"]


@pytest.mark.parametrize("status", ["spawning", "running", "done", "failed"])
def test_a_started_task_never_starts_again_even_when_its_record_was_archived(root: Path, status: str) -> None:
    """Defect class: a restart of the starter, a failed run or the archiving of a task record starts a task twice."""
    record = _task(root, "cto-first", status, finished_at=None if status in rp.LIVE else "2026-12-27T00:25:00Z")
    assert _ready(root, NIGHT) == ["cto-repair", "cto-second"]
    if status not in rp.LIVE:
        record.unlink()
        assert _ready(root, NIGHT) == ["cto-repair", "cto-second"]


def test_an_unreadable_record_or_history_holds_the_prompt_back(root: Path) -> None:
    """Defect class: "could not be read" is taken for "was never started"."""
    (root / "tasks" / "cto-first.json").write_text("{", encoding="utf-8")
    answer = rp.tick(root, {}, NIGHT)
    assert [entry["task"] for entry in answer["ready"]] == ["cto-repair"]
    assert answer["waiting"]["cto-first"] == answer["waiting"]["cto-second"] == "not_readable"


def test_a_dated_run_gets_its_own_order_and_another_family(root: Path) -> None:
    """Defect class: a weekly run starts with last week's order or task name, or with the family that ran last."""
    page_history.add(root, "prompt/walk", {"tasks": [
        {"task_id": "prompt-walk-20261219", "run_nonce": "e" * 32, "status": "done", "model": "claude-opus-5-6",
         "started_at": "2026-12-19T01:00:00Z", "finished_at": "2026-12-19T02:00:00Z"}]})
    _save(root, {**rp.read(root), "list": []})
    entry = rp.tick(root, {}, NEW_YEAR)["ready"][0]
    assert entry["task"] == "prompt-walk-20270102"
    assert [args[args.index("--family") + 1] for args in entry["tries"]] == ["gemini", "claude"]
    order = Path(entry["tries"][0][-1]).read_text(encoding="utf-8")
    assert "\nPage: prompt/walk\n" in order and "Task-ID: prompt-walk-20270102\n" in order
    assert "After prompt-walk-20261219, run 2027-01-02" in order


def test_an_order_with_an_open_gap_starts_nothing(root: Path) -> None:
    """Defect class: an agent gets an order with a placeholder in it."""
    (root / rp.DIR_NAME / "orders" / "silent.md").write_text("Task-ID: {{task}}\nRead {{report}}\n")
    answer = rp.tick(root, {}, NEW_YEAR)
    assert answer["waiting"]["prompt-silent-20270102"] == "order_unusable"
    assert "prompt-silent-20270102" not in [entry["task"] for entry in answer["ready"]]


@pytest.mark.parametrize(("every", "first", "today", "expected"), [
    ({"days": 7}, "2026-12-26", "2027-01-08", ("2027-01-02", "2027-01-09")),
    ({"months": 1}, "2026-12-26", "2027-01-26", ("2027-01-26", "2027-02-26")),
    ({"months": 1}, "2026-12-31", "2027-03-01", ("2027-02-28", "2027-03-31")),
    ({"months": 3}, "2027-03-26", "2027-01-01", (None, "2027-03-26")),
])
def test_dates_over_the_year_and_short_months(every: dict[str, int], first: str, today: str, expected: tuple[str | None, str]) -> None:
    """Defect class: a run is lost or doubled at the change of the year, or moves after a short month."""
    came, following = rp.dates({"next": first, "every": every}, date.fromisoformat(today))
    assert (came and came.isoformat(), following.isoformat()) == expected


def test_prompts_that_exclude_each_other_and_a_prompt_that_waits_for_another(root: Path) -> None:
    """Defect class: two prompts that change the same things run at once, or tickets close before promises are read."""
    _edit(root, "diet", not_with=["walk"])
    _edit(root, "silent", after=["walk"])
    _save(root, {**rp.read(root), "list": []})
    assert _ready(root, NEW_YEAR) == ["prompt-walk-20270102"]
    _save(root, {**rp.read(root), "list": [_listed("cto-first", "diet")]})
    _task(root, "cto-first")
    assert rp.tick(root, {}, NEW_YEAR)["waiting"] == {
        "prompt-walk-20270102": "other_prompt", "prompt-silent-20270102": "other_prompt"}


def test_a_failed_run_is_repeated_only_on_order(root: Path) -> None:
    """Defect class: a run that fails is started over and over and eats the allowance."""
    _save(root, {**rp.read(root), "list": []})
    _task(root, "prompt-walk-20270102", "failed", finished_at="2027-01-02T01:00:00Z")
    later = NEW_YEAR + timedelta(days=1)
    assert _ready(root, later) == ["prompt-silent-20270102"]
    rp.change(root, "walk", {"again": {"run": "2027-01-02", "shift": 2}}, why="one more try", now=later)
    assert _ready(root, later) == ["prompt-walk-20270102-s2", "prompt-silent-20270102"]


def test_two_writers_at_once_lose_no_decision_and_the_old_value_stays(root: Path) -> None:
    """Defect class: two entries at the same moment overwrite each other, or nobody can tell what was agreed before."""
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda n: rp.change(root, "diet", {"rhythm": f"rhythm {n}"}, why=str(n), now=NIGHT), range(16)))
    agreed = next(prompt for prompt in rp.read(root)["prompts"] if prompt["id"] == "diet")["agreed"]
    assert sorted(int(entry["why"]) for entry in agreed) == list(range(16))
    assert [entry["before"] for entry in agreed[1:]] == [entry["after"] for entry in agreed[:-1]]


def test_a_wrong_or_secret_entry_changes_nothing(root: Path) -> None:
    """Defect class: one bad entry damages the calendar for every reader, or puts a secret into it."""
    before = (root / rp.DIR_NAME / "calendar.json").read_bytes()
    for prompt, values, code in (("walk", {"every": {"weeks": 1}}, "calendar_damaged"), ("walk", {"next": "soon"}, "calendar_damaged"),
                                 ("walk", {"again": 2}, "calendar_damaged"),
                                 ("nobody", {"next": "2027-01-02"}, "unknown_prompt"),
                                 ("walk", {"rhythm": "ghp_" + "a1B2" * 9}, "text_refused")):
        with pytest.raises(rp.CalendarError) as refused:
            rp.change(root, prompt, values, why="test", now=NIGHT)
        assert refused.value.code == code
    assert (root / rp.DIR_NAME / "calendar.json").read_bytes() == before


def _readings(root: Path, now: datetime) -> dict[str, tuple[ReadingStatus, str]]:
    spec = next(signal for signal in load_registry().signals if signal.id == "regular-prompts-late")
    return {one.subject: (one.status, one.reason_code) for one in detect_regular_prompts(spec, now=now, batch_state=root).readings}


def test_the_alarm_names_what_is_late_and_is_silent_otherwise(root: Path) -> None:
    """Defect class: a prompt never starts, the starter dies or a result is never written down, and nobody hears it."""
    _save(root, {**rp.read(root), "list": []})
    assert _readings(root, NIGHT) == {"_all": (ReadingStatus.CLEAR, "prompts_on_time")}
    rp.tick(root, {"prompt-walk-20270102": "meter_unreadable"}, NEW_YEAR)
    assert rp.starter(root)[1]["prompt-walk-20270102"] == "meter_unreadable"
    assert "_all" in _readings(root, NEW_YEAR + timedelta(minutes=50))
    assert _readings(root, NEW_YEAR + timedelta(hours=2)) == {"starter": (ReadingStatus.BREACHED, "starter_silent")}

    late = NEW_YEAR + timedelta(days=1, hours=2)
    for task in ("prompt-walk-20270102", "prompt-silent-20270102"):
        assert _readings(root, late)[task] == (ReadingStatus.BREACHED, "prompt_late")
        _task(root, task, "done", finished_at=(late - timedelta(days=1, hours=1)).isoformat())
    assert {reason for _, reason in _readings(root, late).values()} == {"result_missing"}
    for prompt in ("walk", "silent"):
        rp.change(root, prompt, {"short": "3 repairs"}, why="report read", now=late, run="2027-01-02")
    assert "_all" in _readings(root, late)
    rp.change(root, "walk", {"again": {"run": "2027-01-02", "shift": 2}}, why="one more try", now=late)
    _task(root, "prompt-walk-20270102-s2", "done", finished_at=(late + timedelta(hours=1)).isoformat())
    assert _readings(root, late + timedelta(days=2)) == {"walk:2027-01-02": (ReadingStatus.BREACHED, "result_missing")}


@pytest.mark.parametrize("content", [None, "{", '{"schema_version": "other"}'])
def test_a_missing_or_damaged_calendar_starts_nothing_and_rings(root: Path, content: str | None) -> None:
    """Defect class: without its calendar the machine is quiet and looks as if everything were done."""
    path = root / rp.DIR_NAME / "calendar.json"
    path.unlink() if content is None else path.write_text(content, encoding="utf-8")
    with pytest.raises(rp.CalendarError):
        rp.tick(root, {}, NIGHT)
    assert _readings(root, NIGHT) == {"calendar": (ReadingStatus.BREACHED, "calendar_unusable")}
    assert set(WATCHER_OUTCOMES) == {"prompt_late", "starter_silent", "result_missing", "history_unreadable"}

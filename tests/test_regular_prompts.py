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
from lu_machinery.dispatcher.cli import _dispatch_page
from lu_machinery.signals.detectors.regular_prompts import detect_regular_prompts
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
    (tmp_path / rp.DIR_NAME / "orders").mkdir(parents=True)
    for name in ("walk", "silent"):
        (tmp_path / rp.DIR_NAME / "orders" / f"{name}.md").write_text(
            "Card: a/b#1\nX-Agent: AGENT/{{task}}\nTask-ID: {{task}}\nAfter {{last_task}}, run {{run}}\nPage: old/one")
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
    return [entry["task"] for entry in rp.tick(root, {}, now)["start_one_of"]]


def test_the_list_keeps_its_order_and_waits_for_its_hour(root: Path) -> None:
    """Defect class: tonight's list starts early, in another order, or before the prompts with a date are told apart."""
    assert _ready(root, NIGHT - timedelta(minutes=30)) == []
    assert _ready(root, NIGHT) == ["cto-first", "cto-repair", "cto-second"]


@pytest.mark.parametrize("status", ["spawning", "running", "done", "failed"])
def test_a_started_task_never_starts_again_even_when_its_record_was_archived(root: Path, status: str) -> None:
    """Defect class: a restart of the starter, a failed run or the archiving of a task record starts a task twice."""
    record = _task(root, "cto-first", status, finished_at=None if status in ("spawning", "running") else "2026-12-27T00:25:00Z")
    (root / "tasks" / "archive").mkdir()
    record.rename(root / "tasks" / "archive" / record.name)  # archived while nobody looked
    assert _ready(root, NIGHT) == ["cto-repair", "cto-second"]
    if status not in ("spawning", "running"):
        (root / "tasks" / "archive" / record.name).unlink()  # and later only the history knows it
        assert _ready(root, NIGHT) == ["cto-repair", "cto-second"]


def test_an_unreadable_record_or_history_holds_the_prompt_back(root: Path) -> None:
    """Defect class: "could not be read" is taken for "was never started"."""
    (root / "tasks" / "cto-first.json").write_text("{", encoding="utf-8")
    answer = rp.tick(root, {}, NIGHT)
    assert [entry["task"] for entry in answer["start_one_of"]] == ["cto-repair"]
    assert answer["waiting"]["cto-first"] == answer["waiting"]["cto-second"] == "not_readable"


def test_a_dated_run_gets_its_own_order_and_another_family(root: Path) -> None:
    """Defect class: a weekly run starts with last week's order or task name, with the family that ran last, or with an
    order that still has a gap in it."""
    page_history.add(root, "prompt/walk", {"tasks": [
        {"task_id": "prompt-walk-20261219", "run_nonce": "e" * 32, "status": "done", "model": "unknown",
         "started_at": "2026-12-26T01:00:00Z", "finished_at": "2026-12-26T02:00:00Z"}]})
    _task(root, "prompt-walk-20261219", "done", resolved_model="unknown", model="claude-opus-5-6")  # the history could not tell the model
    _save(root, {**rp.read(root), "list": []})
    entry = rp.tick(root, {}, NEW_YEAR)["start_one_of"][0]
    assert entry["task"] == "prompt-walk-20270102"
    assert [args[args.index("--family") + 1] for args in entry["tries"]] == ["gemini", "gpt"]
    order = Path(entry["tries"][0][-1]).read_text(encoding="utf-8")
    assert _dispatch_page(None, order) == "prompt/walk" and "Task-ID: prompt-walk-20270102\n" in order
    assert "After prompt-walk-20261219, run 2027-01-02" in order
    (root / rp.DIR_NAME / "orders" / "silent.md").write_text("Task-ID: {{task}}\nRead {{report}}\n")
    answer = rp.tick(root, {}, NEW_YEAR)
    assert [entry["task"] for entry in answer["start_one_of"]] == ["prompt-walk-20270102"]
    assert answer["waiting"]["prompt-silent-20270102"] == "order_unusable"


@pytest.mark.parametrize(("every", "first", "today", "expected"), [
    ({"days": 7}, "2026-12-26", "2027-01-08", ("2027-01-02", "2027-01-09")),
    ({"months": 1}, "2026-12-26", "2027-01-26", ("2027-01-26", "2027-02-26")),
    ({"months": 1}, "2026-12-31", "2027-03-01", ("2027-02-28", "2027-03-31")),
    ({"months": 3}, "2027-03-26", "2027-01-01", (None, "2027-03-26")),
])
def test_dates_over_the_year_and_short_months(every: dict[str, int], first: str, today: str, expected: tuple[str | None, str]) -> None:
    """Defect class: a run is lost or doubled at the change of the year, or moves after a short month."""
    newest, following, _ = rp.dates({"next": first, "every": every}, date.fromisoformat(today))
    assert (newest and newest.isoformat(), following.isoformat()) == expected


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


def test_a_listed_order_gets_the_label_of_its_prompt(root: Path) -> None:
    """Defect class: a run from the list has no page label, so while it goes its messages are kept with their text."""
    (root / "brief.md").write_text("Card: a/b#1", encoding="utf-8")
    _save(root, {**rp.read(root), "list": [_listed(task, prompt, args=["--task", task, "--brief", str(root / "brief.md")])
                                          for task, prompt in (("cto-first", "diet"), ("cto-repair", None))]})
    first, repair = (Path(one["tries"][0][3]).read_text(encoding="utf-8") for one in rp.tick(root, {}, NIGHT)["start_one_of"])
    assert (_dispatch_page(None, first), _dispatch_page(None, repair)) == ("prompt/diet", None)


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
    """Defect class: one bad entry damages the calendar for every reader, stops prompts for good, or puts a secret into it."""
    _edit(root, "silent", after=["walk"])
    before = (root / rp.DIR_NAME / "calendar.json").read_bytes()
    wrong: dict[str, list[dict[str, Any]]] = {
        "calendar_damaged": [{"every": {"weeks": 1}}, {"every": {"days": 10**9}}, {"next": "soon"}, {"again": {"run": "20270102", "shift": 2}},
                             {"after": ["silent"]}, {"after": ["walk"]}, {"nxt": "2027-01-09"}, {"what": "x" * 5_000_000}, {"issue": True}, {"issue": ""}],
        "entry_refused": [{}, {"runs": []}], "text_refused": [{"rhythm": "ghp_" + "a1B2" * 9}]}
    for code, values in ((code, one) for code, entries in wrong.items() for one in entries):
        with pytest.raises(rp.CalendarError) as refused:
            rp.change(root, "walk", values, why="test", now=NIGHT)
        assert refused.value.code == code
    for values in ({"shrt": "11 mistakes"}, {"private": "yes"}, {"status": "failed"}, {"agents": ""}, {"agents": True}, {"findings": []},
                   {"findings": {"cto-walk1": 1}}, {"findings": {"reported": ""}}, {"findings": {"reported": True}}):
        with pytest.raises(rp.CalendarError):
            rp.change(root, "walk", values, why="test", now=NIGHT, run="2027-01-02")
    assert (root / rp.DIR_NAME / "calendar.json").read_bytes() == before


def _readings(root: Path, now: datetime) -> dict[str, str]:
    """What rings, and with a question mark what is unknown; nothing when all is well."""
    specs = [signal for signal in load_registry().signals if signal.id.startswith("regular-prompts-")]
    return {one.subject + "?" * (one.status is ReadingStatus.UNKNOWN): one.reason_code
            for spec in specs for one in detect_regular_prompts(spec, now=now, batch_state=root).readings
            if one.status is not ReadingStatus.CLEAR}


def test_the_alarm_names_what_is_late_and_is_silent_otherwise(root: Path) -> None:
    """Defect class: a prompt never starts, the starter dies or a result is never written down, and nobody hears it."""
    _save(root, {**rp.read(root), "list": []})
    rp.tick(root, {"prompt-walk-20270102": "meter_unreadable"}, NEW_YEAR)
    assert rp.starter(root)[1]["prompt-walk-20270102"] == "meter_unreadable"
    assert _readings(root, NIGHT) == _readings(root, NEW_YEAR + timedelta(minutes=50)) == {}
    assert _readings(root, NEW_YEAR + timedelta(hours=2)) == {"starter": "starter_silent"}

    late = NEW_YEAR + timedelta(days=1, hours=2)
    for day in (late, late + timedelta(days=7)):  # still late when the next date has come
        assert _readings(root, day)["walk"] == _readings(root, day)["silent"] == "prompt_late"
    for name in ("walk", "silent"):
        _task(root, f"prompt-{name}-20270102", "done", finished_at=(late - timedelta(days=1, hours=1)).isoformat())
        assert _readings(root, late)[name] == _readings(root, late + timedelta(days=6))[name] == "result_missing"
    for prompt in ("walk", "silent"):
        rp.change(root, prompt, {"short": "wrong"}, why="mixed up", now=late, run="2027-01-02")
        rp.change(root, prompt, {"short": " ", "models": ["gpt-6.3-astra"]}, why="no words yet", now=late, run="2027-01-02")
        assert _readings(root, late)[prompt] == "result_missing"
        reported = rp.change(root, prompt, {"short": "3 repairs"}, why="report read", now=late, run="2027-01-02")
        assert [one["runs"][-1]["day"] for one in reported["prompts"] if one["id"] == prompt] == ["2027-01-02"]  # not the day of the report
    assert _readings(root, late) == {}
    rp.change(root, "walk", {"again": {"run": "2027-01-02", "shift": 2}}, why="one more try", now=late)
    _task(root, "prompt-walk-20270102-s2", "done", finished_at=(late + timedelta(hours=1)).isoformat())
    rp.change(root, "walk", {"worth": "low"}, why="no words about the second try", now=late + timedelta(hours=2), run="2027-01-02")
    assert _readings(root, late + timedelta(days=2)) == {"walk": "result_missing"}
    new = rp.change(root, "walk", {"short": "2 more"}, why="report read", now=late + timedelta(hours=3), run="2027-01-02")
    run = next(one["runs"][-1] for one in new["prompts"] if one["id"] == "walk")
    assert (run["short"], "worth" in run) == ("2 more", False)  # nothing of the first report stands beside the second


def test_a_run_that_is_still_going_holds_back_the_next_date(root: Path) -> None:
    """Defect class: a run that takes longer than a week is forgotten, and the next one starts beside it."""
    _save(root, {**rp.read(root), "list": []})
    _task(root, "prompt-walk-20270102")
    answer = rp.tick(root, {}, NEW_YEAR + timedelta(days=7))
    assert answer["live"] == ["prompt-walk-20270102"]
    assert answer["waiting"]["prompt-walk-20270109"] == "still_running"
    rp.change(root, "walk", {"next": "2027-01-23", "every": {"days": 1}}, why="another day", now=NEW_YEAR)
    moved = rp.tick(root, {}, NEW_YEAR + timedelta(days=30))
    assert (moved["live"], moved["waiting"]["prompt-walk-20270201"]) == (["prompt-walk-20270102"], "still_running")
    assert _readings(root, NEW_YEAR + timedelta(days=30))["walk"] == "prompt_late"  # since the 23rd, not since today


def test_an_open_case_stays_open_while_its_proof_cannot_be_read(root: Path) -> None:
    """Defect class: a case is closed as repaired because the history or the calendar behind it became unreadable."""
    _save(root, {**rp.read(root), "list": []})
    _task(root, "prompt-walk-20270102", "done", finished_at="2027-01-02T01:00:00Z")
    rp.tick(root, {}, NEW_YEAR)
    later = NEW_YEAR + timedelta(days=2)
    assert _readings(root, later)["walk"] == "result_missing"
    (root / "page-history/prompt/walk.json").write_text("{", encoding="utf-8")
    assert _readings(root, later)["walk"] == "history_unreadable"
    (root / rp.DIR_NAME / "calendar.json").write_text("{", encoding="utf-8")
    assert _readings(root, later) == {"calendar": "calendar_unusable", "calendar?": "calendar_unusable"}  # only unknown: the loop keeps all


@pytest.mark.parametrize("content", [None, "{", '{"schema_version": "other"}'])
def test_a_missing_or_damaged_calendar_starts_nothing_and_rings(root: Path, content: str | None) -> None:
    """Defect class: without its calendar the machine is quiet and looks as if everything were done."""
    path = root / rp.DIR_NAME / "calendar.json"
    path.unlink() if content is None else path.write_text(content, encoding="utf-8")
    with pytest.raises(rp.CalendarError):
        rp.tick(root, {}, NIGHT)
    assert _readings(root, NIGHT)["calendar"] == "calendar_unusable"

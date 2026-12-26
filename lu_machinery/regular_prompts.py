"""The calendar of the regular prompts: which prompt runs when, with which model, and what came of it (#3729).

The starter, the alarm and the Monitor page read one file, ``batch_state/regular-prompts/calendar.json``. A name is offered
only while neither the task store (archive included) nor the page history (``prompt/<id>``) knows it. Nothing is reserved:
the dispatcher creates a name only once (``dispatcher.store.create``). What cannot be read is never "not started".
"""

from __future__ import annotations

import argparse
import calendar as months
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from graphlib import TopologicalSorter
from pathlib import Path
from typing import Any

from lu_machinery.api import page_history
from lu_machinery.common import json_depth
from lu_machinery.dispatcher import store
from lu_machinery.state_paths import batch_state_dir
from lu_machinery.telemetry import emit

SCHEMA_VERSION = "regular-prompts-calendar.v1"
DIR_NAME = "regular-prompts"
STARTER_SILENT = timedelta(hours=1)  # not-a-parameter: agreed limit of the plan (#3729, point 11)
PATIENCE = timedelta(days=3)  # not-a-parameter: agreed limit of the plan (#3729, point 11)
PATIENCE_WEEKLY = timedelta(days=1)  # not-a-parameter: agreed limit of the plan (#3729, point 11)
WEEKLY = {"days": 7}  # not-a-parameter: what "every week" means
RESULT_MISSING = timedelta(days=1)  # not-a-parameter: agreed limit of the plan (#3729, point 11)
PROMPT_FIELDS = frozenset(("id", "name", "what", "issue", "rhythm", "when", "every", "next", "next_words", "families", "order", "start",
                           "not_with", "after", "again", "agreed", "runs", "no_pull_request"))
RUN_FIELDS = frozenset(("run", "day", "tasks", "models", "status", "short", "text", "text_share", "agents", "findings", "worth",
                        "worth_words", "title", "project", "private", "lang", "verdict", "link", "written_at"))
# Words are a whole report: they replace all that was written about the result of the run before.
_WORDS = ("short", "text", "title")
_RESULT = frozenset((*_WORDS, "status", "text_share", "agents", "findings", "worth", "worth_words", "lang", "verdict", "link"))
_FINDINGS = frozenset(("reported", "confirmed", "false_alarms", "opened", "merged"))
_DAY = re.compile(r"\d{4}-\d\d-\d\d")
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_TASK = re.compile(r"[a-z0-9][a-z0-9._-]{0,99}")
_MAX_BYTES = 4 * 1024 * 1024  # not-a-parameter: structural read guard of one local file
_MAX_STEP = 3660  # not-a-parameter: ten years in days, so that every date can be computed
_MAX_DEPTH = 16  # not-a-parameter: JSON parser stack-depth guard


class CalendarError(RuntimeError):
    """The calendar cannot be used; ``code`` says why, without a path."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def moment(value: str) -> datetime:
    when = datetime.fromisoformat(value)
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _date(value: str) -> date:
    _need(bool(_DAY.fullmatch(value)), "a date is not written as 2027-01-02")
    return date.fromisoformat(value)


def _count(value: object) -> bool:
    return value is None or (type(value) is int and value >= 0)


def _need(wanted: bool, what: str) -> None:
    if not wanted:
        raise ValueError(what)


def _typed(row: Mapping[str, Any], texts: Sequence[str], lists: Sequence[str]) -> None:
    """Refuse a field of the wrong type; a text may be absent or null, a list only absent."""
    for name in texts:
        _need(isinstance(row.get(name), (str, type(None))), name)
    for name in lists:
        _need(isinstance(items := row.get(name, []), list) and all(isinstance(item, str) for item in items), name)


def _unique(names: Sequence[str], shape: re.Pattern[str]) -> None:
    _need(len(set(names)) == len(names) and all(shape.fullmatch(name) for name in names), "a name is wrong or stands there twice")


def validate(document: Any) -> dict[str, Any]:
    """The calendar itself when every reader can use it, else ``CalendarError``."""
    calendar: dict[str, Any] = document
    where = "file"
    try:
        _need(document["schema_version"] == SCHEMA_VERSION, "schema_version")
        ids = [prompt["id"] for prompt in document["prompts"]]
        _unique([*ids, "other"], _ID)  # "other" is the place of a listed task without a prompt
        for prompt in document["prompts"]:
            where = prompt["id"]
            _need(prompt.keys() <= PROMPT_FIELDS and _count(prompt.get("issue")), "a field nobody knows, or issue")
            _typed(prompt, ("name", "rhythm", "what", "next", "next_words", "order"), ("not_with", "after", "families", "start"))
            _need(bool(prompt["name"] and prompt["rhythm"]) and prompt["when"] in {"date", "reason", "hand", "stopped"}, "name, rhythm or when")
            _need({*prompt.get("not_with", ()), *prompt.get("after", ())} <= set(ids), "a rule names an unknown prompt")
            if (again := prompt.get("again")) is not None:
                _need(type(again["shift"]) is int and bool(_date(again["run"])), "again")
            if prompt["when"] == "date":
                [(unit, count)] = prompt["every"].items()
                _need(unit in {"days", "months"} and type(count) is int and 1 <= count <= _MAX_STEP, "every")
                _need(_date(prompt["next"]).year < 2100, "next")
                _need(bool(prompt["families"] and prompt["order"] and prompt["start"]), "families, order or start")
                _need(set(prompt["families"]) <= set(document["models"]), "families")
            _unique([run["run"] for run in prompt.get("runs", ())], _TASK)
            for run in prompt.get("runs", ()):
                _need(run.keys() <= RUN_FIELDS and type(run.get("private", False)) is bool, "a field nobody knows, or private")
                findings = {} if run.get("findings") is None else run["findings"]
                _need(_count(run.get("agents")) and isinstance(findings, dict) and findings.keys() <= _FINDINGS
                      and all(map(_count, findings.values())), "agents or findings")
                _typed(run, ("status", "short", "text", "text_share", "worth_words", "title", "project", "lang", "verdict", "link"),
                       ("tasks", "models"))
                _date(run["day"])
                moment(run.get("written_at") or run["day"])
                _need(run.get("status") in (None, "finished", "did_not_finish"), "status")
                _need(run.get("worth") in {None, "high", "medium", "low", "none"}, "worth")
                _unique(run.get("tasks", []), _TASK)
        where = "after"  # prompts that wait for each other in a circle would never start; CycleError is a ValueError
        TopologicalSorter({prompt["id"]: prompt.get("after", ()) for prompt in document["prompts"]}).prepare()
        where = "list"
        _unique([entry["task"] for entry in document["list"]], _TASK)
        for entry in document["list"]:
            _typed(entry, (), ("args",))
            moment(entry["not_before"])
            _need(entry["prompt"] in {None, *ids} and bool(entry["run"] and entry["args"]), "prompt, run or args")
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
        raise CalendarError("calendar_damaged", f"{where}: {type(exc).__name__} {exc}") from exc
    return calendar


def _parse(raw: bytes) -> Any:
    if len(raw) > _MAX_BYTES:
        raise ValueError("the file is too large")
    return json_depth.loads(raw, max_depth=_MAX_DEPTH)


def _checked(raw: bytes) -> dict[str, Any]:
    try:
        return validate(_parse(raw))
    except (ValueError, RecursionError) as exc:
        raise CalendarError("calendar_damaged", "no JSON, too large or too deep") from exc


def read(batch_state: Path) -> dict[str, Any]:
    try:
        with open(batch_state / DIR_NAME / "calendar.json", "rb") as stream:
            raw = stream.read(_MAX_BYTES + 1)
    except OSError as exc:
        raise CalendarError("calendar_missing" if isinstance(exc, FileNotFoundError) else "calendar_unreadable") from exc
    return _checked(raw)


def _write(path: Path, data: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    page_history.replace_file(path.parent, path.name, data.encode())


def change(batch_state: Path, prompt_id: str, values: Mapping[str, Any], *, why: str, now: datetime,
           run: str | None = None) -> dict[str, Any]:
    """Enter new values of a prompt (kept with date, reason, before and after) or of one of its runs, in one step."""
    if not values or values.keys() & {"id", "agreed", "runs", "run", "written_at"}:
        raise CalendarError("entry_refused", "it is empty or names a field that is kept by itself")
    text = json.dumps([values, why], ensure_ascii=False)
    if page_history.clean_text(text)[0] != text:
        raise CalendarError("text_refused", "it holds a secret, a server detail or private text")
    with page_history.locked(batch_state / DIR_NAME, page_history.LOCK_WAIT_S):
        document = read(batch_state)
        prompt = next((item for item in document["prompts"] if item["id"] == prompt_id), None)
        if prompt is None:
            raise CalendarError("unknown_prompt", prompt_id)
        if run is None:
            prompt.setdefault("agreed", []).append({"at": now.isoformat(timespec="seconds"), "why": why, "after": dict(values),
                                                    "before": {name: prompt.get(name) for name in values}})
            prompt.update(values)
        else:
            runs = prompt.setdefault("runs", [])
            row = next((item for item in runs if item["run"] == run), None)
            if row is None:
                runs.append(row := {"run": run, "day": run if _DAY.fullmatch(run) else now.date().isoformat()})
            if any(str(values.get(name) or "").strip() for name in _WORDS):
                for name in _RESULT:
                    row.pop(name, None)
                row["written_at"] = now.isoformat(timespec="seconds")
            row.update(values)
            if not any(str(row.get(name) or "").strip() for name in _WORDS):  # only words are a result
                row.pop("written_at", None)
        data = json.dumps(document, ensure_ascii=False, indent=1) + "\n"
        _checked(data.encode())  # what no reader could use is never written
        _write(batch_state / DIR_NAME / "calendar.json", data)
    return document


def _step(prompt: Mapping[str, Any], turn: int) -> date:
    first = date.fromisoformat(prompt["next"])
    [(unit, count)] = prompt["every"].items()
    if unit == "days":
        return first + timedelta(days=count * turn)
    year, month = divmod(first.year * 12 + first.month - 1 + count * turn, 12)
    return date(year, month + 1, min(first.day, months.monthrange(year, month + 1)[1]))


def dates(prompt: Mapping[str, Any], today: date, ran: str = "") -> tuple[date | None, date, date | None]:
    """The newest date of a dated prompt that has come, the one after it, and since when it is due if ``ran`` ran last."""
    newest, since, turn = None, None, 0
    while (day := _step(prompt, turn)) <= today:
        since = since or (day if day.isoformat() > ran else None)
        newest, turn = day, turn + 1
    return newest, day, since or newest


def task_name(prompt: Mapping[str, Any], day: date) -> str:
    """The name of the run of that date; a further try (``again``) of the same date gets a number of its own."""
    again = prompt.get("again") or {}
    shift = again.get("shift", 1) if again.get("run") == day.isoformat() else 1
    return f"prompt-{prompt['id']}-{day:%Y%m%d}" + (f"-s{shift}" if shift > 1 else "")


def is_live(row: Mapping[str, Any]) -> bool:
    """Whether a task may still work: every status that is not one of the ends, also a damaged one."""
    return str(row.get("status")) not in store.TERMINAL


def _named(document: Mapping[str, Any], prompt: Mapping[str, Any], today: date) -> dict[str, str]:
    """The run of every task the calendar names for a prompt; ``other`` stands for a listed task without one."""
    runs = {task: run["run"] for run in prompt.get("runs", ()) for task in run.get("tasks", ())}
    if prompt.get("when") == "date" and (day := dates(prompt, today)[0]):
        runs[task_name(prompt, day)] = day.isoformat()
    return runs | {entry["task"]: entry["run"] for entry in document["list"] if (entry["prompt"] or "other") == prompt["id"]}


def facts(batch_state: Path, document: Mapping[str, Any], now: datetime, *, keep: bool = False,
          ) -> tuple[dict[str, dict[str, dict[str, Any]]], list[str]]:
    """The tasks of each prompt by name, each with its ``run``, and the prompts whose tasks cannot be read.

    A task the history does not have yet comes from the task store: the names of the calendar, and every dated name,
    because the dates may have moved on while a run still goes. ``keep`` writes one that has ended into the history."""
    found: dict[str, dict[str, dict[str, Any]]] = {}
    unreadable = []
    prompts = [*document["prompts"], {"id": "other"}]
    try:
        stored = [name[:-5] for name in os.listdir(batch_state / "tasks") if name.startswith("prompt-") and name.endswith(".json")]
    except OSError:
        return {}, [prompt["id"] for prompt in prompts]
    for prompt in prompts:
        page, runs = f"prompt/{prompt['id']}", _named(document, prompt, now.date())
        dated = re.compile(rf"prompt-{re.escape(prompt['id'])}-(\d{{4}})(\d\d)(\d\d)(-s\d+)?")
        try:
            known = {}
            history = {str(row.get("task_id")): row for row in page_history.read(batch_state, page)["tasks"]}
            runs = {name: "-".join(match.groups()[:3]) for name in [*history, *stored] if (match := dated.fullmatch(name))} | runs
            for task, run in runs.items():
                row = history.get(task, {})
                if row.get("model") in (None, "unknown"):  # not in the history yet, or without its model
                    if (record := store.read(task, missing_ok=True, tasks_root=batch_state / "tasks")) and not row:
                        row = {**page_history.task_row(record, match_kind="calendar", private=emit.record_visibility(record) != emit.PUBLIC),
                               "task_id": task, "status": str(record["status"])}
                        if keep and not is_live(row):
                            page_history.add(batch_state, page, {"tasks": [row]})
                    if record and row.get("model") in (None, "unknown"):
                        row = {**row, "model": str(record.get("model") or "")}
                if row:
                    known[task] = {**row, "run": run}
            found[prompt["id"]] = known
        except (OSError, ValueError, RecursionError, LookupError, TypeError, AttributeError, page_history.HistoryError):
            unreadable.append(prompt["id"])
    return found, unreadable


def ended_well(prompt: Mapping[str, Any], status: object) -> bool:
    """Whether a task did its work. A surprise opens no pull request by order, so it ends as ``no_deliverable``."""
    return status == "done" or (status == "no_deliverable" and prompt.get("no_pull_request") is True)


def next_families(prompt: Mapping[str, Any], rows: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """The allowed families, the one that waited longest first; never the one of the last run while there is another."""
    used = [(str(run["day"]), model.split("-")[0]) for run in prompt.get("runs", ()) for model in run.get("models", ())]
    used += [(str(row.get("started_at") or ""), row["model"].split("-")[0]) for row in rows.values() if row.get("model")]
    order = sorted(prompt["families"], key=lambda name: max((at for at, one in used if one == name), default=""))
    newest = max(used, default=("", ""))[1]
    return [name for name in order if name != newest] or order


def due(document: Mapping[str, Any], found: Mapping[str, Mapping[str, Mapping[str, Any]]], unreadable: Sequence[str],
        now: datetime) -> list[dict[str, Any]]:
    """What should have started by now and has not, the list first; ``blocked`` says what holds an entry back."""
    prompts = {prompt["id"]: prompt for prompt in document["prompts"]}
    live = {name for name, rows in found.items() if any(is_live(row) for row in rows.values())}
    open_: list[dict[str, Any]] = [{**entry, "since": moment(entry["not_before"])} for entry in document["list"]
                                   if moment(entry["not_before"]) <= now]
    for prompt in document["prompts"]:
        if prompt["when"] == "date":
            ran = max((row["run"] for row in found.get(prompt["id"], {}).values() if _DAY.fullmatch(row["run"])), default="")
            day, _, since = dates(prompt, now.date(), ran)
            if day and since:  # only the newest date runs, but it is late since the first one that was missed
                open_.append({"task": task_name(prompt, day), "prompt": prompt["id"], "run": day.isoformat(),
                              "since": moment(since.isoformat()), "args": None})
    waiting = [entry for entry in open_ if entry["task"] not in found.get(entry["prompt"] or "other", {})]
    for entry in waiting:
        prompt = prompts.get(entry["prompt"], {"id": "other"})
        rivals = {*prompt.get("not_with", ()), *(name for name, one in prompts.items() if prompt["id"] in one.get("not_with", ()))}
        first = set(prompt.get("after", ()))
        entry["blocked"] = ("not_readable" if {prompt["id"], *rivals, *first} & set(unreadable)
                            else "other_prompt" if (rivals | first) & live or first & {other["prompt"] for other in waiting}
                            # A dated prompt never runs beside its own last run; the list may ask for two models at once.
                            else "still_running" if entry["args"] is None and prompt["id"] in live else None)
    return waiting


def _labelled(batch_state: Path, entry: Mapping[str, Any], text: str) -> str:
    """Write the order with exactly one ``Page:`` line, so that every reader knows the task as one of its prompt."""
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("Page:")]
    made = batch_state / DIR_NAME / "made" / f"{entry['task']}.md"
    _write(made, "\n".join([*lines[:1], f"Page: prompt/{entry['prompt']}", *lines[1:]]) + "\n")
    return str(made)


def _prepare(batch_state: Path, document: Mapping[str, Any], entry: Mapping[str, Any], prompt: Mapping[str, Any] | None,
             rows: Mapping[str, Mapping[str, Any]]) -> list[list[str]]:
    """Write the order of a run and return the start arguments: as listed, or one try for each family, best first."""
    args = entry["args"]
    if prompt is None or (args is not None and "--brief" not in args):  # an entry with a date always has its prompt
        return [args]
    if args is not None:
        at = args.index("--brief") + 1
        return [[*args[:at], _labelled(batch_state, entry, Path(args[at]).read_text(encoding="utf-8")), *args[at + 1:]]]
    ended = [row for row in rows.values() if ended_well(prompt, row.get("status"))]
    last = max(ended, key=lambda row: str(row.get("finished_at") or ""), default={}).get("task_id", "none")
    text = (batch_state / DIR_NAME / prompt["order"]).read_text(encoding="utf-8")
    for name, value in {"task": entry["task"], "run": entry["run"], "last_task": last}.items():
        text = text.replace("{{" + name + "}}", value)
    if "{{" in text or entry["task"] not in text:
        raise ValueError("the order has a gap that nobody fills, or does not name its task")
    made = _labelled(batch_state, entry, text)
    return [["--task", entry["task"], "--family", name, "--model", document["models"][name], *prompt["start"], "--brief", made]
            for name in next_families(prompt, rows)]


def tick(batch_state: Path, held: Mapping[str, str], now: datetime) -> dict[str, Any]:
    """One minute of the starter: note that it lives and why it holds a run, and answer what may start. It starts the first
    of ``start_one_of`` that it has room for and asks again, because that start can hold back the others."""
    document = read(batch_state)
    found, unreadable = facts(batch_state, document, now, keep=True)
    prompts = {prompt["id"]: prompt for prompt in document["prompts"]}
    ready, waiting = [], {}
    for entry in due(document, found, unreadable, now):
        if entry["blocked"] is None:
            try:
                ready.append({"task": entry["task"], "tries": _prepare(
                    batch_state, document, entry, prompts.get(entry["prompt"]), found.get(entry["prompt"], {}))})
            except (OSError, ValueError, IndexError):
                entry["blocked"] = "order_unusable"
        waiting[entry["task"]] = entry["blocked"] or held.get(entry["task"], "no_turn_yet")
    _write(batch_state / DIR_NAME / "starter.json",
           json.dumps({"at": now.isoformat(timespec="seconds"), "waiting": waiting}, indent=1) + "\n")
    return {"start_one_of": ready, "waiting": waiting, "unreadable": unreadable,
            "live": sorted(task for rows in found.values() for task, row in rows.items() if is_live(row))}


def starter(batch_state: Path) -> tuple[datetime | None, dict[str, str]]:
    """When the starter last looked, and why it holds each run; empty when that cannot be read."""
    try:
        state = _parse((batch_state / DIR_NAME / "starter.json").read_bytes())
        return moment(state["at"]), dict(state["waiting"])
    except (OSError, ValueError, RecursionError, LookupError, TypeError, AttributeError):
        return None, {}


def patience(prompt: Mapping[str, Any] | None) -> timedelta:
    return PATIENCE_WEEKLY if (prompt or {}).get("every") == WEEKLY else PATIENCE


def problems(batch_state: Path, now: datetime) -> dict[str, str]:
    """What the coordinator has to look at: a reason for each prompt or part. ``CalendarError`` without a calendar."""
    document = read(batch_state)
    found, unreadable = facts(batch_state, document, now)
    prompts = {prompt["id"]: prompt for prompt in document["prompts"]}
    waiting = due(document, found, unreadable, now)
    late = dict.fromkeys(unreadable, "history_unreadable")  # one reason for each prompt: a case stays open while it changes
    for entry in waiting:
        if now - entry["since"] > patience(prompts.get(entry["prompt"])):
            late.setdefault(entry["prompt"] or "other", "prompt_late")
    seen = starter(batch_state)[0]
    if waiting and (seen is None or now - seen > STARTER_SILENT) and now - min(e["since"] for e in waiting) > STARTER_SILENT:
        late["starter"] = "starter_silent"
    for name, prompt in prompts.items():
        written = {run["run"]: moment(run["written_at"]) for run in prompt.get("runs", ()) if run.get("written_at")}
        rows = [(row["run"], "" if is_live(row) else str(row.get("finished_at") or row.get("started_at") or "2000-01-01"))
                for row in found.get(name, {}).values()]
        for run in dict(rows):
            ends = [end for one, end in rows if one == run]
            # A later try of the same run makes an earlier note old.
            if all(ends) and now - (end := moment(max(ends))) > RESULT_MISSING and (run not in written or written[run] < end):
                late.setdefault(name, "result_missing")
    return late


def _export(batch_state: Path, out: Path, now: datetime) -> None:
    """The page for a phone that cannot reach the Monitor. Without a readable calendar the file says exactly that."""
    from lu_machinery.api import prompts_router  # lazy-ok: the starter's minute needs no web framework
    from lu_machinery.common.repo_root import machinery_path  # lazy-ok: only this command reads the page

    try:
        answer = prompts_router.view(batch_state, now, links=True)
    except CalendarError:
        answer = None
    template = machinery_path("api/dashboards/prompts.html").read_text(encoding="utf-8")
    page_history.replace_file(out.resolve().parent, out.name, prompts_router.export_page(template, answer).encode())
    print("written" if answer else "written, but the calendar cannot be read and the page says so")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="regular_prompts", description="The calendar of the regular prompts.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="validate the calendar and name what is late")
    one = commands.add_parser("tick", help="for the starter: what may start now, as JSON")
    one.add_argument("--held", default="{}", help="JSON object: task name to the reason why it was held")
    put = commands.add_parser("set", help="enter new values of a prompt, or the result of a run")
    put.add_argument("prompt")
    put.add_argument("values", help='JSON object, for example {"next": "2027-02-02"}')
    put.add_argument("--run", help="the values belong to this run")
    put.add_argument("--why", required=True, help="who decided it, and why")
    page = commands.add_parser("export-page", help="write the Monitor page with today's data as one file for the owner")
    page.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    root, now = batch_state_dir(), datetime.now(UTC)
    try:
        given = json_depth.loads(getattr(args, "held", None) or getattr(args, "values", None) or "{}", max_depth=_MAX_DEPTH)
        if not isinstance(given, dict):
            raise ValueError("the values must be a JSON object")
        if args.command == "tick":
            print(json.dumps(tick(root, given, now), ensure_ascii=False))
        elif args.command == "set":
            change(root, args.prompt, given, why=args.why, now=now, run=args.run)
            print("entered")
        elif args.command == "export-page":
            _export(root, args.out, now)
        else:
            print(json.dumps({"problems": problems(root, now)}, ensure_ascii=False))
    except (CalendarError, page_history.HistoryError, OSError, ValueError, RecursionError) as exc:
        print(f"regular_prompts: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

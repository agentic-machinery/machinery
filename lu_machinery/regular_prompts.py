"""The calendar of the regular prompts: which prompt runs when, with which model, and what came of it (#3729).

One file, ``batch_state/regular-prompts/calendar.json``, is read by the coordinator's starter, the alarm and the
Monitor page, so they cannot disagree. It is local state outside Git and stands in ``config/backup-allowlist.json``.

A run is one or more tasks. Two kinds are started: the entries of ``list``, in their order, and the prompts with a
date. The task name of a dated run holds the prompt and the date, and a name is started only while neither the task
store nor the permanent page history (``prompt/<id>``) knows it. So nothing here has to remember what was started:
a restart, a second starter or a repeated call finds the same names. What cannot be read is never "not started".

``python -m lu_machinery.regular_prompts``: ``tick`` answers what may start now, ``set`` enters a decision or a
result, ``check`` validates the file.
"""

from __future__ import annotations

import argparse
import calendar as months
import fcntl
import json
import os
import re
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from lu_machinery.api import page_history
from lu_machinery.common import json_depth
from lu_machinery.state_paths import batch_state_dir

SCHEMA_VERSION = "regular-prompts-calendar.v1"
DIR_NAME = "regular-prompts"
LIVE = ("queued", "spawning", "running")
WHEN = frozenset({"date", "reason", "hand", "stopped"})
WORTH = frozenset({"high", "medium", "low", "none"})
STARTER_SILENT = timedelta(hours=1)  # not-a-parameter: agreed limit of the plan (#3729, point 11)
RESULT_MISSING = timedelta(days=1)  # not-a-parameter: agreed limit of the plan (#3729, point 11)
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_TASK = re.compile(r"[a-z0-9][a-z0-9._-]{0,99}")
_MAX_BYTES = 4 * 1024 * 1024  # not-a-parameter: structural read guard of one local file
_MAX_DEPTH = 16  # not-a-parameter: JSON parser stack-depth guard


class CalendarError(RuntimeError):
    """The calendar cannot be used; ``code`` says why, without a path."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


# --- The file -------------------------------------------------------------------------------------------------------


def _moment(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def validate(document: Any) -> dict[str, Any]:
    """The calendar itself when every reader can use it, else ``CalendarError``."""
    calendar: dict[str, Any] = document
    where = "file"
    try:
        if document["schema_version"] != SCHEMA_VERSION:
            raise ValueError("schema_version")
        ids = [prompt["id"] for prompt in document["prompts"]]
        if len(set(ids)) != len(ids):
            raise ValueError("a prompt stands there twice")
        for prompt in document["prompts"]:
            where = str(prompt["id"])
            if not _ID.fullmatch(prompt["id"]) or not prompt["name"] or not prompt["rhythm"] or prompt["when"] not in WHEN:
                raise ValueError("id, name, rhythm or when")
            if not {*prompt.get("not_with", ()), *prompt.get("after", ())} <= set(ids):
                raise ValueError("a rule names an unknown prompt")
            if (again := prompt.get("again")) is not None and (type(again["shift"]) is not int or not date.fromisoformat(again["run"])):
                raise ValueError("again")
            if prompt["when"] == "date":
                date.fromisoformat(prompt["next"])
                [(unit, count)] = prompt["every"].items()
                if unit not in {"days", "months"} or type(count) is not int or count < 1:
                    raise ValueError("every")
                if not prompt["families"] or not set(prompt["families"]) <= set(document["models"]) or not prompt["order"]:
                    raise ValueError("families or order")
                if not all(isinstance(part, str) for part in prompt["start"]):
                    raise ValueError("start")
            keys = [run["run"] for run in prompt.get("runs", ())]
            if len(set(keys)) != len(keys):
                raise ValueError("a run stands there twice")
            for run in prompt.get("runs", ()):
                date.fromisoformat(run["day"])
                _moment(run.get("written_at") or "2026-12-26")
                if run.get("worth") is not None and run["worth"] not in WORTH:
                    raise ValueError("worth")
                if not all(_TASK.fullmatch(task) for task in run.get("tasks", ())):
                    raise ValueError("tasks")
        where = "list"
        tasks = [entry["task"] for entry in document["list"]]
        if len(set(tasks)) != len(tasks) or not all(_TASK.fullmatch(task) for task in tasks):
            raise ValueError("task")
        for entry in document["list"]:
            _moment(entry["not_before"])
            if (entry["prompt"] is not None and entry["prompt"] not in ids) or not entry["run"]:
                raise ValueError("prompt or run")
            if not entry["args"] or not all(isinstance(part, str) for part in entry["args"]):
                raise ValueError("args")
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise CalendarError("calendar_damaged", f"{where}: {type(exc).__name__} {exc}") from exc
    return calendar


def _read_json(path: Path) -> Any:
    with open(path, "rb") as stream:
        raw = stream.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise ValueError("too large")
    return json_depth.loads(raw, max_depth=_MAX_DEPTH)


def read(batch_state: Path) -> dict[str, Any]:
    try:
        document = _read_json(batch_state / DIR_NAME / "calendar.json")
    except FileNotFoundError as exc:
        raise CalendarError("calendar_missing") from exc
    except OSError as exc:
        raise CalendarError("calendar_unreadable") from exc
    except (ValueError, RecursionError) as exc:
        raise CalendarError("calendar_damaged") from exc
    return validate(document)


@contextmanager
def _locked(directory: Path) -> Iterator[None]:
    fd = os.open(directory / ".lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _write(path: Path, data: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    page_history.replace_file(path.parent, path.name, data.encode())


def change(batch_state: Path, prompt_id: str, values: Mapping[str, Any], *, why: str, now: datetime,
           run: str | None = None) -> dict[str, Any]:
    """Enter new values of a prompt (kept with date, reason, before and after) or of one of its runs, in one step."""
    text = json.dumps([values, why], ensure_ascii=False)
    if page_history.clean_text(text)[0] != text:
        raise CalendarError("text_refused", "it holds a secret, a server detail or private text")
    with _locked(batch_state / DIR_NAME):
        document = read(batch_state)
        prompt = next((item for item in document["prompts"] if item["id"] == prompt_id), None)
        if prompt is None:
            raise CalendarError("unknown_prompt", prompt_id)
        if run is None:
            prompt.setdefault("agreed", []).append({
                "at": now.isoformat(timespec="seconds"), "why": why,
                "before": {name: prompt.get(name) for name in values}, "after": dict(values)})
            prompt.update(values)
        else:
            runs = prompt.setdefault("runs", [])
            row = next((item for item in runs if item["run"] == run), None)
            if row is None:
                runs.append(row := {"run": run, "day": now.date().isoformat()})
            row.update(values, written_at=now.isoformat(timespec="seconds"))
        document["updated_at"] = now.isoformat(timespec="seconds")
        validate(document)
        _write(batch_state / DIR_NAME / "calendar.json", json.dumps(document, ensure_ascii=False, indent=1) + "\n")
    return document


# --- Dates and names ------------------------------------------------------------------------------------------------


def _step(prompt: Mapping[str, Any], turn: int) -> date:
    first = date.fromisoformat(prompt["next"])
    [(unit, count)] = prompt["every"].items()
    if unit == "days":
        return first + timedelta(days=count * turn)
    year, month = divmod(first.year * 12 + first.month - 1 + count * turn, 12)
    return date(year, month + 1, min(first.day, months.monthrange(year, month + 1)[1]))


def dates(prompt: Mapping[str, Any], today: date) -> tuple[date | None, date]:
    """The newest date of a dated prompt that has come, or None, and the one after it."""
    turn = 0
    while _step(prompt, turn) <= today:
        turn += 1
    return (_step(prompt, turn - 1) if turn else None), _step(prompt, turn)


def task_name(prompt: Mapping[str, Any], day: date) -> str:
    """The name of the run of that date; a further try (``again``) of the same date gets a number of its own."""
    again = prompt.get("again") or {}
    shift = again.get("shift", 1) if again.get("run") == day.isoformat() else 1
    return f"prompt-{prompt['id']}-{day:%Y%m%d}" + (f"-s{shift}" if shift > 1 else "")


# --- What ran -------------------------------------------------------------------------------------------------------


def _run_of(document: Mapping[str, Any], prompt: Mapping[str, Any], today: date) -> dict[str, str]:
    """The run of every task the calendar names for a prompt; ``other`` stands for a listed task without one."""
    runs = {task: run["run"] for run in prompt.get("runs", ()) for task in run.get("tasks", ())}
    if prompt.get("when") == "date" and (day := dates(prompt, today)[0]) is not None:
        runs[task_name(prompt, day)] = day.isoformat()
    return runs | {entry["task"]: entry["run"] for entry in document["list"] if (entry["prompt"] or "other") == prompt["id"]}


def facts(batch_state: Path, document: Mapping[str, Any], now: datetime, *, keep: bool = False,
          ) -> tuple[dict[str, dict[str, dict[str, Any]]], list[str]]:
    """The tasks of each prompt by name, each with its ``run``, and the prompts whose tasks cannot be read.

    They come from the permanent history, and from the task store while a task is not in it yet. ``keep`` writes a
    named task that has ended into the history, because task records are archived. A helper of a run is left out.
    """
    found: dict[str, dict[str, dict[str, Any]]] = {}
    unreadable = []
    for prompt in [*document["prompts"], {"id": "other"}]:
        page, runs = f"prompt/{prompt['id']}", _run_of(document, prompt, now.date())
        dated = re.compile(rf"prompt-{re.escape(prompt['id'])}-(\d{{4}})(\d\d)(\d\d)(-s\d+)?")
        try:
            known = {}
            for row in page_history.read(batch_state, page)["tasks"]:
                name = str(row.get("task_id"))
                if (run := runs.get(name) or ("-".join(match.groups()[:3]) if (match := dated.fullmatch(name)) else None)):
                    known[name] = {**row, "run": run}
            for task in runs.keys() - known.keys():
                try:
                    record = _read_json(batch_state / "tasks" / f"{task}.json")
                except FileNotFoundError:
                    continue
                row = {**page_history.settled_row(record, match_kind="calendar"), "task_id": task, "status": str(record["status"])}
                if keep and row["status"] not in LIVE:
                    page_history.add(batch_state, page, {"tasks": [row]})
                known[task] = {**row, "run": runs[task]}
            found[prompt["id"]] = known
        except (OSError, ValueError, RecursionError, LookupError, TypeError, AttributeError, page_history.HistoryError):
            unreadable.append(prompt["id"])
    return found, unreadable


def ended_well(prompt: Mapping[str, Any], status: object) -> bool:
    """Whether a task did its work. A surprise opens no pull request by order, so it ends as ``no_deliverable``."""
    return status == "done" or (status == "no_deliverable" and prompt.get("no_pull_request") is True)


def family(model: object) -> str:
    return str(model or "").split("-")[0]


def next_families(prompt: Mapping[str, Any], rows: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """The allowed families, the one that waited longest first; never the one of the last run while there is another."""
    used = [(str(run["day"]), family(model)) for run in prompt.get("runs", ()) for model in run.get("models", ())]
    used += [(str(row.get("started_at") or ""), family(row.get("model"))) for row in rows.values() if row.get("model")]
    last = {name: max((at for at, one in used if one == name), default="") for name in prompt["families"]}
    order = sorted(prompt["families"], key=lambda name: (last[name], prompt["families"].index(name)))
    newest = max(used, default=("", ""))[1]
    return [name for name in order if name != newest] or order


# --- What may start -------------------------------------------------------------------------------------------------


def due(document: Mapping[str, Any], found: Mapping[str, Mapping[str, Mapping[str, Any]]], unreadable: Sequence[str],
        now: datetime) -> list[dict[str, Any]]:
    """What should have started by now and has not, the list first; ``blocked`` says what holds an entry back."""
    prompts = {prompt["id"]: prompt for prompt in document["prompts"]}
    live = {name for name, rows in found.items() if any(row.get("status") in LIVE for row in rows.values())}
    open_: list[dict[str, Any]] = [
        {"task": entry["task"], "prompt": entry["prompt"], "run": entry["run"], "since": _moment(entry["not_before"]),
         "args": entry["args"]}
        for entry in document["list"] if _moment(entry["not_before"]) <= now]
    for prompt in document["prompts"]:
        if prompt["when"] == "date" and (day := dates(prompt, now.date())[0]) is not None:
            open_.append({"task": task_name(prompt, day), "prompt": prompt["id"], "run": day.isoformat(),
                          "since": datetime(day.year, day.month, day.day, tzinfo=UTC), "args": None})
    waiting = [entry for entry in open_ if entry["task"] not in found.get(entry["prompt"] or "other", {})]
    for entry in waiting:
        prompt = prompts.get(entry["prompt"], {"id": "other"})
        rivals = {*prompt.get("not_with", ()), *(name for name, one in prompts.items() if prompt["id"] in one.get("not_with", ()))}
        first = {other["prompt"] for other in waiting} & set(prompt.get("after", ()))
        entry["blocked"] = ("not_readable" if {prompt["id"], *rivals, *prompt.get("after", ())} & set(unreadable)
                            else "other_prompt" if (rivals | set(prompt.get("after", ()))) & live or first
                            # A dated prompt never runs beside its own last run; the list may ask for two models at once.
                            else "still_running" if entry["args"] is None and prompt["id"] in live else None)
    return waiting


def _prepare(batch_state: Path, document: Mapping[str, Any], prompt: Mapping[str, Any], entry: Mapping[str, Any],
             rows: Mapping[str, Mapping[str, Any]]) -> list[list[str]]:
    """Write the order of a dated run and return the start arguments for each family, in the order to try them."""
    root = batch_state / DIR_NAME
    ended = [row for row in rows.values() if ended_well(prompt, row.get("status"))]
    last = max(ended, key=lambda row: str(row.get("finished_at") or ""), default={}).get("task_id", "none")
    text = (root / prompt["order"]).read_text(encoding="utf-8")
    for name, value in {"task": entry["task"], "run": entry["run"], "last_task": last}.items():
        text = text.replace("{{" + name + "}}", value)
    if "{{" in text or entry["task"] not in text:
        raise ValueError("the order has a gap that nobody fills, or does not name its task")
    text = re.sub(r"^[ \t]*Page:.*\n", "", text, flags=re.MULTILINE).replace("\n", f"\nPage: prompt/{prompt['id']}\n", 1)
    made = root / "made" / f"{entry['task']}.md"
    _write(made, text)
    return [["--task", entry["task"], "--family", name, "--model", document["models"][name], *prompt["start"], "--brief", str(made)]
            for name in next_families(prompt, rows)]


def tick(batch_state: Path, held: Mapping[str, str], now: datetime) -> dict[str, Any]:
    """One minute of the starter: note that it lives and why it holds a run, and answer what may start, in order."""
    document = read(batch_state)
    found, unreadable = facts(batch_state, document, now, keep=True)
    prompts = {prompt["id"]: prompt for prompt in document["prompts"]}
    ready, waiting = [], {}
    for entry in due(document, found, unreadable, now):
        if entry["blocked"] is None:
            try:
                tries = [entry["args"]] if entry["args"] else _prepare(
                    batch_state, document, prompts[entry["prompt"]], entry, found[entry["prompt"]])
                ready.append({"task": entry["task"], "tries": tries})
            except (OSError, ValueError):
                entry["blocked"] = "order_unusable"
        waiting[entry["task"]] = entry["blocked"] or held.get(entry["task"], "no_turn_yet")
    _write(batch_state / DIR_NAME / "starter.json",
           json.dumps({"at": now.isoformat(timespec="seconds"), "waiting": waiting}, indent=1) + "\n")
    live = sorted(task for rows in found.values() for task, row in rows.items() if row.get("status") in LIVE)
    return {"ready": ready, "waiting": waiting, "live": live, "unreadable": unreadable}


def starter(batch_state: Path) -> tuple[datetime | None, dict[str, str]]:
    """When the starter last looked, and why it holds each run; ``(None, {})`` when that cannot be read."""
    try:
        state = _read_json(batch_state / DIR_NAME / "starter.json")
        return _moment(state["at"]), {str(task): str(reason) for task, reason in state["waiting"].items()}
    except (OSError, ValueError, RecursionError, LookupError, TypeError, AttributeError):
        return None, {}


# --- What is late ---------------------------------------------------------------------------------------------------


def patience(prompt: Mapping[str, Any] | None) -> timedelta:
    weekly = (prompt or {}).get("when") == "date" and (prompt or {})["every"] == {"days": 7}
    return timedelta(days=1 if weekly else 3)


def problems(batch_state: Path, now: datetime) -> list[tuple[str, str]]:
    """What the coordinator has to look at, as ``(prompt or part, reason)``; ``CalendarError`` when it is unreadable."""
    document = read(batch_state)
    found, unreadable = facts(batch_state, document, now)
    prompts = {prompt["id"]: prompt for prompt in document["prompts"]}
    waiting = due(document, found, unreadable, now)
    late = [(name, "history_unreadable") for name in unreadable]
    late += [(entry["task"], "prompt_late") for entry in waiting if now - entry["since"] > patience(prompts.get(entry["prompt"]))]
    seen = starter(batch_state)[0]
    if waiting and (seen is None or now - seen > STARTER_SILENT) and now - min(e["since"] for e in waiting) > STARTER_SILENT:
        late.append(("starter", "starter_silent"))
    for name, prompt in prompts.items():
        written = {run["run"]: _moment(run["written_at"]) for run in prompt.get("runs", ()) if run.get("written_at")}
        runs: dict[str, list[Mapping[str, Any]]] = {}
        for row in found.get(name, {}).values():
            runs.setdefault(row["run"], []).append(row)
        for run, rows in runs.items():
            ends = [str(row.get("finished_at") or "") for row in rows]
            # A later try of the same run makes an earlier note old.
            if all(ends) and now - (end := _moment(max(ends))) > RESULT_MISSING and (run not in written or written[run] < end):
                late.append((f"{name}:{run}", "result_missing"))
    return late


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
        else:
            print(json.dumps({"problems": problems(root, now)}, ensure_ascii=False))
    except (CalendarError, OSError, ValueError, RecursionError) as exc:
        print(f"regular_prompts: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

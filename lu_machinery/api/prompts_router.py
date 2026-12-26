"""What the regular prompts did, for the owner: ``GET /api/state/prompts/v1`` and the page as one file (#3729).

Both show ``view``: the calendar (``lu_machinery/regular_prompts.py``) joined with the kept runs and the owner's open
decisions, without the name of a task, server, account or private project. Unknown is null; ``sources`` says what was unreadable.
"""

from __future__ import annotations

import json
import math
import re
import socket
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from lu_machinery import regular_prompts as calendar
from lu_machinery.api import page_history, subscriptions
from lu_machinery.api.journal_router import _is_private_repo, owner_waits_reading
from lu_machinery.api.monitor_context import MonitorContext, get_ctx
from lu_machinery.api.occupancy import parse_host_id_map
from lu_machinery.api.runtime_router import local_body_read_refusal_response, routing_pools
from lu_machinery.api.state_helpers import cache_get_or_compute, ctx_scoped_ttl_key
from lu_machinery.config_layer.agent_defaults import load_agent_defaults
from lu_machinery.config_layer.loader import ConfigLayerError
from lu_machinery.dispatcher import placement
from lu_machinery.fleet import quota_history
from lu_machinery.orchestration.fleet_repos import FleetRepoError, load_fleet_repos

router = APIRouter()

SCHEMA_VERSION = "regular-prompts.v1"
SURPRISE = "surprise-me"
MAX_RUNS = 20  # not-a-parameter: the newest runs of a prompt in one answer; ``older_runs`` counts the rest
CACHE_S = 30.0  # not-a-parameter: agreed age of one answer (#3729, point 8)
# Tasks the calendar does not know, like helpers, and the public names of our servers.
_TASK = re.compile(r"(?<![\w-])(?:(?:cto|prompt)-[a-z0-9-]*\d[a-z0-9-]*|child-[0-9a-f]+)", re.I)
_HOST = re.compile(r"(?<![\w-])host-[a-z0-9-]+", re.I)
# The meter's name for a pool of the dispatcher, where the two differ.
_SLOTS = {"gemini": "antigravity", "gemini:b": "agy:gemini:b",  # not-a-parameter: fixed names of two of our own records
          "agy_claude": "agy:claude_gpt", "agy_claude:b": "agy:claude_gpt:b"}  # not-a-parameter: as above
_JITTER = timedelta(minutes=5)  # not-a-parameter: the same reset is reported with small differences
_NO_SAMPLES = timedelta(days=2)  # not-a-parameter: after it, no reading of the meter will come any more
_ONE_WEEK: dict[tuple[str, str, str], bool] = {}  # pool, start and finish of a run: both in one weekly allowance?
_ENDS = {"timeout": "out of time", "rate_limited": "out of allowance", "cancelled": "stopped by hand"}
_FAMILY = {"gpt": "a GPT model", "claude": "a Claude model", "gemini": "a Gemini model"}


def _names(document: Mapping[str, Any], models: list[Any]) -> list[str]:
    known = document.get("model_names", {})
    return list(dict.fromkeys(known.get(model) or _FAMILY.get(model) or str(model) for model in models if model))


def _readings(row: Mapping[str, Any]) -> tuple[str, str, str]:
    allowance = row.get("allowance") or {}
    start, finish = (str((allowance.get(side) or {}).get("at") or "") for side in ("start", "finish"))
    return str(allowance.get("pool") or ""), start, finish


def _compare_weeks(found: Mapping[str, Mapping[str, Mapping[str, Any]]], now: datetime) -> None:
    """Whether each run began and ended in one weekly allowance, by the hourly readings; only recent answers are asked again."""
    asked = {key for rows in found.values() for row in rows.values() if all(key := _readings(row))
             and (key not in _ONE_WEEK or now - calendar.moment(key[2]) <= _NO_SAMPLES)}
    try:
        samples = quota_history.load_since(quota_history.default_path(), min(calendar.moment(key[1]) for key in asked) - _NO_SAMPLES) if asked else []
    except OSError:
        return
    plans = subscriptions.read_drain_plans()
    for key in asked:
        pool, start, finish = key
        slot = _SLOTS.get(pool, pool)
        known = sorted((row for row in samples if row["slot"] == slot and row["window"] == "weekly" and row["status"] == "known"),
                       key=lambda row: str(row["source_observed_at"]))
        before = [at for at, row in enumerate(known) if row["resets_at"] and row["source_observed_at"] <= start]
        after = [at for at, row in enumerate(known) if row["resets_at"] and row["source_observed_at"] >= finish]
        span = known[before[-1]:after[0] + 1] if before and after else []
        name = subscriptions.POOL_IDS["AGY Gemini"] if slot == "antigravity" else slot
        early = (plan.get("reset_at") if (plan := plans[name]) else "") if name in plans else None  # noted by the operator; "" is unreadable
        _ONE_WEEK[key] = bool(span) and (
            abs(calendar.moment(span[-1]["resets_at"]) - calendar.moment(span[0]["resets_at"])) <= _JITTER
            and all(later["used_percent"] >= one["used_percent"] for one, later in pairwise(span))
            and early != "" and not (early and calendar.moment(span[0]["source_observed_at"]) <= calendar.moment(str(early))
                     <= calendar.moment(span[-1]["source_observed_at"])))


def _cost(document: Mapping[str, Any], rows: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Upper limit of what each lead's account lost while it ran, others use it too. Null without proof of one weekly allowance."""
    costs = []
    for row in rows:
        start, finish = (((row.get("allowance") or {}).get(side) or {}).get("remaining_pct") for side in ("start", "finish"))
        lost = None if start is None or finish is None or not _ONE_WEEK.get(_readings(row)) else round(start - finish, 6)
        per_point = 1 if start == int(start or 0) and finish == int(finish or 0) else 10  # some meters show whole points only: 0 means less than 1
        costs.append({"models": _names(document, [row.get("model")]),
                      "at_most_points": (math.floor(round(lost * per_point, 6)) + 1) / per_point if lost is not None and lost >= 0 else None})
    return costs


def _run(document: Mapping[str, Any], prompt: Mapping[str, Any], key: str, note: Mapping[str, Any],
         rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    """One run: what its tasks show, and what the coordinator wrote after reading the report."""
    rows = sorted(rows, key=lambda row: str(row.get("started_at") or ""))
    ends = [str(row.get("finished_at") or "") for row in rows]
    running = any(calendar.is_live(row) for row in rows)
    # A later try decides; tasks that ran beside it are the same try.
    last = [row for row in rows if row is rows[-1] or str(row.get("finished_at") or "") > str(rows[-1].get("started_at") or "")]
    well = any(calendar.ended_well(prompt, row.get("status")) for row in last)
    # A note is about the tries that had ended when it was written; a later try makes all of it old.
    current = bool(note.get("written_at")) and not running and all(
        calendar.moment(note["written_at"]) >= calendar.moment(end) for end in ends if end)
    status = "running" if running else (note.get("status") if current else None) or (
        None if not rows else "finished" if well else "did_not_finish")
    return {
        "run": key, "day": str(rows[-1].get("started_at") or note.get("day") or key)[:10] if rows else note.get("day"),
        "status": status, "why": _ENDS.get(str(rows[-1].get("status"))) if rows and status == "did_not_finish" else None,
        "models": _names(document, [row.get("model") for row in rows if row.get("model")] or note.get("models", [])),
        "started_at": rows[-1].get("started_at") if rows else None, "finished_at": max(ends) if rows and all(ends) else None,
        "written": current, **{name: note.get(name) if current else None
                               for name in ("short", "text", "worth", "worth_words", "agents", "text_share", "findings")},
        "cost": _cost(document, rows),
    }


def _runs(document: Mapping[str, Any], prompt: Mapping[str, Any], rows: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The runs that began, newest first. A note alone counts once it names a task or a result."""
    notes = {note["run"]: note for note in prompt.get("runs", ())}
    by_run: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows.values():
        by_run.setdefault(row["run"], []).append(row)
    began = {*by_run, *(key for key, note in notes.items() if note.get("tasks") or note.get("written_at"))}
    runs = [_run(document, prompt, key, notes.get(key, {}), by_run.get(key, [])) for key in began]
    return sorted(runs, key=lambda run: (run["status"] == "running", str(run["started_at"] or run["day"])), reverse=True)


def _prompt(document: Mapping[str, Any], prompt: Mapping[str, Any], rows: Mapping[str, Mapping[str, Any]] | None,
            waiting: list[dict[str, Any]], held: Mapping[str, str], now: datetime) -> dict[str, Any]:
    runs = _runs(document, prompt, rows or {})
    listed = [entry for entry in document["list"] if entry["prompt"] == prompt["id"] and entry["task"] not in (rows or {})]
    mine = [entry for entry in waiting if entry["prompt"] == prompt["id"]]
    if mine:
        following = min(entry["since"] for entry in mine).isoformat()
    elif listed:
        following = min(entry["not_before"] for entry in listed)
    else:
        following = calendar.dates(prompt, now.date())[1].isoformat() if prompt["when"] == "date" else None
    if listed:
        models = [entry["args"][entry["args"].index("--model") + 1] for entry in listed if "--model" in entry["args"]]
    else:
        models = [document["models"][name] for name in calendar.next_families(prompt, rows or {})] if prompt["when"] == "date" else []
    late = any(now - entry["since"] > calendar.patience(prompt) for entry in mine)
    newest = runs[0] if runs else None
    state = ("unreadable" if rows is None else "running" if newest and newest["status"] == "running" else "late" if late
             else "waiting" if mine else "never_run" if newest is None
             else "did_not_finish" if newest["status"] == "did_not_finish" else "ok" if newest["written"] else "no_words")
    return {
        "id": prompt["id"], "name": prompt["name"], "what": prompt.get("what"), "rhythm": prompt["rhythm"], "when": prompt["when"],
        "state": state, "next": following, "next_words": prompt.get("next_words"), "next_soon": bool(mine or listed),
        "then": calendar.dates(prompt, now.date())[1].isoformat() if prompt["when"] == "date" and (mine or listed) else None,
        "next_models": _names(document, models), "side_by_side": len(listed) > 1,
        "waits_for": next((entry["blocked"] or held.get(entry["task"], "no_turn_yet") for entry in mine), None),
        "agreed": [{"day": str(item["at"])[:10], "why": item["why"], "rhythm": (item.get("after") or {}).get("rhythm")}
                   for item in reversed(prompt.get("agreed", []))],
        "runs": runs[:MAX_RUNS], "older_runs": max(0, len(runs) - MAX_RUNS),
    }


def _surprises(document: Mapping[str, Any], prompt: Mapping[str, Any], rows: Mapping[str, Mapping[str, Any]] | None,
               links: bool) -> dict[str, Any]:
    """Each surprise that began, and those that are ordered. A private project keeps its name, title and link."""
    notes = {note["run"]: note for note in prompt.get("runs", ())}
    shown = []
    for run in _runs(document, prompt, rows or {}):
        note = notes.get(run["run"], {})
        private, reported = note.get("private") is True, run["written"]
        shown.append({
            "reported": reported, "title": note.get("title") if reported and not private else None, "lang": note.get("lang", "en"),
            **{name: run[name] for name in ("day", "models", "status")}, "private": private,
            "project": None if private else note.get("project"), "verdict": note.get("verdict") if reported else None,
            "link": note.get("link") if links and reported and not private and str(note.get("link")).startswith("https://") else None})
    ordered = [notes.get(entry["run"], {}) for entry in document["list"] if entry["prompt"] == prompt["id"] and entry["task"] not in (rows or {})]
    return {"readable": rows is not None, "shown": shown, "ordered": {
        "projects": [note["project"] for note in ordered if note.get("project") and not note.get("private")],
        "private": sum(note.get("private") is True for note in ordered)}}


def _waits(document: Mapping[str, Any], reading: Mapping[str, Any]) -> list[dict[str, Any]] | None:
    """The owner's open decisions that block a ticket of the prompts; None when the list could not be read."""
    if reading.get("availability") != "available":
        return None
    tickets = {prompt["issue"] for prompt in document["prompts"] if prompt.get("issue")}
    return [{"what": item["what"], "since": item["since"]} for item in reading["items"]
            if any(ref["repo"] == "machinery" and ref["number"] in tickets for ref in item["blocks"]["public"])]


def view(batch_state: Path, now: datetime, *, waits: Callable[[], Mapping[str, Any]] = owner_waits_reading,
         links: bool = False) -> dict[str, Any]:
    """Everything on the page; ``calendar.CalendarError`` when there is no calendar to show. ``links`` only for the file
    that goes to the owner's private page, because the address of a surprise is private."""
    document = calendar.read(batch_state)
    found, unreadable = calendar.facts(batch_state, document, now)
    _compare_weeks(found, now)
    waiting, (seen, held) = calendar.due(document, found, unreadable, now), calendar.starter(batch_state)
    prompts = [_prompt(document, prompt, found.get(prompt["id"]), waiting, held, now)
               for prompt in document["prompts"] if prompt["id"] != SURPRISE]
    surprise = next((prompt for prompt in document["prompts"] if prompt["id"] == SURPRISE), None)
    surprises = _surprises(document, surprise, found.get(SURPRISE), links) if surprise else None
    decisions = _waits(document, waits())
    day = max((str(prompt["runs"][0]["day"]) for prompt in prompts if prompt["runs"]), default=None)
    unread = any(prompt["state"] == "unreadable" for prompt in prompts)
    worth = [next((run["worth"] for run in prompt["runs"] if run["worth"]), None) for prompt in prompts]
    answer: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION, "as_of": now.astimezone(UTC).isoformat(timespec="seconds"),
        "sources": {"history": "partly" if unreadable else "ok", "waits": "unreadable" if decisions is None else "ok",
                    "starter_seen": seen.isoformat(timespec="seconds") if seen else None},
        "headline": {"day": day, "started": sum(any(run["day"] == day for run in prompt["runs"]) for prompt in prompts) if day else None if unread else 0,
                     "of": len(prompts), "high_worth": worth.count("high")},
        "waits": decisions, "prompts": prompts, "surprises": surprises,
    }
    return dict(_clean(answer, _names_to_hide(document, found)))


def _names_to_hide(document: Mapping[str, Any], found: Mapping[str, Mapping[str, Any]]) -> list[tuple[re.Pattern[str], str]]:
    """What a sentence written by hand may not show, and the words that stand there instead."""
    try:
        servers = placement.PlacementConfiguration.load().servers
        repos = [repo for repo in load_fleet_repos().values() if _is_private_repo(repo)]
        accounts = load_agent_defaults()["accounts"]
    except (placement.PlacementError, FleetRepoError, ConfigLayerError) as exc:  # without the names nobody can tell whether a text has one
        raise calendar.CalendarError("names_unreadable") from exc
    notes = [note for prompt in document["prompts"] for note in prompt.get("runs", ())]
    private = {str(note[key]) for note in notes if note.get("private") is True for key in ("project", "title") if note.get(key)}
    private |= {name for repo in repos for slug in (repo.github, repo.alternate_github or "")
                for name in (repo.key, repo.local_name, slug, slug.partition("/")[2])}
    tasks = {*(task for note in notes for task in note.get("tasks", ())), *(task for rows in found.values() for task in rows),
             *(entry["task"] for entry in document["list"])}
    # "claude:b", "Codex b-api", "gemini-a", "account b": each label the settings know, after any provider, or alone unless it is an everyday word.
    labels = {label for entry in accounts.values() for part in entry.values() for label in ([part] if isinstance(part, str) else part)}
    pools = {*subscriptions.POOL_IDS.values(), *_SLOTS, *_SLOTS.values(), *(name for pool in routing_pools() for name in pool)}
    owners = {*accounts, *(pool.partition(":")[0] for pool in pools), "openai", "account", "accounts"}
    either = ["|".join(sorted(map(re.escape, words), key=len, reverse=True)) for words in (owners, labels, {one for one in labels if len(one) > 1 and one not in {"api", "sub"}})]
    account = re.compile(rf"(?<![^\W_])(?:(?:{either[0]})[-_ :]+(?:{either[1]})|{either[2]})(?![^\W_])", re.I)
    names = {**dict.fromkeys((name for name in (*subscriptions.POOL_IDS, *pools) if re.search(r"[ :_+]", name)), "an account"),
             **dict.fromkeys([socket.gethostname(), *(hosts := parse_host_id_map()), *hosts.values(), *servers, *(entry.host_key_alias for entry in servers.values())], "a server"),
             **dict.fromkeys(tasks, "a run"), **dict.fromkeys(private, "a private project"),
             **{str(note["link"]).rpartition("://")[2]: "a link" for note in notes if note.get("link")}}
    return [(re.compile(r"https?://\S+", re.I), "a link"),
            *((_spelled(name), instead) for name, instead in sorted(names.items(), key=lambda item: -len(item[0])) if name),
            (_TASK, "a run"), (_HOST, "a server"), (account, "an account")]


def _spelled(name: str) -> re.Pattern[str]:
    """A name in every spelling: "claude:b" is also "Claude b" and "claude_b", but no part of a longer word."""
    return re.compile(r"(?<![^\W_])" + r"[-_ :]?".join(map(re.escape, re.split(r"[-_ :]+", name))) + r"(?![^\W_])", re.I)


def _clean(value: Any, hidden: list[tuple[re.Pattern[str], str]]) -> Any:
    """The answer with every text cleaned; only the field ``link``, which ``view`` fills for the one file, keeps an address."""
    if isinstance(value, dict):
        return {key: item if key == "link" else _clean(item, hidden) for key, item in value.items()}
    if isinstance(value, list):
        return [_clean(item, hidden) for item in value]
    if not isinstance(value, str):
        return value
    for pattern, instead in hidden:
        value = pattern.sub(instead, value)
    text = page_history.clean_text(value)[0]
    return "[removed]" if text is None else text


@router.get("/prompts/v1")
def get_prompts(request: Request, ctx: MonitorContext = Depends(get_ctx)) -> JSONResponse:
    """What each regular prompt did, what it brought and when it runs next; nothing here names a task."""
    if (refusal := local_body_read_refusal_response(request)) is not None:
        return refusal
    headers = {"Cache-Control": "no-store"}
    try:
        answer = cache_get_or_compute(ctx_scoped_ttl_key(ctx, "prompts", "v1"), CACHE_S,
                                      lambda: view(ctx.roots.batch_state_dir, datetime.now(UTC)))
    except calendar.CalendarError as exc:
        return JSONResponse({"detail": "The calendar of the prompts cannot be read.", "reason": exc.code}, 503,
                            {**headers, "Retry-After": str(int(CACHE_S))})
    return JSONResponse(answer, headers=headers)


def export_page(template: str, answer: Mapping[str, Any] | None) -> str:
    """The Monitor page as one file with today's data in it: no shared script or style, no request to any server."""
    head, rest = template.split("<!-- monitor only -->", 1)
    parts = [head, *(part.split("<!-- /monitor only -->", 1)[1] for part in rest.split("<!-- monitor only -->"))]
    data = json.dumps(answer or {"unreadable": True}, ensure_ascii=False).replace("<", "\\u003c")
    page = "".join(parts)
    if page.count("/*data*/null") != 1 or "<script src" in page or "<link rel=\"stylesheet\"" in page:
        raise ValueError("the template has no place for the data, or still needs a file from the Monitor")
    return page.replace("/*data*/null", data)

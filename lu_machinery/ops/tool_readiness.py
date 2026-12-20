"""Daily measured check that every agent role has the tools its job needs, on every server (#3073).

One short real task per seat (``config/tool_readiness.yaml``) goes through the ordinary dispatcher to each server and
uses each needed tool once. This is black-box monitoring: the same check runs from every location, and a pass means
the right content came back, not only that a command ended. A tool's result is read from the task's recorded tool
output. What the agent writes in its reply is never evidence.

- ``pass``: the tool ran and returned the expected content.
- ``fail``: it ran and did not, or the task finished without ever calling it (how a missing connection looks).
- ``not_run``: nothing was measured, because the launch was refused or the task was cut short. Never a pass or a fail.

Runs are appended to ``batch_state/tool-readiness/runs.jsonl``, the only record of results. Cases are replayed from it, so
no crash can lose one: a failing cell opens one case, and so does a cell two runs in a row could not measure. A case
closes when its cell passes again or leaves the check; ``not_run`` leaves it open. ``notices.jsonl`` beside it names the
runs whose case changes the owner was told. Case keys and event names are those of
``docs/research/signal-handling-design-2026-12-20.md``, so the cases can move to its shared ledger.

Each run also counts what real tasks did since the previous one (``usage_by_role``): per role and tool, how many tasks
used it, how often, and how many got an answer that the tool is missing.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import secrets
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

import yaml

from lu_machinery.api.opsec_scan import scan_text
from lu_machinery.common import json_depth
from lu_machinery.common.jsonl import jsonl_lines
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.common.safe_open import safe_open_below
from lu_machinery.orchestration.process_identity import CommandResult, run_command
from lu_machinery.secret_redactor import redact_text
from lu_machinery.telemetry import tool_usage

CONFIG_SCHEMA = "tool-readiness-config.v1"
RUN_SCHEMA = "tool-readiness-run.v1"
NOTICE_SCHEMA = "tool-readiness-notice.v1"
SIGNAL_ID = "tool-readiness"
STATE_DIR = "tool-readiness"
RUNS_FILE, NOTICES_FILE = "runs.jsonl", "notices.jsonl"
PASS, FAIL, NOT_RUN = "pass", "fail", "not_run"
# A daily check is overdue once two full runs are missing (Prometheus alerting practices, batch jobs).
STALE_AFTER = timedelta(hours=49)
MAX_ERROR_CHARS = 300
# Why a configured seat is listed but never run. Such a cell is a known gap, shown as one, and opens no case.
DECLARED_REASONS = frozenset({"cto_seat_only"})
_MAX_STORE_BYTES = 64 * 1024 * 1024
_JSON_MAX_DEPTH = 512
_TOKEN = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
# A harness's own frame around a tool's output.
_FRAME = re.compile(r"TR:|Command exited with code \d+\.$|Command output:$")
_ERROR_LINE = re.compile(r"error|denied|forbidden|refused|not found|no module|no such|cannot|unavailable|timed out", re.I)
# A path may hold spaces, so it ends only at a quote, bracket or separator. A path and more text after one is withheld.
_HOST_PATH = re.compile(r"(?<![\w.:/-])/(?=[\w.@+~-])[^:;,|'\"`()\[\]<>]*")
_PATH_REMAINS = re.compile(r"<path>[:;,|'\"`()\[\]]\S*/")
# A finished task had its chance to call every tool. Any other end leaves an uncalled tool unmeasured.
_FINISHED = frozenset({"done", "no_deliverable"})


class ReadinessError(ValueError):
    """The configuration or a stored row is invalid. The message names the field, never its value."""


@dataclass(frozen=True)
class Check:
    """One tool's step: the text its command must contain, the command, and what its output must show."""

    command_has: str
    command: str
    expect: re.Pattern[str]


# ``{pr}``, ``{slug}`` and ``{branch}`` are filled per run. Each command runs on its own line with an exit marker.
CHECKS: dict[str, Check] = {
    "github": Check("gh pr view", "gh pr view {pr} --repo {slug} --json number,state", re.compile(r'"number"\s*:\s*\d+')),
    # The test is written here and runs isolated: a reviewer's checkout belongs to the PR, so its tests, configuration
    # and modules are not evidence.
    "tests": Check("-m pytest", "D=$(mktemp -d); printf 'def test_canary():\\n    assert 6 * 7 == 42\\n' > \"$D/test_canary.py\"; "
                   "P=.venv/bin/python; [ -x $P ] || P=\"$LEARN_UKRAINIAN_PYTHON\"; \"$P\" -I -m pytest -q "
                   "-p no:cacheprovider -c /dev/null --rootdir=\"$D\" --confcutdir=\"$D\" "
                   "\"$D/test_canary.py\"", re.compile(r"^1 passed\b", re.M)),
    "browser": Check("playwright", "(cd site && node -e \"const {{chromium}}=require('playwright');(async()=>{{"
                     "const b=await chromium.launch({{channel:'chrome'}});const p=await b.newPage();"
                     "await p.setContent('<title>canary-'+(6*7)+'</title>');console.log(await p.title());await b.close()"
                     "}})().catch(e=>{{console.error(String(e).slice(0,300));process.exit(1)}})\")",
                     re.compile(r"\bcanary-42\b")),
    "push": Check("git push --dry-run", "git push --dry-run origin HEAD:refs/heads/{branch}", re.compile(r"")),
    "fleet": Check("lu_machinery.fleet_comms", "\"$LU_PYTHON\" -I -m lu_machinery.fleet_comms deliveries receive "
                   "--recipient {task_id} --worker-id {task_id}", re.compile(r'"delivery"\s*:')),
}
SOURCES = "sources"
SOURCES_TOOL, SOURCES_WORD = "verify_word", "книга"
TOOLS = (SOURCES, *CHECKS)


@dataclass(frozen=True)
class Seat:
    id: str
    role: str
    family: str
    mode: str
    tools: tuple[str, ...]
    agent: str = ""
    model: str = ""
    effort: str | None = None
    pr: bool = False
    reason: str | None = None  # set for a seat the check cannot run


@dataclass(frozen=True)
class Config:
    repo: str
    owner: str
    hard_timeout_s: int
    seats: tuple[Seat, ...]
    unmeasured: tuple[Seat, ...]


def _seat(raw: object, *, measured: bool) -> Seat:
    required = {"id", "role", "family", "mode", "tools", *(("agent", "model") if measured else ("reason",))}
    optional = {"effort", "pr"} if measured else set()
    if not isinstance(raw, dict) or not required <= set(raw) <= required | optional:
        raise ReadinessError("seat keys")
    if not isinstance(raw["id"], str) or not _TOKEN.fullmatch(raw["id"]):
        raise ReadinessError("seat id")
    tools = raw["tools"]
    if not isinstance(tools, list) or not tools or len(set(tools)) != len(tools) or not set(tools) <= set(TOOLS):
        raise ReadinessError(f"{raw['id']}: tools")
    if not all(isinstance(raw[key], str) and raw[key] for key in required - {"tools"}):
        raise ReadinessError(f"{raw['id']}: text fields")
    if not measured and raw["reason"] not in DECLARED_REASONS:
        raise ReadinessError(f"{raw['id']}: reason")
    return Seat(**{**raw, "tools": tuple(tools)})


def load_config(path: Path | None = None) -> Config:
    raw = yaml.safe_load((path or machinery_path("config/tool_readiness.yaml")).read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("schema") != CONFIG_SCHEMA:
        raise ReadinessError("schema")
    seats = tuple(_seat(item, measured=True) for item in raw.get("seats") or ())
    unmeasured = tuple(_seat(item, measured=False) for item in raw.get("unmeasured") or ())
    ids = [seat.id for seat in (*seats, *unmeasured)]
    if not seats or len(set(ids)) != len(ids):
        raise ReadinessError("seat ids")
    timeout = raw.get("hard_timeout_s")
    if type(timeout) is not int or not 60 <= timeout <= 3600:
        raise ReadinessError("hard_timeout_s")
    if not all(isinstance(raw.get(key), str) and raw[key] for key in ("repo", "owner")):
        raise ReadinessError("repo or owner")
    return Config(raw["repo"], raw["owner"], timeout, seats, unmeasured)


# --- the canary's brief and its evidence -----------------------------------------------------------------------------


def brief(tools: Sequence[str], nonce: str, values: Mapping[str, str]) -> str:
    """The canary's brief. A marker prints the exit status, so its digit appears only in real command output."""
    steps = []
    for tool in tools:
        if tool == SOURCES:
            steps.append(f'Call the Sources MCP tool {SOURCES_TOOL} with the word "{SOURCES_WORD}".')
        else:
            steps.append(f'Run: {CHECKS[tool].command.format(**values)}; echo "TR:{nonce}:{tool}:$?"')
    numbered = "\n".join(f"{number}. {step}" for number, step in enumerate(steps, 1))
    return ("Tool readiness canary. Change nothing. Do each step once, exactly as written, as its own separate tool "
            "call. If a step fails, do not repair or retry it: go to the next one. Do not explain.\n\n"
            f"{numbered}\n\nThen reply DONE, with any closing line the dispatcher asks for.\n")


def _text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(_text(item) for item in value)
    if isinstance(value, Mapping):
        return "\n".join(_text(value[key]) for key in ("text", "content", "output", "stdout", "aggregated_output")
                         if key in value)
    return ""


@dataclass(frozen=True)
class Call:
    name: str
    command: str
    output: str
    error: bool


def _command(arguments: object) -> str:
    if not isinstance(arguments, Mapping):
        return ""
    value = next((arguments[key] for key in ("command", "cmd", "CommandLine") if key in arguments), "")
    return " ".join(value) if isinstance(value, list) and all(isinstance(item, str) for item in value) else _text(value)


def tool_calls(lines: Iterable[str]) -> Iterator[Call]:
    """Each finished tool call in a Claude, Codex or AGY log, with the output the harness recorded for it."""
    pending: dict[str, tuple[str, str]] = {}
    for line in lines:
        if not line.lstrip().startswith("{"):
            continue
        try:
            event = json_depth.loads(line, max_depth=_JSON_MAX_DEPTH)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        message, item, step = event.get("message"), event.get("item"), event.get("step_update")
        if isinstance(message, dict) and isinstance(message.get("content"), list):
            for part in message["content"]:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "tool_use":
                    pending[str(part.get("id"))] = (str(part.get("name")), _command(part.get("input")))
                elif part.get("type") == "tool_result" and str(part.get("tool_use_id")) in pending:
                    name, command = pending.pop(str(part["tool_use_id"]))
                    yield Call(name, command, _text(part.get("content")), part.get("is_error") is True)
        elif event.get("type") == "item.completed" and isinstance(item, dict):
            if item.get("type") == "command_execution":
                yield Call("shell", _text(item.get("command")), _text(item.get("aggregated_output")), False)
            elif item.get("type") == "mcp_tool_call":
                yield Call(f"mcp__{item.get('server')}__{item.get('tool')}", "",
                           _text(item.get("result")) or _text(item.get("error")), bool(item.get("error")))
        elif isinstance(step, dict) and step.get("step_type") == "tool" and step.get("state") in {"DONE", "ERROR"}:
            raw_info = step.get("tool_info")
            info: Mapping[str, Any] = raw_info if isinstance(raw_info, dict) else {}
            raw_parameters = info.get("parameters")
            parameters: Mapping[str, Any] = raw_parameters if isinstance(raw_parameters, dict) else {}
            name = str(step.get("tool_name"))
            if name == "call_mcp_tool":
                name = f"mcp__{parameters.get('ServerName')}__{parameters.get('ToolName')}"
            yield Call(name, _command(parameters), _text(info.get("output")), step["state"] == "ERROR")


def public_error(text: str) -> str:
    """The lines that name a tool's error (else its last ones), short and fit for the public panel.

    It carries no secret, host path or OPSEC finding.
    """
    lines = [line.strip() for line in text.splitlines() if line.strip() and not _FRAME.match(line.strip())]
    shown = [line for line in lines if _ERROR_LINE.search(line)][:2] or lines[-3:]
    cleaned = _HOST_PATH.sub("<path>", redact_text(" | ".join(shown)) or "")[:MAX_ERROR_CHARS]
    unsafe = scan_text(cleaned) or _PATH_REMAINS.search(cleaned)
    return "[withheld: the error text did not pass the privacy scan]" if unsafe else cleaned


def _cell(status: str, reason: str | None = None, error: str = "") -> dict[str, Any]:
    return {"status": status, "reason": reason, "error": public_error(error) or None}


def judge(tools: Sequence[str], calls: Sequence[Call], nonce: str, task_status: str) -> dict[str, dict[str, Any]]:
    """Each needed tool's result from the recorded calls. A finished task that never called a tool fails it."""
    results = {}
    for tool in tools:
        if tool == SOURCES:
            found = [call for call in calls if call.name == f"mcp__sources__{SOURCES_TOOL}"]
            good = any(not call.error and SOURCES_WORD in call.output for call in found)
        else:
            check, marker = CHECKS[tool], re.compile(rf"^TR:{re.escape(nonce)}:{tool}:(\d+)\s*$", re.M)
            found = [call for call in calls if check.command_has in call.command and marker.search(call.output)]
            good = any(marker.findall(call.output)[-1] == "0" and check.expect.search(call.output) for call in found)
            # A call the harness itself refused prints no marker. It is still the tool's own answer.
            found = found or [call for call in calls if check.command_has in call.command]
        if good:
            results[tool] = _cell(PASS)
        elif found:
            results[tool] = _cell(FAIL, "tool_failed", found[-1].output)
        elif task_status in _FINISHED:
            results[tool] = _cell(FAIL, "tool_never_called")
        else:
            results[tool] = _cell(NOT_RUN, f"task_{task_status}" if _TOKEN.fullmatch(task_status) else "task_ended_early")
    return results


# --- what real tasks did ---------------------------------------------------------------------------------------------

_USES = {"github": re.compile(r"\bgh\s"), "tests": re.compile(r"\bpytest\b"), "browser": re.compile(r"playwright"),
         "push": re.compile(r"\bgit\b[^;&|\n]*\spush\b|lu_machinery\.publish\s+push"), "fleet": re.compile(r"lu_machinery\.fleet_comms\b")}
# How a harness, shell or runtime says that a tool is not there or not allowed.
_MISSING = re.compile(
    r"No such tool available|unknown (?:MCP )?(?:tool|server)|MCP server \S+ (?:not found|is not connected)|command not found"
    r"|No module named '?(?:pytest|lu_machinery)|Cannot find module 'playwright'|Executable doesn't exist"
    r"|(?:python[\d.]*|gh|git|node): No such file or directory|\bForbidden\b|\bHTTP 403\b", re.I)
_MISSING_MAX_CHARS = 2000  # a missing tool answers briefly; a longer output is real work that may quote such a line
CANARY_PREFIX = "toolcheck-"


def _log_calls(record: Mapping[str, Any]) -> list[Call]:
    with Path(str(record["log_paths"]["stdout"])).open("rb") as handle:
        return list(tool_calls(handle.read(tool_usage.MAX_LOG_BYTES).decode("utf-8", errors="replace").splitlines()))


def role_of(record: Mapping[str, Any]) -> str:
    from lu_machinery.review.record_cf_verdict import is_pr_review_dispatch

    if "orchestrator" in record:
        return "coordinator"
    if record.get("mode") == "workspace-write":
        return "writer"
    return "reviewer" if record.get("review_author_model") or is_pr_review_dispatch(record) else "recon"


def usage_by_role(records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Per role and tool over settled tasks: ``used`` tasks, ``calls``, and ``missing`` tasks told the tool is absent.

    ``telemetry.tool_usage`` counts what the task's trace also shows; pushes and Fleet calls are counted here. A task
    whose log cannot be read is ``unread``, never a task that used nothing.
    """
    roles: dict[str, dict[str, Any]] = {}
    for record in records:
        row = roles.setdefault(role := role_of(record), {
            "role": role, "tasks": 0, "unread": 0,
            "tools": {tool: {"used": 0, "calls": 0, "missing": 0} for tool in TOOLS}})
        row["tasks"] += 1
        usage = tool_usage.record_tool_usage(record)
        try:
            calls = _log_calls(record)
        except (OSError, KeyError, TypeError):
            usage = None
        if usage is None:
            row["unread"] += 1
            continue
        of_tool = {tool: [call for call in calls if (call.name.startswith("mcp__sources__") if tool == SOURCES
                                                     else _USES[tool].search(call.command))] for tool in TOOLS}
        counts = {SOURCES: sum(usage.sources_mcp.values()), "github": usage.github_reads, "tests": usage.test_runs,
                  "browser": usage.browser_runs, "push": len(of_tool["push"]), "fleet": len(of_tool["fleet"])}
        for tool, count in counts.items():
            cell = row["tools"][tool]
            cell["calls"] += count
            cell["used"] += bool(count)
            cell["missing"] += any(len(call.output) <= _MISSING_MAX_CHARS and _MISSING.search(call.output)
                                   for call in of_tool[tool])
    return [roles[role] for role in sorted(roles)]


def _usage_since_last_run(batch_state: Path) -> dict[str, Any] | None:
    """Real tasks that ended since the last stored count (at most a week back), or None when it cannot be taken."""
    from lu_machinery.dispatcher import store

    until = datetime.now(UTC)
    try:
        runs, _unreadable = read_runs(batch_state)
        ends = [parse_time(run["usage"].get("until")) for run in runs if isinstance(run.get("usage"), dict)]
        since = max([until - timedelta(days=7), *(end for end in ends if end)]) if ends else until - timedelta(days=1)

        def ended(record: Mapping[str, Any]) -> bool:
            moment = parse_time(record.get("finished_at"))
            return moment is not None and since < moment <= until and not str(record["task_id"]).startswith(CANARY_PREFIX)

        roles = usage_by_role(store.list_tasks(include_archive=True, match_record=ended))
    except (OSError, ValueError) as exc:
        print(f"tool readiness: real use was not counted ({type(exc).__name__})", file=sys.stderr)
        return None
    return {"since": _utc(since), "until": until.astimezone(UTC).isoformat(), "roles": roles}


# --- stored history --------------------------------------------------------------------------------------------------


def _utc(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_time(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return parsed if parsed is not None and parsed.tzinfo is not None else None


@contextmanager
def _locked(batch_state: Path) -> Iterator[int]:
    """The store directory's descriptor, held under its one writer lock."""
    directory = batch_state / STATE_DIR
    directory.mkdir(mode=0o700, exist_ok=True)
    dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        with os.fdopen(safe_open_below(dir_fd, "store.lock", os.O_RDWR | os.O_CREAT), "r+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield dir_fd
    finally:
        os.close(dir_fd)


def _append(dir_fd: int, name: str, rows: Sequence[Mapping[str, Any]]) -> None:
    if not rows:
        return
    data = "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows).encode()
    with os.fdopen(safe_open_below(dir_fd, name, os.O_RDWR | os.O_CREAT | os.O_APPEND), "r+b") as handle:
        size = os.fstat(handle.fileno()).st_size
        if size:
            handle.seek(size - 1)
            if handle.read(1) != b"\n":
                data = b"\n" + data  # end a line a crash cut short, so it cannot swallow this one
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


class History(NamedTuple):
    runs: list[dict[str, Any]]  # oldest first
    unreadable: int
    newest_lost: bool  # the last line is damaged, so what the newest run found is unknown until the next one


def _rows(batch_state: Path, name: str, schema: str) -> History:
    """The stored rows in file order. A missing file is an empty history."""
    try:
        with (batch_state / STATE_DIR / name).open("rb") as handle:
            raw = handle.read(_MAX_STORE_BYTES + 1)
    except FileNotFoundError:
        return History([], 0, False)
    if len(raw) > _MAX_STORE_BYTES:
        raise ReadinessError("store too large")
    rows, bad, lost = [], 0, False
    for line in jsonl_lines(raw.decode("utf-8", errors="replace")):
        if not line.strip():
            continue
        try:
            row = json_depth.loads(line, max_depth=16)
        except (ValueError, RecursionError):
            row = None
        lost = not (isinstance(row, dict) and row.get("schema") == schema and isinstance(row.get("run_id"), str))
        if lost:
            bad += 1
        else:
            rows.append(row)
    return History(rows, bad, lost)


def read_runs(batch_state: Path) -> History:
    rows, bad, lost = _rows(batch_state, RUNS_FILE, RUN_SCHEMA)
    good = [row for row in rows if parse_time(row.get("finished_at")) and isinstance(row.get("cells"), list)]
    return History(sorted(good, key=lambda row: parse_time(row["finished_at"]) or datetime.min),
                   bad + len(rows) - len(good), lost or (bool(rows) and rows[-1] not in good))


def results(run: Mapping[str, Any]) -> dict[tuple[str, str, str], dict[str, Any]]:
    """``(server, seat, tool)`` to that tool's result in one run."""
    return {(cell["server"], cell["seat"], tool): result
            for cell in run["cells"] for tool, result in cell["tools"].items()}


def changes(runs: Sequence[Mapping[str, Any]]) -> dict[tuple[str, str, str], str]:
    """How each cell of the newest run compares with the last run that measured it.

    ``not_run`` measured nothing, so it is skipped when looking back and never reads as a recovery or a new failure.
    """
    if not runs:
        return {}
    earlier = [results(run) for run in reversed(runs[:-1])]
    labels = {(FAIL, PASS): "broke", (PASS, FAIL): "recovered"}
    found = {}
    for key, result in results(runs[-1]).items():
        before = next((old[key]["status"] for old in earlier if key in old and old[key]["status"] != NOT_RUN), None)
        now = result["status"]
        found[key] = ("not_measured" if now == NOT_RUN else "first_result" if before is None
                      else labels.get((now, before), "unchanged"))
    return found


# --- cases -----------------------------------------------------------------------------------------------------------


def case_id(key: tuple[str, str, str]) -> str:
    return ":".join((SIGNAL_ID, *key))


def replay(runs: Sequence[Mapping[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """The cases open after the newest run, and each run's case events (``observed``, ``resolved``) by run ID."""
    cases: dict[str, dict[str, Any]] = {}
    events: dict[str, list[dict[str, Any]]] = {}
    last: dict[tuple[str, str, str], dict[str, Any]] = {}
    for run in runs:
        found, changed = results(run), events.setdefault(run["run_id"], [])

        def event(name: str, key: tuple[str, str, str], reason: object, run: Mapping[str, Any] = run) -> dict[str, Any]:
            return {"event": name, "case_id": case_id(key), "signal_id": SIGNAL_ID, "owner": run.get("owner"), "key": key,
                    "reason": reason, "occurred_at": run["finished_at"]}

        for key, result in found.items():
            unseen = (result["status"] == NOT_RUN and result["reason"] not in DECLARED_REASONS
                      and last.get(key, {}).get("status") == NOT_RUN)
            if (result["status"] == FAIL or unseen) and case_id(key) not in cases:
                changed.append(event("observed", key, result["reason"]))
                cases[case_id(key)] = changed[-1]
            elif result["status"] == PASS and cases.pop(case_id(key), None):
                changed.append(event("resolved", key, None))
        # A stored run covers every configured cell, so a case without one left the check.
        for case in [case for case, row in cases.items() if row["key"] not in found]:
            changed.append(event("resolved", cases.pop(case)["key"], "no_longer_checked"))
        last = found
    return cases, events


Notify = Callable[[str, str, str], bool]


def _message(events: Sequence[Mapping[str, Any]]) -> str:
    lines = []
    for row in events:
        server, seat, tool = row["key"]
        lines.append(f"{'OPEN' if row['event'] == 'observed' else 'CLEARED'} {seat} on {server}: {tool}"
                     + (f" ({row['reason']})" if row["reason"] else ""))
    return ("Tool readiness: a role's tool changed state in the daily check.\n" + "\n".join(lines)
            + "\nDetails: GET /api/ops/v1/tool-readiness. A case closes when its tool passes again.")


def record_run(batch_state: Path, run: Mapping[str, Any], *, notify: Notify) -> dict[str, list[str]]:
    """Append one run, then tell the owner about every stored run whose case changes were not delivered yet.

    Both the message and its key come from the stored run, so a repeat after a crash or a failed send is the same message.
    """
    with _locked(batch_state) as dir_fd:
        _append(dir_fd, RUNS_FILE, [run])
        _cases, events = replay(read_runs(batch_state).runs)
        told = {row["run_id"] for row in _rows(batch_state, NOTICES_FILE, NOTICE_SCHEMA).runs}
        for run_id, changed in events.items():
            if changed and run_id not in told and notify(str(changed[0]["owner"]), _message(changed), f"tool-readiness-{run_id}"):
                _append(dir_fd, NOTICES_FILE, [{"schema": NOTICE_SCHEMA, "event": "notified", "run_id": run_id,
                                                "occurred_at": _utc(datetime.now(UTC))}])
    return {name: [row["case_id"] for row in events[run["run_id"]] if row["event"] == event]
            for name, event in (("opened", "observed"), ("resolved", "resolved"))}


# --- readers ---------------------------------------------------------------------------------------------------------


def panel_rows(runs: Sequence[Mapping[str, Any]], cases: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The newest run as role by server by tool, with each cell's change and since when its case is open."""
    if not runs:
        return []
    change, rows = changes(runs), []
    for cell in runs[-1]["cells"]:
        for tool, result in cell["tools"].items():
            key = (cell["server"], cell["seat"], tool)
            rows.append({**{name: cell[name] for name in ("server", "seat", "role", "family", "mode")}, "tool": tool,
                         "status": result["status"], "reason": result["reason"], "error": result["error"],
                         "change": change[key], "case_open_since": cases.get(case_id(key), {}).get("occurred_at")})
    return rows


def weekly(runs: Sequence[Mapping[str, Any]], cases: Mapping[str, Mapping[str, Any]], *, until: datetime) -> list[dict[str, Any]]:
    """The last seven days per server, role and tool: results counted over every run, and the newest one."""
    window = [run for run in runs if until - timedelta(days=7) < (parse_time(run["finished_at"]) or until) <= until]
    counts: dict[tuple[str, str, str], Counter[str]] = {}
    newest: dict[tuple[str, str, str], Counter[str]] = {}
    opened: Counter[tuple[str, str, str]] = Counter()
    for run in window:
        latest: dict[tuple[str, str, str], Counter[str]] = {}
        for cell in run["cells"]:
            for tool, result in cell["tools"].items():
                key = (cell["server"], cell["role"], tool)
                counts.setdefault(key, Counter())[result["status"]] += 1
                latest.setdefault(key, Counter())[result["status"]] += 1
                if run is window[-1] and case_id((cell["server"], cell["seat"], tool)) in cases:
                    opened[key] += 1
        newest = latest
    return [{"server": key[0], "role": key[1], "tool": key[2], **{name: count[name] for name in (PASS, FAIL, NOT_RUN)},
             "last": next((name for name in (FAIL, NOT_RUN, PASS) if newest.get(key, Counter())[name]), None),
             "open_cases": opened[key]} for key, count in sorted(counts.items())]


def weekly_usage(runs: Sequence[Mapping[str, Any]], *, until: datetime) -> list[dict[str, Any]]:
    """The last seven days of real use, summed per role and tool."""
    total: dict[tuple[str, str], Counter[str]] = {}
    for run in runs:
        if not (isinstance(run.get("usage"), dict) and until - timedelta(days=7) < (parse_time(run["finished_at"]) or until) <= until):
            continue
        for row in run["usage"]["roles"]:
            for tool, cell in row["tools"].items():
                total.setdefault((row["role"], tool), Counter()).update(
                    {"tasks": row["tasks"], "unread": row["unread"], **cell})
    return [{"role": role, "tool": tool, **{name: count[name] for name in ("tasks", "unread", "used", "calls", "missing")}}
            for (role, tool), count in sorted(total.items())]


def usage_markdown(rows: Sequence[Mapping[str, Any]]) -> str:
    title = "\n### Real tasks\n\n"
    if not rows:
        return title + "No count is stored for this week, so nothing is known.\n"
    lines = ["| Role | Tool | Tasks | Log unread | Used it | Calls | Told it is missing |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: |"]
    names = ("role", "tool", "tasks", "unread", "used", "calls", "missing")
    lines += [f"| {' | '.join(str(row[name]) for name in names)} |" for row in rows]
    return title + "\n".join(lines) + "\n"


def weekly_markdown(rows: Sequence[Mapping[str, Any]], runs: int, until: datetime) -> str:
    """The retro's table. An empty week says so instead of showing an empty table."""
    title = f"## Tool readiness, 7 days to {_utc(until)}\n\n"
    if not rows:
        return title + "No run is stored for this week, so nothing is known.\n"
    lines = ["| Server | Role | Tool | Pass | Fail | Not run | Last | Open cases |",
             "| --- | --- | --- | ---: | ---: | ---: | --- | ---: |"]
    for row in rows:
        values = (row["server"], row["role"], row["tool"], row[PASS], row[FAIL], row[NOT_RUN],
                  str(row["last"] or "-").replace("_", " "), row["open_cases"])
        lines.append(f"| {' | '.join(map(str, values))} |")
    table = "\n".join(lines)
    return f"{title}{runs} run(s). \"Not run\" measured nothing and is not a pass.\n\n{table}\n"


# --- the runner ------------------------------------------------------------------------------------------------------

# The dispatcher's exit statuses for a launch that certainly did not happen: refused, no room now, no disk.
_REFUSED, _DEFERRED, _DISK_FULL = 2, 3, 4
# A full peer is refused with status 2. These reasons pass with time, as an admission refusal does.
_PEER_FULL = re.compile(r"placement_server_ineligible: [^:]+: (?:worker_limit|memory_pressure_high|pressure_unknown"
                        r"|below_memory_floor|does_not_fit|snapshot_stale|snapshot_missing)\b")
ADMISSION = "admission"  # the reason of a cell the server had no room for
UNSETTLED = "task_not_settled"  # the canary may still run, so nothing more is launched
# A PR with failed checks or a used-up review budget is refused. A reviewer then tries one more PR, so a single bad PR
# does not read as a seat that cannot be measured.
MAX_TARGETS = 2
Command = Callable[[Sequence[str], float], CommandResult]


@dataclass(frozen=True)
class RunSettings:
    """Bounds of one daily run. Production uses the defaults; tests pass their own."""

    window_s: float = 4 * 3600.0  # no canary is launched later than this
    pause_s: float = 600.0  # before the second pass over the cells a busy server did not admit; doubles each pass
    settle_margin_s: float = 600.0
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic


def command_in(folder: Path) -> Command:
    """Runs commands in one checkout. The dispatcher's review gate finds the PR's repository from that folder."""
    return lambda argv, timeout: run_command(list(argv), cwd=folder, timeout_s=int(timeout))


@dataclass(frozen=True)
class PullRequest:
    number: int
    author: str  # the agent name its branch starts with


def targets_for(config: Config, seat: Seat, pulls: Sequence[PullRequest]) -> Sequence[tuple[int, str | None]]:
    """The PRs a canary may read, best first, each with the author model to pass beside it for a reviewer.

    A reviewer needs a PR by another family. The dispatcher compares families only, so that family's writer seat
    names the model. No review setting is passed, so the task is no review of record and charges no round.
    """
    if not seat.pr:
        return [(pull.number, None) for pull in pulls[:1]]
    authors = {other.agent: other.model for other in config.seats if other.role == "writer" and other.family != seat.family}
    return [(pull.number, authors[pull.author]) for pull in pulls if pull.author in authors][:MAX_TARGETS]


def servers() -> dict[str, str]:
    """Public label to dispatcher server name: this server first, then every configured peer.

    A label comes from the server's own name, so its history and cases stay its own when another server comes or goes.
    """
    from lu_machinery.dispatcher import placement

    peers = sorted(placement.PlacementConfiguration.load().servers)
    return {"main": placement.MAIN, **{f"peer-{hashlib.sha256(name.encode()).hexdigest()[:6]}": name for name in peers}}


def _launch_args(config: Config, seat: Seat, server: str, task_id: str, prompt: Path,
                 target: tuple[int, str | None]) -> list[str]:
    argv = [sys.executable, "-I", "-m", "lu_machinery.dispatch", "dispatch", "--agent", seat.agent, "--model", seat.model,
            "--mode", seat.mode, "--repo", config.repo, "--server", server, "--worktree", "--task-id", task_id,
            "--prompt-file", str(prompt), "--initiator", config.owner, "--hard-timeout", str(config.hard_timeout_s)]
    if seat.effort:
        argv += ["--effort", seat.effort]
    if target[1]:
        argv += ["--pr", str(target[0]), "--review-author-model", target[1]]
    if seat.mode == "workspace-write":
        argv += ["--owned-path", "LICENSE"]  # the canary changes nothing; a write task must name some path
    return argv


def _refusal(launched: CommandResult) -> str:
    """The refusal line; what comes before it is admission chatter."""
    return (launched.stderr.strip().splitlines() or [""])[-1]


def _no_room(launched: CommandResult) -> bool:
    return launched.returncode == _DEFERRED or (
        launched.returncode == _REFUSED and _PEER_FULL.search(_refusal(launched)) is not None)


def run_seat(config: Config, seat: Seat, label: str, server: str, run_id: str, *, slug: str,
             pulls: Sequence[PullRequest], command: Command, read_record: Callable[[str], Mapping[str, Any]],
             settings: RunSettings) -> dict[str, Any]:
    """Dispatch one canary, wait for it and judge every tool its role needs.

    A server without room is asked once. The caller decides when to ask again.
    """
    nonce = secrets.token_hex(4)
    cell: dict[str, Any] = {"server": label, "seat": seat.id, "role": seat.role, "family": seat.family, "mode": seat.mode,
            "model": seat.model, "task_id": None}

    def unmeasured(reason: str, error: str = "") -> dict[str, Any]:
        return {**cell, "tools": {tool: _cell(NOT_RUN, reason, error) for tool in seat.tools}}

    result = unmeasured("no_pull_request")
    limit = config.hard_timeout_s + settings.settle_margin_s
    for attempt, target in enumerate(targets_for(config, seat, pulls)):
        task_id = cell["task_id"] = f"{run_id}-{label}-{seat.id}" + (f"-{attempt + 1}" if attempt else "")
        values = {"pr": str(target[0]), "slug": slug, "branch": task_id, "task_id": task_id}
        with tempfile.TemporaryDirectory(prefix="tool-readiness-") as folder:
            prompt = Path(folder) / "canary.md"
            prompt.write_text(brief(seat.tools, nonce, values), encoding="utf-8")
            argv = _launch_args(config, seat, server, task_id, prompt, target)
            # The dry run passes the same admission check and records nothing; a refused launch leaves a failed record.
            # Another task can still take the last slot in between. Then that one record stays and the cell is not retried.
            launched = command([*argv, "--dry-run"], 300.0)
            if _no_room(launched):
                return unmeasured(ADMISSION, _refusal(launched))
            if not launched.returncode:
                launched = command(argv, 300.0)
                if launched.returncode not in {0, _REFUSED, _DEFERRED, _DISK_FULL}:
                    return unmeasured(UNSETTLED, _refusal(launched))
        if _no_room(launched):
            return unmeasured("launch_deferred", _refusal(launched))
        if launched.returncode:
            result = unmeasured("launch_refused", _refusal(launched))
            continue
        waited = command([sys.executable, "-I", "-m", "lu_machinery.dispatch", "wait", task_id, "--timeout", str(int(limit))], limit + 60)
        if waited.returncode not in {0, 1}:  # 0 done, 1 failed; anything else does not prove that the task ended
            return unmeasured(UNSETTLED)
        record: Mapping[str, Any] = {}
        try:
            record = read_record(task_id)
            return {**cell, "tools": judge(seat.tools, _log_calls(record), nonce, str(record.get("status")))}
        except (OSError, ValueError, KeyError, TypeError):
            # No log: usually the PR's checkout could not be set up, so the agent never started. The record says why.
            result = unmeasured("no_task_log", str(record.get("error") or ""))
    return result


def run_check(config: Config, places: Mapping[str, str], *, slug: str, pulls: Sequence[PullRequest],
              read_record: Callable[[str], Mapping[str, Any]], command: Command, only: Sequence[str] = (),
              settings: RunSettings | None = None) -> dict[str, Any]:
    """Every seat (or ``only`` these) on every server, one canary at a time.

    Real work comes first: a cell whose server has no room waits for the next pass, and the pause between passes
    doubles. A cell still not admitted when the window closes is stored as not run, with the reason ``admission``.
    """
    settings = settings or RunSettings()
    run_id = f"{CANARY_PREFIX}{datetime.now(UTC):%Y%m%d}-{secrets.token_hex(3)}"

    def unmeasured(label: str, seat: Seat, reason: str | None) -> dict[str, Any]:
        return {"server": label, "seat": seat.id, "role": seat.role, "family": seat.family, "mode": seat.mode,
                "model": seat.model or None, "task_id": None, "tools": {tool: _cell(NOT_RUN, reason) for tool in seat.tools}}

    started, deadline, pause = datetime.now(UTC), settings.clock() + settings.window_s, settings.pause_s
    pending = [(label, seat) for label in places for seat in config.seats if not only or seat.id in only]
    found = {(label, seat.id): unmeasured(label, seat, "window_closed") for label, seat in pending}
    while pending:
        waiting = []
        for label, seat in pending:
            if settings.clock() >= deadline:
                break
            cell = run_seat(config, seat, label, places[label], run_id, slug=slug, pulls=pulls, command=command,
                            read_record=read_record, settings=settings)
            found[label, seat.id] = cell
            if any(result["reason"] == UNSETTLED for result in cell["tools"].values()):
                deadline = settings.clock()
                break
            if any(result["reason"] == ADMISSION for result in cell["tools"].values()):
                waiting.append((label, seat))
        if settings.clock() + pause >= deadline:
            break
        if waiting:
            settings.sleep(pause)
            pause *= 2
        pending = waiting
    cells = [*found.values(), *(unmeasured(label, seat, seat.reason) for label in places for seat in config.unmeasured if not only)]
    return {"schema": RUN_SCHEMA, "run_id": run_id, "owner": config.owner, "started_at": _utc(started), "finished_at": _utc(datetime.now(UTC)),
            "cells": cells}


def _publish(recipient: str, body: str, key: str) -> bool:
    from lu_machinery.fleet_comms.authority import open_authority_service

    try:
        with open_authority_service() as service:
            service.publish_message(sender="dispatcher", body=body, recipients=[recipient], idempotency_key=key,
                                    provenance={"Source": "tool-readiness", "Agent": "dispatcher", "Via": "fleet-comms"})
    except Exception as exc:  # whatever stopped the message, its case stays unnotified and is sent again
        print(f"tool readiness: the owner was not told ({type(exc).__name__}); the next run tries again", file=sys.stderr)
        return False
    return True


def open_pull_requests(slug: str, command: Command) -> list[PullRequest]:
    """The open, same-repository PRs that can be reviewed, newest first. An old branch with conflicts cannot. Empty when they cannot be read."""
    found = command(["gh", "pr", "list", "--repo", slug, "--state", "open", "--limit", "50", "--json",
                     "number,isDraft,isCrossRepository,headRefName,mergeable"], 60.0)
    try:
        rows = json_depth.loads(found.stdout, max_depth=8) if found.returncode == 0 else []
        ready = [PullRequest(row["number"], row["headRefName"].split("/")[0]) for row in rows
                 if not row["isDraft"] and not row["isCrossRepository"] and row["mergeable"] != "CONFLICTING"]
    except (ValueError, KeyError, TypeError, AttributeError):
        return []
    return sorted(ready, key=lambda pull: pull.number, reverse=True)


def main(argv: Sequence[str] | None = None) -> int:
    from lu_machinery.state_paths import batch_state_dir

    parser = argparse.ArgumentParser(
        prog="python -m lu_machinery.ops.tool_readiness", description=(__doc__ or "").split("\n\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Examples:\n  python -I -m lu_machinery.ops.tool_readiness run\n"
        "  python -I -m lu_machinery.ops.tool_readiness run --seat recon-claude --server main --no-store\n"
        "  python -I -m lu_machinery.ops.tool_readiness weekly\n"
        "Outputs: run dispatches one short task per seat and server, stores the results and tells the owner about "
        "changed cases; weekly prints a Markdown table.\n"
        "Exit codes: 0 = done, whatever the tools' results; 2 = invalid usage or configuration; 4 = store unreadable.\n"
        "Related: GET /api/ops/v1/tool-readiness, docs/runbooks/tool-readiness.md, issue #3073.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Run the check on every server and store it")
    run.add_argument("--seat", action="append", default=[], help="Only this seat id (repeatable; default: all)")
    run.add_argument("--server", action="append", default=[], help="Only this server label, e.g. main (repeatable; default: all)")
    run.add_argument("--no-store", action="store_true", help="Print the run as JSON; store nothing and tell nobody (default: off)")
    commands.add_parser("weekly", help="Print the last seven days as a table for the retro")
    args = parser.parse_args(argv)
    try:
        if args.command == "weekly":
            runs, _unreadable, newest_lost = read_runs(batch_state_dir())
            if newest_lost:
                raise ReadinessError("the newest stored run is unreadable")
            now = datetime.now(UTC)
            count = sum(now - timedelta(days=7) < (parse_time(item["finished_at"]) or now) <= now for item in runs)
            print(weekly_markdown(weekly(runs, replay(runs)[0], until=now), count, now)
                  + usage_markdown(weekly_usage(runs, until=now)), end="")
            return 0
    except (OSError, ReadinessError) as exc:
        print(f"tool readiness: {exc if isinstance(exc, ReadinessError) else type(exc).__name__}", file=sys.stderr)
        return 4
    from lu_machinery.dispatcher import store
    from lu_machinery.orchestration.fleet_repos import resolve_active_fleet_repo, resolve_fleet_repo

    config, places = load_config(), servers()
    if not set(args.seat) <= {seat.id for seat in config.seats} or not set(args.server) <= set(places):
        parser.error("unknown --seat or --server")
    if (args.seat or args.server) and not args.no_store:
        parser.error("a partial run needs --no-store: stored runs always cover every seat and server")
    places = {label: name for label, name in places.items() if not args.server or label in args.server}
    slug = resolve_active_fleet_repo(config.repo).active_github
    command = command_in(resolve_fleet_repo(config.repo, primary_root=batch_state_dir().parent)[1])
    finished = run_check(config, places, slug=slug, pulls=open_pull_requests(slug, command), only=args.seat, command=command,
                         read_record=lambda task_id: store.read(task_id) or {})
    if args.no_store:
        print(json.dumps(finished, ensure_ascii=False, indent=2))
        return 0
    print(json.dumps(record_run(batch_state_dir(), finished, notify=_publish)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

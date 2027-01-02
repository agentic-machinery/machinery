"""Daily measured check that every agent role has the tools its job needs, on every server (#3073).

One short real task per seat (``config/tool_readiness.yaml``) goes through the ordinary dispatcher to each server and
uses each needed tool once. This is black-box monitoring: the same check runs from every location, and a pass means
the right content came back, not only that a command ended. A tool's result is read from the task's recorded tool
output. What the agent writes in its reply is never evidence.

- ``pass``: the tool ran and returned the expected content.
- ``fail``: it ran and did not, or the task finished without ever calling it (how a missing connection looks).
- ``not_run``: nothing was measured, because the launch was refused or the task was cut short. Never a pass or a fail.
  Its reason starts with ``not_checked:`` when there was only no start to give now (an account, its usage, the load, a
  missing place, or no pull request a reviewer may read). That says nothing about a tool.

Runs are appended to ``batch_state/tool-readiness/runs.jsonl``, the only record of results. Cases are replayed from it, so
no crash can lose one: only a failing cell opens a case, and it stays open across any number of unmeasured runs until
the tool passes again or leaves the check. An unmeasured cell (``not_run``, including refused or deferred starts) opens
and closes no case; the owner is told once when a cell outside ``DECLARED_REASONS`` stays unmeasured for more than a
day. ``notices.jsonl`` beside it names the runs whose changes the owner was told.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import itertools
import json
import math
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

from lu_machinery import config_layer
from lu_machinery.api.opsec_scan import scan_text
from lu_machinery.common import json_depth, task_log_io
from lu_machinery.common.jsonl import jsonl_lines
from lu_machinery.common.safe_open import safe_open_below
from lu_machinery.orchestration.process_identity import CommandResult, run_command
from lu_machinery.secret_redactor import redact_text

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
_MAX_LOG_BYTES = 32 * 1024 * 1024
_TOKEN = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
# A harness's own frame around a tool's output.
_FRAME = re.compile(r"TR:|Command exited with code \d+\.$|Command output:$")
_ERROR_LINE = re.compile(r"error|denied|forbidden|refused|not found|no module|no such|cannot|unavailable|timed out", re.I)
# Treat every slash as a possible root. Never guess which characters a path can contain or where it ends.
_HOST_PATH = re.compile(r"""['"`]?(?:file:)?/.*""")
# Only these public reason codes can be copied out of a placement diagnostic.
_PEER_FULL = re.compile(r"placement_server_ineligible: [^:]+: (memory_pressure_high|pressure_unknown|load_above_aim"
                        r"|disk_busy|cpu_busy|load_unknown|below_memory_floor|does_not_fit|snapshot_stale|snapshot_missing|disk_full"
                        r"|disk_unknown)\b")
# The dispatcher's codes for a start it refuses only for an account's pause or usage. An unreadable policy is a bad setting.
_ACCOUNT_HELD = re.compile(r"(?<!\w)(MODEL_PAUSED|MODEL_HEADROOM(?:_USAGE_UNKNOWN|_MONITOR_UNAVAILABLE)?|credit_exhausted"
                           r"|CREDIT_PERIOD_MODEL_REFUSED(?!.* is policy_error\b)|allowance pacing)(?=:|\s*$)")
# What names the cause of a start deferred by exit status. It never decides whether the start counts as checked.
_DEFER_CAUSE = re.compile(r"((?:subscription_meter|load)_defer=[a-z_]+)|(memory_pressure_high|memory_pressure_unknown"
                          r"|release_hold_active|release_hold_unreadable|allowance pacing):|(rate limited)"
                          r"|(MemAvailable|load) [\d.]+ (?:GiB|per CPU)")
# The dispatcher's code for a check that turned red after ``is_green`` read it. Another PR may still do.
_RED_PR = "REVIEW_REQUIRED_CHECK_FAILED"
HELD = "not_checked:"  # begins the reason of a cell whose start was only refused for now; the cause's code follows
NEVER_MEASURED = "never_measured:"  # begins the close reason of a legacy two-miss case that never had a real failure
CASE_POLICY = "fail-only"
LEGACY_CLOSE_NOTICE_ID = "close-unmeasured"
UNCHECKED_AFTER = timedelta(days=1)  # not-a-parameter: "more than one day" is the promise of #3170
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
    # and modules are not evidence. Reviewers link their test runner at ``.venv``; write worktrees have no local
    # ``.venv`` and use the primary checkout's ``.venv`` via ``--git-common-dir`` (as the product's CLAUDE.md names).
    # Writing the temp file in Python avoids a shell-variable redirect beside ``git-common-dir``, which the primary
    # write guard would otherwise block as an unresolved write target.
    "tests": Check("-m pytest", "P=.venv/bin/python; "
                   "if [ ! -x \"$P\" ] && G=$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null); "
                   "then P=\"$G/../.venv/bin/python\"; fi; "
                   "[ -x \"$P\" ] || P=\"$LEARN_UKRAINIAN_PYTHON\"; "
                   "D=$(\"$P\" -I -c \"import pathlib, tempfile; d = pathlib.Path(tempfile.mkdtemp(prefix='tmp.')); "
                   "(d / 'test_canary.py').write_text('def test_canary():\\n    assert 6 * 7 == 42\\n'); print(d)\") && "
                   "\"$P\" -I -m pytest -q -p no:cacheprovider -c /dev/null --rootdir=\"$D\" --confcutdir=\"$D\" "
                   "\"$D/test_canary.py\"", re.compile(r"^1 passed\b", re.M)),
    # The route a page check uses: a built page at both widths, in the sandboxed browser (page_browser).
    "browser": Check("lu_machinery.ops.page_browser",
                     "(D=$(mktemp -d); echo '<script>document.title=\"canary-\"+innerWidth</script>' > \"$D/index.html\"; "
                     "cd site && \"$LU_PYTHON\" -I -m lu_machinery.ops.page_browser --directory \"$D\" -- "
                     "node -e \"const {{chromium}}=require('playwright');(async()=>{{"
                     "const b=await chromium.connectOverCDP(process.env.LU_PAGE_BROWSER_CDP),seen=[];"
                     "for(const width of [390,1440]){{const p=await b.newPage({{viewport:{{width,height:900}}}});"
                     "await p.goto(process.env.LU_PAGE_BROWSER_URL);seen.push(await p.title())}}"
                     "console.log(seen.join(' '));await b.close()"
                     "}})().catch(e=>{{console.error(String(e).slice(0,300));process.exit(1)}})\")",
                     re.compile(r"\bcanary-390 canary-1440\b")),
    "push": Check("git push --dry-run", "git push --dry-run origin HEAD:refs/heads/{branch}", re.compile(r"")),
    "fleet": Check("lu_machinery.fleet_comms", "\"$LU_PYTHON\" -I -m lu_machinery.fleet_comms deliveries receive "
                   "--recipient {task_id} --worker-id {task_id}", re.compile(r'"delivery"\s*:')),
}
SOURCES = "sources"
# An English question: a helper-only model's brief may hold no Cyrillic, and the answer is not in the question.
SOURCES_TOOL, SOURCES_QUERY, SOURCES_WORD = "translate_en_uk", "book", "книга"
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
    task_family: str | None = None  # what a helper-only model must declare; the dispatcher refuses it otherwise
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
    optional = {"effort", "pr", "task_family"} if measured else set()
    if not isinstance(raw, dict) or not required <= set(raw) <= required | optional:
        raise ReadinessError("seat keys")
    if not isinstance(raw["id"], str) or not _TOKEN.fullmatch(raw["id"]):
        raise ReadinessError("seat id")
    tools = raw["tools"]
    if not isinstance(tools, list) or not tools or not all(tool in TOOLS for tool in tools) or len(set(tools)) != len(tools):
        raise ReadinessError("tools")
    if not all(isinstance(raw[key], str) and raw[key] for key in required - {"tools"}):
        raise ReadinessError("seat text fields")
    if "pr" in raw and not isinstance(raw["pr"], bool):
        raise ReadinessError("pr")
    if any(key in raw and not isinstance(raw[key], str) for key in ("effort", "task_family")):
        raise ReadinessError("effort or task_family")
    if not measured and raw["reason"] not in DECLARED_REASONS:
        raise ReadinessError("reason")
    return Seat(**{**raw, "tools": tuple(tools)})


def load_config(path: Path | None = None) -> Config:
    return parse_config(config_layer.load_config("tool_readiness.yaml", base_path=path).data)


def parse_config(raw: object) -> Config:
    """Validate both the settings inspector's input and the canary runner's dispatch plan."""
    if not isinstance(raw, dict) or raw.get("schema") != CONFIG_SCHEMA:
        raise ReadinessError("schema")
    if raw.keys() - {"schema", "repo", "owner", "hard_timeout_s", "seats", "unmeasured"}:
        raise ReadinessError("unknown keys")
    if not isinstance(raw.get("seats"), list) or not isinstance(raw.get("unmeasured", []), list):
        raise ReadinessError("seat lists")
    seats = tuple(_seat(item, measured=True) for item in raw["seats"])
    unmeasured = tuple(_seat(item, measured=False) for item in raw.get("unmeasured", []))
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
            steps.append(f'Call the Sources MCP tool {SOURCES_TOOL} with the query "{SOURCES_QUERY}".')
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
    # AGY can report a separate tool error even when the terminal state is DONE.
    reported_error: str = ""


def _reported_error(*errors: object) -> str:
    """Keep only a public category. An error message is never translation evidence."""
    category = ""
    for error in errors:
        if error is not None:
            category = "tool_error"
            message = error.get("message") if isinstance(error, Mapping) else error
            if isinstance(message, str) and "connection closed" in message.lower():
                return "connection_closed"
    return category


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
                           _text(item.get("result")), bool(item.get("error")), _reported_error(item.get("error")))
        elif isinstance(step, dict) and step.get("step_type") == "tool" and step.get("state") in {"DONE", "ERROR"}:
            raw_info = step.get("tool_info")
            info: Mapping[str, Any] = raw_info if isinstance(raw_info, dict) else {}
            raw_parameters = info.get("parameters")
            parameters: Mapping[str, Any] = raw_parameters if isinstance(raw_parameters, dict) else {}
            name = str(step.get("tool_name"))
            if name == "call_mcp_tool":
                name = f"mcp__{parameters.get('ServerName')}__{parameters.get('ToolName')}"
            yield Call(name, _command(parameters), _text(info.get("output")), step["state"] == "ERROR",
                       _reported_error(info.get("error"), step.get("error")))


def public_error(text: str, *, peer: str = "") -> str:
    """The lines that name a tool's error (else its last ones), short and fit for the public panel.

    It carries no secret, host path or OPSEC finding.
    """
    # Refusals can name the requested peer or a different candidate, in arbitrary positions.
    # Rebuild the public message from fixed reasons, never from a dispatcher's free-form detail.
    if "placement_" in text or (peer and peer in text):
        if full := _PEER_FULL.search(text):
            return f"dispatcher: placement_server_ineligible: <server>: {full[1]}"
        if "placement_sources_unavailable" in text:
            return "placement_sources_unavailable"
        return "placement refused"

    # Only LF ends a diagnostic. Other separators can be part of a filename.
    lines = [line.strip() for line in text.split("\n") if line.strip() and not _FRAME.match(line.strip())]
    shown = [line for line in lines if _ERROR_LINE.search(line)][:2] or lines[-3:]

    def clean(line: str) -> str:
        redacted = redact_text(line) or ""
        if "/" in line and redacted != line:
            # A secret can span the first slash. Neither cutting it short nor losing the root is safe.
            return "<path>"
        return _HOST_PATH.sub("<path>", redacted)

    cleaned = " | ".join(map(clean, shown))
    return "[withheld: the error text did not pass the privacy scan]" if scan_text(cleaned) else cleaned[:MAX_ERROR_CHARS]


def held(result: Mapping[str, Any]) -> bool:
    """Whether there was no start to give for this cell, so nothing is known about its tool."""
    return result["status"] == NOT_RUN and str(result["reason"]).startswith(HELD)


def _cell(status: str, reason: str | None = None, error: str = "", *, peer: str = "") -> dict[str, Any]:
    return {"status": status, "reason": reason, "error": public_error(error, peer=peer) or None}


def _sources_failure(call: Call) -> str:
    """Describe the last failed call without publishing any part of the tool response."""
    state = "ERROR" if call.error else "DONE"
    output = "present" if call.output.strip() else "missing"
    if call.reported_error == "connection_closed" or "connection closed" in call.output.lower():
        category = "connection_closed"
    elif call.reported_error or call.error:
        category = "tool_error"
    else:
        category = "unexpected_answer" if output == "present" else "missing_output"
    return f"state={state} category={category} output={output}"


# opsec.git_push.scan_push prints this before any findings. Only a complete summary can name the
# total (the number of hits is unrelated). Both counts are nonnegative machine-sized integers.
_SCAN_SUMMARY = re.compile(
    r"OPSEC: push scan: (0|[1-9][0-9]{0,18}) commit\(s\) scanned; public default-branch head "
    r"(present|absent here|unverified here|unavailable) \((?:0|[1-9][0-9]{0,18}) public repository call\(s\)\)\."
)


def _push_failure(calls: Sequence[Call]) -> str:
    """Keep the scanner's public facts, never commit labels or refusal text."""
    category = state = count = "unknown"
    if len(calls) == 1:
        output = calls[0].output
        if re.search(r"^OPSEC blocked:", output, re.M):
            category = "opsec_blocked"
        elif re.search(r"^(?:remote: )?Permission (?:denied\b|to use Bash .* has been denied\.)", output, re.I | re.M):
            category = "permission_denied"
        # Chained hooks can print the same summary twice.
        summaries = {line.rstrip("\r") for line in output.split("\n") if line.startswith("OPSEC: push scan:")}
        if len(summaries) == 1 and (summary := _SCAN_SUMMARY.fullmatch(summaries.pop())):
            count, state = summary.groups()
    return f"category={category} public_head={state.replace(' ', '_')} scanned={count}"


_GITHUB_ERRORS = frozenset({
    "github_rate_limited", "github_http_error", "github_graphql_error", "github_pr_not_found",
    "github_transport_unavailable", "github_invalid_command", "github_unsupported_command", "github_read_failed",
})


def _github_category(line: str) -> str:
    """Recognize the shared client's typed result or a native gh diagnostic."""
    if line.startswith("{"):
        def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            obj = dict(pairs)
            if len(obj) != len(pairs):
                raise ValueError("ambiguous GitHub result")
            return obj

        # github_client._result_process writes the same JSON to both streams without a newline.
        try:
            result, end = json_depth.raw_decode(line, max_depth=_JSON_MAX_DEPTH,
                                                decoder=json.JSONDecoder(object_pairs_hook=unique))
        except (ValueError, RecursionError):
            return "unknown"
        code = result.get("error")
        if line[end:].strip() in ("", line[:end]) and isinstance(code, str) and code in _GITHUB_ERRORS:
            return code
    elif line.startswith(("GraphQL: API rate limit ", "gh: API rate limit ", "HTTP 429:")):
        return "github_rate_limited"
    elif line.startswith("GraphQL: Could not resolve to a PullRequest"):
        return "github_pr_not_found"
    elif line.startswith("GraphQL: "):
        return "github_graphql_error"
    elif re.match(r"(?:gh: )?HTTP [45][0-9]{2}\b", line):
        return "github_http_error"
    elif line.startswith("error connecting to "):
        return "github_transport_unavailable"
    return "unknown"


def _github_failure(calls: Sequence[Call], nonce: str) -> str:
    marker = re.compile(rf"TR:{re.escape(nonce)}:github:[0-9]+$")
    lines = (line.strip() for call in calls for line in call.output.split("\n"))
    categories = {_github_category(marker.sub("", line)) for line in lines if line and not _FRAME.match(line)}
    return "category=" + (categories.pop() if len(categories) == 1 else "unknown")


def judge(tools: Sequence[str], calls: Sequence[Call], nonce: str, task_status: str) -> dict[str, dict[str, Any]]:
    """Each needed tool's result from the recorded calls. A finished task that never called a tool fails it."""
    results = {}
    for tool in tools:
        if tool == SOURCES:
            found = [call for call in calls if call.name == f"mcp__sources__{SOURCES_TOOL}"]
            good = any(not call.error and not call.reported_error and SOURCES_WORD in call.output for call in found)
        else:
            check, marker = CHECKS[tool], re.compile(rf"^TR:{re.escape(nonce)}:{tool}:(\d+)\s*$", re.M)
            found = [call for call in calls if check.command_has in call.command and marker.search(call.output)]
            good = any(marker.findall(call.output)[-1] == "0" and check.expect.search(call.output) for call in found)
            # A call the harness itself refused prints no marker. It is still the tool's own answer.
            found = found or [call for call in calls if check.command_has in call.command]
        if good:
            results[tool] = _cell(PASS)
        elif found:
            if tool == SOURCES:
                error = _sources_failure(found[-1])
            elif tool == "push":
                error = _push_failure(found)
            elif tool == "github":
                error = _github_failure(found, nonce)
            else:
                error = found[-1].output
            results[tool] = _cell(FAIL, "tool_failed", error)
        elif task_status in _FINISHED:
            results[tool] = _cell(FAIL, "tool_never_called")
        elif task_status == "rate_limited":
            results[tool] = _cell(NOT_RUN, f"{HELD}rate_limited")
        else:
            results[tool] = _cell(NOT_RUN, f"task_{task_status}" if _TOKEN.fullmatch(task_status) else "task_ended_early")
    return results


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
    runs: list[dict[str, Any]]  # durable append order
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
    return History(good, bad + len(rows) - len(good), lost or (bool(rows) and rows[-1] not in good))


def by_time(runs: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Runs ordered by ``finished_at`` (ties keep durable append order)."""
    return sorted(runs, key=lambda row: parse_time(row["finished_at"]) or datetime.min.replace(tzinfo=UTC))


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


def _event(name: str, key: tuple[str, str, str], result: Mapping[str, Any], snapshot: Mapping[str, Any]) -> dict[str, Any]:
    return {"event": name, "case_id": case_id(key), "signal_id": SIGNAL_ID, "owner": snapshot.get("owner"),
            "key": key, "reason": result.get("reason"), "error": result.get("error"), "occurred_at": snapshot["finished_at"]}


def _finish(snapshot: Mapping[str, Any]) -> datetime:
    return parse_time(snapshot["finished_at"]) or datetime.min.replace(tzinfo=UTC)


def _missed(result: Mapping[str, Any]) -> bool:
    reason = result.get("reason")
    return result.get("status") == NOT_RUN and not (isinstance(reason, str) and reason in DECLARED_REASONS)


def _unmeasured_close_reason(result: Mapping[str, Any] | None) -> str:
    """Why a legacy two-miss case closed without a pass. Never reads as a pass."""
    if result is None:
        return "no_longer_checked"
    reason = str(result.get("reason") or "not_measured")
    cause = reason.removeprefix(HELD) if reason.startswith(HELD) else reason
    return f"{NEVER_MEASURED}{cause}"


def replay(runs: Sequence[Mapping[str, Any]]) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """The cases open after the newest run, and each run's case events (``observed``, ``resolved``, ``unchecked``).

    Each append owns the transitions it reveals, so a delayed run cannot rewrite a published notice.
    Only a measured failure (``fail``) opens a case. It stays open across any number of unmeasured runs
    (``not_run``, including refused or deferred starts) until a newer ``pass`` or removal closes it.
    An unmeasured result outside ``DECLARED_REASONS`` opens no case; when it leaves a cell without a
    measurement for more than a day, the run gets one ``unchecked`` event for the cell.
    """
    cases: dict[str, dict[str, Any]] = {}
    events: dict[str, list[dict[str, Any]]] = {}
    ordered: list[tuple[datetime, Mapping[str, Any], dict[tuple[str, str, str], dict[str, Any]]]] = []
    seen: set[tuple[str, str, str]] = set()
    # Latest decisive state per cell: (FAIL | PASS | None-for-absent, snapshot, result).
    state: dict[tuple[str, str, str], tuple[str | None, Mapping[str, Any], dict[str, Any]]] = {}
    checked: dict[tuple[str, str, str], datetime] = {}  # when a cell was last measured, else first listed
    told: dict[tuple[str, str, str], datetime] = {}  # the finish time of the run that said a cell is unchecked

    for run in runs:
        changed = events.setdefault(run["run_id"], [])
        found, finished = results(run), _finish(run)
        newest = not ordered or finished >= ordered[-1][0]
        ordered.append((finished, run, found))
        if not newest:
            ordered.sort(key=lambda item: item[0])
        keys = dict.fromkeys((*found, *seen))
        seen.update(found)
        for key in keys:
            result = found.get(key)
            if result is None:
                if newest:
                    checked.pop(key, None)
                    told.pop(key, None)
            elif result["status"] != NOT_RUN:
                if newest or all(key in snap for snap_t, _snap_run, snap in ordered if snap_t > finished):
                    checked[key] = max(finished, checked.get(key, finished))
                    if finished >= told.get(key, finished):  # a late, older result does not end the time already told
                        told.pop(key, None)
            elif _missed(result):
                since = checked.setdefault(key, finished)
                if newest and key not in told and finished - since > UNCHECKED_AFTER and case_id(key) not in cases:
                    told[key] = finished
                    changed.append(_event("unchecked", key, result, run))

            if newest:
                if result is None:
                    state[key] = (None, run, {"reason": "no_longer_checked"})
                elif result["status"] != NOT_RUN:
                    state[key] = (result["status"], run, result)
                decisive = state.get(key)
            else:
                decisive = None
                for _snap_t, snapshot, snap_results in reversed(ordered):
                    cell_result = snap_results.get(key)
                    if cell_result is None:
                        decisive = (None, snapshot, {"reason": "no_longer_checked"})
                        break
                    if cell_result["status"] == PASS:
                        decisive = (PASS, snapshot, {})
                        break
                    if cell_result["status"] == FAIL:
                        decisive = (FAIL, snapshot, cell_result)
                        break
                if decisive is None:
                    state.pop(key, None)
                else:
                    state[key] = decisive

            case = case_id(key)
            if decisive is not None and decisive[0] == FAIL:
                if case not in cases:
                    cases[case] = _event("observed", key, decisive[2], decisive[1])
                    changed.append(cases[case])
            elif cases.pop(case, None):
                snap, why = (decisive[1], decisive[2]) if decisive is not None else (ordered[-1][1], {})
                changed.append(_event("resolved", key, why, snap))
    return cases, events


def _legacy_open_cases(runs: Sequence[Mapping[str, Any]]) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Cells left open by the pre-#3973 two-miss rule, so they can be closed once with their reason."""
    opened: dict[tuple[str, str, str], dict[str, Any]] = {}
    window: list[Mapping[str, Any]] = []
    seen: dict[tuple[str, str, str], list[tuple[Mapping[str, Any], dict[str, Any] | None]]] = {}
    for run in runs:
        found = results(run)
        for key in dict.fromkeys((*found, *seen)):
            result = found.get(key)
            history = seen.setdefault(key, [(row, None) for row in window])
            if result is not None and held(result):
                continue
            seen[key] = history = sorted([*history, (run, result)], key=lambda item: _finish(item[0]))[-2:]
            _snapshot, latest = history[-1]
            before = (history[0][1] or {}) if len(history) == 2 else {}
            if latest is None:
                opened.pop(key, None)
                continue
            after_failure = _missed(latest) and before.get("status") == FAIL
            if latest["status"] == FAIL or after_failure or (_missed(latest) and _missed(before)):
                opened.setdefault(key, latest)
            else:
                opened.pop(key, None)
        window = by_time([*window, run])[-2:]
    return opened


def legacy_closed_cases(
    runs: Sequence[Mapping[str, Any]],
    *,
    opened_in: Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Legacy two-miss cases that have no real failure, each as a ``resolved`` event with its reason."""
    if not runs:
        return []
    prior_runs = runs if opened_in is None else opened_in
    prior = _legacy_open_cases(prior_runs)
    if not prior:
        return []
    prior_real_failures = replay(prior_runs)[0]
    current_cases, _ = replay(runs)
    newest = by_time(runs)[-1]
    latest_results = results(newest)
    closed: list[dict[str, Any]] = []
    for key in prior:
        cid = case_id(key)
        if cid in current_cases or cid in prior_real_failures:
            continue
        latest = latest_results.get(key)
        if latest is not None and latest["status"] == PASS:
            why: dict[str, Any] = {"reason": "passed", "error": None}
        else:
            why = {"reason": _unmeasured_close_reason(latest), "error": latest.get("error") if latest else None}
        closed.append(_event("resolved", key, why, newest))
    return closed


Notify = Callable[[str, str, str], bool]


_EVENT_WORDS = {"observed": "OPEN", "resolved": "CLEARED", "unchecked": "UNCHECKED for more than a day"}
_MAX_PLACES = 8  # not-a-parameter: keeps one cause to one readable line; the panel lists every cell


def _message(events: Sequence[Mapping[str, Any]]) -> str:
    """One line for each cause: what happened, to how many cells, why, and where."""
    causes: dict[tuple[str, str, str], list[Mapping[str, Any]]] = {}
    for row in events:
        reason = str(row["reason"] or "")
        # The same error names each canary's own task. Held and never-measured causes carry their code; text varies by model.
        error = ("" if reason.startswith((HELD, NEVER_MEASURED))
                 else re.sub(r"toolcheck-[\w-]+", "<task>", str(row.get("error") or "")))
        causes.setdefault((str(row["event"]), reason, error), []).append(row)
    lines = []
    for (event, reason, _error), rows in causes.items():
        places: dict[str, list[str]] = {}
        for row in rows:
            server, seat, tool = row["key"]
            places.setdefault(f"{seat} on {server}", []).append(tool)
        named = [f"{place} ({', '.join(tools)})" for place, tools in places.items()]
        where = "; ".join(named[:_MAX_PLACES]) + (f"; and {len(named) - _MAX_PLACES} more" if len(named) > _MAX_PLACES else "")
        why = ": ".join(part for part in (reason.removeprefix(HELD), str(rows[0].get("error") or "")) if part)
        lines.append(f"{_EVENT_WORDS[event]} {len(rows)} cell{'s' if len(rows) > 1 else ''}"
                     + (f", {why}" if why else "") + f". Where: {where}")
    return ("Tool readiness: changes in the daily check, one line for each cause.\n" + "\n".join(lines)
            + "\nDetails: GET /api/ops/v1/tool-readiness. Only a tool failure opens a case; it closes when the tool "
            "passes again or leaves the check. Not measured is never a pass.")


def record_run(batch_state: Path, run: Mapping[str, Any], *, notify: Notify) -> dict[str, list[str]]:
    """Append one run, then tell the owner about every stored run whose case changes were not delivered yet.

    Both the message and its key come from the stored run, so a repeat after a crash or a failed send is the same message.
    """
    with _locked(batch_state) as dir_fd:
        _append(dir_fd, RUNS_FILE, [run])
        all_runs = read_runs(batch_state).runs
        _cases, events = replay(all_runs)
        notices = _rows(batch_state, NOTICES_FILE, NOTICE_SCHEMA).runs
        told = {row["run_id"] for row in notices}
        legacy_told = {row["run_id"] for row in notices if row.get("policy") != CASE_POLICY}
        legacy_idx = max((idx for idx, row in enumerate(all_runs) if row["run_id"] in legacy_told), default=-1)
        legacy_runs = {row["run_id"] for row in all_runs[:legacy_idx + 1]} if legacy_idx >= 0 else set()
        blocked = False
        if legacy_told and LEGACY_CLOSE_NOTICE_ID not in told:
            closed = legacy_closed_cases(all_runs, opened_in=all_runs[:legacy_idx + 1]) if legacy_idx >= 0 else []
            if closed:
                if notify(str(closed[0]["owner"]), _message(closed), f"tool-readiness-{LEGACY_CLOSE_NOTICE_ID}"):
                    _append(dir_fd, NOTICES_FILE, [{"schema": NOTICE_SCHEMA, "event": "notified",
                                                    "run_id": LEGACY_CLOSE_NOTICE_ID, "policy": CASE_POLICY,
                                                    "occurred_at": _utc(datetime.now(UTC))}])
                else:
                    blocked = True
        for run_id, changed in events.items():
            if blocked:
                break
            if not changed or run_id in told or run_id in legacy_runs:
                continue
            if not notify(str(changed[0]["owner"]), _message(changed), f"tool-readiness-{run_id}"):
                break
            _append(dir_fd, NOTICES_FILE, [{"schema": NOTICE_SCHEMA, "event": "notified", "run_id": run_id,
                                            "policy": CASE_POLICY, "occurred_at": _utc(datetime.now(UTC))}])
    return {name: [row["case_id"] for row in events[run["run_id"]] if row["event"] == event]
            for name, event in (("opened", "observed"), ("resolved", "resolved"))}


# --- readers ---------------------------------------------------------------------------------------------------------


def panel_rows(runs: Sequence[Mapping[str, Any]], cases: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The newest run as role by server by tool, with each cell's change, last measurement and open case time."""
    if not runs:
        return []
    ordered = by_time(runs)
    change, rows = changes(ordered), []
    last_measured: dict[tuple[str, str, str], str] = {}
    for run in ordered:
        for key, result in results(run).items():
            if result["status"] != NOT_RUN:
                last_measured[key] = run["finished_at"]
    for cell in ordered[-1]["cells"]:
        for tool, result in cell["tools"].items():
            key = (cell["server"], cell["seat"], tool)
            rows.append({**{name: cell[name] for name in ("server", "seat", "role", "family", "mode")}, "tool": tool,
                         "status": result["status"], "reason": result["reason"], "error": result["error"],
                         "change": change[key], "case_open_since": cases.get(case_id(key), {}).get("occurred_at"),
                         "last_measured_at": last_measured.get(key)})
    return rows


def weekly(runs: Sequence[Mapping[str, Any]], cases: Mapping[str, Mapping[str, Any]], *, until: datetime) -> list[dict[str, Any]]:
    """The last seven days per server, role and tool: results counted over every run, and the newest one."""
    window = [run for run in by_time(runs) if until - timedelta(days=7) < (parse_time(run["finished_at"]) or until) <= until]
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
WINDOW_CLOSED = "window_closed"
UNSETTLED = "task_not_settled"  # the canary may still run, so nothing more is launched
# A PR with failed checks or a used-up review budget is refused. A reviewer then tries one more PR, so a single bad PR
# does not read as a seat that cannot be measured.
MAX_TARGETS = 2
MAX_LOOKS = 20  # not-a-parameter: reading one PR's checks takes seconds, and older PRs are seldom green
Command = Callable[[Sequence[str], float], CommandResult]


@dataclass(frozen=True)
class RunSettings:
    """Bounds of one daily run. Production uses the defaults; tests pass their own."""

    window_s: float = 4 * 3600.0  # no canary is launched later than this
    settle_margin_s: float = 600.0
    clock: Callable[[], float] = time.monotonic


def command_in(folder: Path) -> Command:
    """Runs commands in one checkout. The dispatcher's review gate finds the PR's repository from that folder."""
    return lambda argv, timeout: run_command(list(argv), cwd=folder, timeout_s=int(timeout))


@dataclass(frozen=True)
class PullRequest:
    number: int
    author: str  # the agent name its branch starts with


def _read_github(command: Command, timeout: float, *argv: str) -> Any:
    """The JSON answer of one ``gh`` read, or None when it failed. Raises ``ValueError`` on text that is no JSON."""
    found = command(["gh", *argv], timeout)
    return json_depth.loads(found.stdout, max_depth=8) if found.returncode == 0 else None


def is_green(slug: str, number: int, command: Command) -> bool | None:
    """Whether the PR is open and the newest run of every check passed. ``None`` when that cannot be read.

    No check yet, or a running one, is not green.

    Commit statuses are no check runs and do not count: the dispatcher still judges the PR itself.
    """
    try:
        pull = _read_github(command, 20.0, "pr", "view", str(number), "--repo", slug, "--json", "state,statusCheckRollup")
        newest = {(row.get("workflowName"), row["name"]): row["conclusion"]
                  for row in sorted(pull["statusCheckRollup"], key=lambda row: str(row.get("startedAt") or ""))
                  if row["__typename"] == "CheckRun"}
        return pull["state"] == "OPEN" and bool(newest) and set(newest.values()) <= {"SUCCESS", "NEUTRAL", "SKIPPED"}
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def targets_for(config: Config, seat: Seat, pulls: Sequence[PullRequest],
                green: Callable[[int], bool | None]) -> Iterator[tuple[int, str | None]]:
    """The PRs a canary may read, best first, each with the author model to pass beside it for a reviewer.

    A reviewer needs a PR by another family that the catalog admits it to review, and the dispatcher starts none on a
    red one. ``green`` is asked only until enough are found. The dispatcher compares families only, so that family's
    writer seat names the model. No review setting is passed, so the task is no review of record and charges no round.
    """
    if not seat.pr:
        return iter([(pull.number, None) for pull in pulls[:1]])
    from lu_machinery.review.reviewer_resolver import REVIEW_CANDIDATES

    seat_candidates = [c for c in REVIEW_CANDIDATES.values() if c.route == seat.agent and c.concrete_model == seat.model]

    def allowed_author(other: Seat) -> bool:
        if other.family == seat.family:
            return False
        if not seat_candidates:
            return True
        return any(
            ("code", other.family) not in c.excluded_profile_author_families
            and (not c.required_profile_author_families or ("code", other.family) in c.required_profile_author_families)
            for c in seat_candidates
        )

    authors = {other.agent: other.model for other in config.seats if other.role == "writer" and allowed_author(other)}
    fitting = [pull for pull in pulls if pull.author in authors][:MAX_LOOKS]
    return itertools.islice(((pull.number, authors[pull.author]) for pull in fitting if green(pull.number)), MAX_TARGETS)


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
            "--prompt-file", str(prompt), "--initiator", config.owner, "--hard-timeout", str(config.hard_timeout_s),
            "--no-queue"]  # a canary that starts after this run stopped waiting measures nothing
    if seat.effort:
        argv += ["--effort", seat.effort]
    if target[1]:
        argv += ["--pr", str(target[0]), "--review-author-model", target[1]]
    if seat.task_family:
        argv += ["--research-task-family", seat.task_family]
    if seat.mode == "workspace-write" or seat.task_family:
        argv += ["--owned-path", "LICENSE"]  # the canary changes nothing; a write or helper-only task must name some path
    return argv


def _log_calls(record: Mapping[str, Any]) -> list[Call]:
    data, _ = task_log_io.read_task_log_bytes(
        Path(str(record["log_paths"]["stdout"])),
        max_bytes=_MAX_LOG_BYTES,
        allow_truncate=True,
        not_before=task_log_io.run_not_before(record),
    )
    return list(tool_calls(jsonl_lines(data.decode("utf-8", errors="replace"))))


def _refusal(launched: CommandResult) -> str:
    """The refusal line; what comes before it is admission chatter."""
    return launched.stderr.strip().rsplit("\n", 1)[-1]


def _held_cause(text: str, code: int | None = None) -> str | None:
    """The dispatcher's code for a start it refused only for now, or ``None`` for a lasting refusal.

    Its codes and exit statuses decide. Wording only names the cause of a deferral that prints no code.
    """
    if known := _PEER_FULL.search(text) or _ACCOUNT_HELD.search(text):
        return known[1].replace(" ", "_")
    if code == _DISK_FULL:
        return "disk_full"
    if code == _DEFERRED:
        named = _DEFER_CAUSE.search(text)
        return next(filter(None, named.groups())).replace(" ", "_") if named else "start_deferred"
    return None


def _refused_before_start(read_record: Callable[[str], Mapping[str, Any]], task_id: str) -> Mapping[str, Any] | None:
    """The matching task record when it proves no worker or scope started; otherwise None."""
    try:
        record = read_record(task_id)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if (isinstance(record, Mapping) and record.get("task_id") == task_id
            and record.get("status") == "failed" and record.get("pid") is None
            and record.get("provider_pgid") is None and record.get("launch_mode") is None
            and isinstance(record.get("never_started_reason"), str) and bool(record.get("never_started_reason"))):
        return record
    return None


# Protected-branch substrings denied anywhere in a ``git push`` command by the product's Claude settings.
_PUSH_DENY_WORDS = ("main", "gh-pages", "production")


def _push_branch(run_id: str, label: str, seat_id: str, attempt: int = 0) -> str:
    """A dry-run branch name that never trips protected-branch push deny rules such as ``*main*``."""
    server = "primary" if label == "main" else label
    if any(word in server for word in _PUSH_DENY_WORDS):
        server = f"server-{hashlib.sha256(label.encode()).hexdigest()[:6]}"
    return f"{run_id}-{server}-{seat_id}" + (f"-{attempt + 1}" if attempt else "")


def run_seat(config: Config, seat: Seat, label: str, server: str, run_id: str, *, slug: str,
             pulls: Sequence[PullRequest] | None, command: Command, read_record: Callable[[str], Mapping[str, Any]],
             settings: RunSettings, launch_by: float = math.inf) -> dict[str, Any]:
    """Dispatch one canary, wait for it and judge every tool its role needs.

    ``launch_by`` is the clock time from which no canary starts.
    """
    nonce = secrets.token_hex(4)
    cell: dict[str, Any] = {"server": label, "seat": seat.id, "role": seat.role, "family": seat.family, "mode": seat.mode,
            "model": seat.model, "task_id": None}

    def unmeasured(reason: str, error: str = "") -> dict[str, Any]:
        peer = server if server != label else ""
        return {**cell, "tools": {tool: _cell(NOT_RUN, reason, error, peer=peer) for tool in seat.tools}}

    readable = pulls is not None

    def green(number: int) -> bool:
        nonlocal readable
        found = is_green(slug, number, command)
        readable = readable and found is not None
        return bool(found)

    result = None
    limit = config.hard_timeout_s + settings.settle_margin_s
    for attempt, target in enumerate(targets_for(config, seat, pulls or (), green)):
        task_id = cell["task_id"] = f"{run_id}-{label}-{seat.id}" + (f"-{attempt + 1}" if attempt else "")
        values = {"pr": str(target[0]), "slug": slug, "branch": _push_branch(run_id, label, seat.id, attempt),
                  "task_id": task_id}
        with tempfile.TemporaryDirectory(prefix="tool-readiness-") as folder:
            prompt = Path(folder) / "canary.md"
            prompt.write_text(brief(seat.tools, nonce, values), encoding="utf-8")
            argv = _launch_args(config, seat, server, task_id, prompt, target)
            # The dry run passes the same admission check and records nothing; a refused launch leaves a failed record.
            # Another task can still take the last slot in between. Then that one record stays.
            launched = command([*argv, "--dry-run"], 300.0)
            if not launched.returncode:
                if settings.clock() >= launch_by:
                    return result or unmeasured(WINDOW_CLOSED)
                launched = command(argv, 300.0)
                if launched.returncode == 1 and (refused := _refused_before_start(read_record, task_id)) is not None:
                    why = str(refused.get("error") or _refusal(launched))
                    if cause := _held_cause(why):
                        return unmeasured(HELD + cause, why)
                    result = unmeasured("launch_refused", why)
                    continue
                if launched.returncode not in {0, _REFUSED, _DEFERRED, _DISK_FULL}:
                    return unmeasured(UNSETTLED, _refusal(launched))
        if launched.returncode and (cause := _held_cause(_refusal(launched), launched.returncode)):
            return unmeasured(HELD + cause, _refusal(launched))
        if launched.returncode:
            why = _refusal(launched)
            result = unmeasured(HELD + _RED_PR if f"{_RED_PR}:" in why else "launch_refused", why)
            continue
        waited = command([sys.executable, "-I", "-m", "lu_machinery.dispatch", "wait", task_id, "--timeout", str(int(limit))], limit + 60)
        if waited.returncode not in {0, 1}:  # 0 done, 1 failed; anything else does not prove that the task ended
            return unmeasured(UNSETTLED)
        record: Mapping[str, Any] = {}
        try:
            record = read_record(task_id)
            if record.get("never_started_reason"):  # the worker asks again about the account just before the agent starts
                why = str(record.get("error") or "")
                if cause := _held_cause(why, _DEFERRED if record.get("status") == "rate_limited" else None):
                    return unmeasured(HELD + cause, why)
            return {**cell, "tools": judge(seat.tools, _log_calls(record), nonce, str(record.get("status")))}
        except (OSError, ValueError, KeyError, TypeError):
            # No log: usually the PR's checkout could not be set up, so the agent never started. The record says why.
            result = unmeasured("no_task_log", str(record.get("error") or ""))
    # Without a PR to read there was no start to give. A failed read can hide one, so it stays a miss.
    return result or unmeasured(f"{HELD}no_green_pull_request" if readable else "pull_requests_unreadable")


def run_check(config: Config, places: Mapping[str, str], *, slug: str, pulls: Sequence[PullRequest] | None,
              read_record: Callable[[str], Mapping[str, Any]], command: Command, only: Sequence[str] = (),
              settings: RunSettings | None = None) -> dict[str, Any]:
    """Every seat (or ``only`` these) on every server, one canary at a time.

    Real work comes first: a cell whose start is refused only for now is stored as ``not_checked:<cause>``, and the next
    daily run tries it again.
    """
    settings = settings or RunSettings()
    run_id = f"toolcheck-{datetime.now(UTC):%Y%m%d}-{secrets.token_hex(3)}"

    def unmeasured(label: str, seat: Seat, reason: str | None) -> dict[str, Any]:
        return {"server": label, "seat": seat.id, "role": seat.role, "family": seat.family, "mode": seat.mode,
                "model": seat.model or None, "task_id": None, "tools": {tool: _cell(NOT_RUN, reason) for tool in seat.tools}}

    started, deadline = datetime.now(UTC), settings.clock() + settings.window_s
    pending = [(label, seat) for label in places for seat in config.seats if not only or seat.id in only]
    found = {(label, seat.id): unmeasured(label, seat, WINDOW_CLOSED) for label, seat in pending}
    for label, seat in pending:
        if settings.clock() >= deadline:
            break
        cell = run_seat(config, seat, label, places[label], run_id, slug=slug, pulls=pulls, command=command,
                        read_record=read_record, settings=settings, launch_by=deadline)
        found[label, seat.id] = cell
        if any(result["reason"] == UNSETTLED for result in cell["tools"].values()):
            break
    cells = [*found.values(), *(unmeasured(label, seat, seat.reason) for label in places for seat in config.unmeasured if not only)]
    return {"schema": RUN_SCHEMA, "run_id": run_id, "owner": config.owner, "started_at": _utc(started), "finished_at": _utc(datetime.now(UTC)),
            "cells": cells}


def _publish(recipient: str, body: str, key: str) -> bool:
    import sqlite3

    from lu_machinery.fleet_comms.authority import open_authority_service

    try:
        with open_authority_service() as service:
            service.publish_message(sender="dispatcher", body=body, recipients=[recipient], idempotency_key=key,
                                    provenance={"Source": "tool-readiness", "Agent": "dispatcher", "Via": "fleet-comms"})
    except (ImportError, OSError, RuntimeError, ValueError, sqlite3.Error) as exc:  # whatever stopped the message, its case stays unnotified and is sent again
        print(f"tool readiness: the owner was not told ({type(exc).__name__}); the next run tries again", file=sys.stderr)
        return False
    return True


def open_pull_requests(slug: str, command: Command) -> list[PullRequest] | None:
    """The open, same-repository PRs that can be reviewed, newest first, or ``None`` when they cannot be read.

    An old branch with conflicts cannot be reviewed.
    """
    try:
        rows = _read_github(command, 60.0, "pr", "list", "--repo", slug, "--state", "open", "--limit", "50", "--json",
                            "number,isDraft,isCrossRepository,headRefName,mergeable")
        ready = [PullRequest(row["number"], row["headRefName"].split("/")[0]) for row in rows
                 if not row["isDraft"] and not row["isCrossRepository"] and row["mergeable"] != "CONFLICTING"]
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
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
            print(weekly_markdown(weekly(runs, replay(runs)[0], until=now), count, now), end="")
            return 0
    except (OSError, ReadinessError) as exc:
        print(f"tool readiness: {exc if isinstance(exc, ReadinessError) else type(exc).__name__}", file=sys.stderr)
        return 4
    from lu_machinery.dispatcher import store
    from lu_machinery.orchestration.fleet_repos import resolve_active_fleet_repo, resolve_fleet_repo

    try:
        config = load_config()
    except (OSError, config_layer.ConfigLayerError, ReadinessError):
        parser.error("invalid tool readiness configuration")
    places = servers()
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

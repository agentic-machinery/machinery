"""Render CTO report slots from current, authoritative reads."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from lu_machinery.agent_runtime.model_pause import _monitor_base
from lu_machinery.common import json_depth
from lu_machinery.dispatcher.store import ACTIVE, TERMINAL
from lu_machinery.lib.session_record import validate_session_id

_SLOT = re.compile(r"\{\{([^{}]*)\}\}|\{\{|\}\}")
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_NUMBER = re.compile(r"[1-9][0-9]{0,19}")
_NONCE = re.compile(r"[a-f0-9]{32}")
_SHA = re.compile(r"[a-f0-9]{40}")
_TRACKER_ID = re.compile(r"C-[0-9]{4,}")
_PR_SLOTS = {"pr_state": "state", "pr_id": "number", "pr_head": "headRefOid"}
_RUN_SLOTS = {"run_state", "run_id"}
_TASK_SLOTS = {"task_status": "status", "task_id": "task_id", "task_nonce": "run_nonce"}
_SLOT_NAMES = (
    _PR_SLOTS.keys()
    | _RUN_SLOTS
    | _TASK_SLOTS.keys()
    | {
        "utc",
        "pool_pace",
        "context",
        "session_id",
        "tracker_id",
    }
)
_RUN_STATES = {"queued", "in_progress", "completed", "requested", "waiting", "pending"}
_RUN_CONCLUSIONS = {
    "action_required",
    "cancelled",
    "failure",
    "neutral",
    "skipped",
    "stale",
    "success",
    "timed_out",
    "startup_failure",
}
_POOL_PACE = {
    "lasts_to_reset": "lasts to reset",
    "on_pace": "on pace",
    "runs_out_before_reset": "runs out before reset",
    "runs_out_before_target": "runs out before target",
    "weekly_used_up": "weekly allowance used up",
    "session_used_up": "session allowance used up",
    "cto_reserve": "at the CTO reserve",
    "conserve": "conserving allowance",
    "behind_target": "behind target",
    "on_target": "on target",
    "spend_down": "spending down credits",
    "credit_used_up": "credits used up",
}
# Match the context status line's freshness bound. Unlike a recent file mtime,
# the usage event's timestamp identifies when the context actually was measured.
_CONTEXT_MAX_AGE_S = 300
_READ_TIMEOUT_S = 15
_CODEX_USAGE_QUERY = """
first(inputs) as $first | {session_id: (if $first.type == "session_meta" then $first.payload.id else null end)} |
reduce inputs as $event (.;
  if $event.type == "event_msg" and $event.payload.type == "token_count" and $event.payload.info != null then
    .sample = {at: $event.timestamp, used: $event.payload.info.last_token_usage.input_tokens,
               window: $event.payload.info.model_context_window}
  else . end)
""".strip()


@dataclass(frozen=True)
class ReadingEvidence:
    slot: str
    value: str
    command: str


@dataclass(frozen=True)
class RenderedDraft:
    body: str
    evidence: tuple[ReadingEvidence, ...]


@dataclass(frozen=True)
class RefusedDraft:
    reason: str
    slot: str | None = None
    command: str | None = None


class _Refusal(ValueError):
    """A reason code safe to relay without copying raw reader output."""


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise _Refusal("invalid_output")
    return data


def _object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _Refusal("missing_reading" if value is None else "invalid_output")
    return value


def _field[T](row: dict[str, Any], key: str, kind: type[T]) -> T:
    value = row.get(key)
    if value is None or value == "":
        raise _Refusal("missing_reading")
    if type(value) is not kind:
        raise _Refusal("invalid_output")
    return cast(T, value)


def _timestamp(value: str) -> float:
    try:
        date = datetime.fromisoformat(value)
        if date.tzinfo is not None:
            return date.timestamp()
    except ValueError, OverflowError:
        pass
    raise _Refusal("invalid_output")


def _freshness(at: float, max_age: float, *, future_slack: float = 0) -> float:
    now = time.time()
    if at > now + future_slack:
        raise _Refusal("invalid_output")
    if at < now - max_age:
        raise _Refusal("stale_reading")
    # The renderer rechecks this deadline after filling the entire draft.
    return at + max_age


def _number(row: dict[str, Any], key: str) -> float:
    value = row.get(key)
    if value is None:
        raise _Refusal("missing_reading")
    if type(value) not in (int, float):
        raise _Refusal("invalid_output")
    try:
        number = float(value)
    except OverflowError as exc:
        raise _Refusal("invalid_output") from exc
    if not math.isfinite(number):
        raise _Refusal("invalid_output")
    return number


def _read(command: list[str], *, json_output: bool = True) -> Any:
    try:
        # _choose_command supplies fixed readers and validated selectors. The
        # bound interpreter comes from the launcher and no shell is invoked.
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        result = subprocess.run(command, capture_output=True, encoding="utf-8", check=True, timeout=_READ_TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        raise _Refusal("reader_timeout") from exc
    except (OSError, subprocess.CalledProcessError) as exc:
        raise _Refusal("reader_failed") from exc
    except UnicodeError as exc:
        raise _Refusal("invalid_output") from exc
    if not result.stdout.strip():
        raise _Refusal("missing_reading")
    if not json_output:
        return result.stdout.strip()
    try:
        return _object(json_depth.loads(result.stdout, max_depth=128, object_pairs_hook=_unique_keys))
    except _Refusal:
        raise
    except (ValueError, RecursionError) as exc:
        raise _Refusal("invalid_output") from exc


def _choose_command(kind: str, args: list[str], codex_rollout: Path | None) -> list[str]:
    if kind == "utc" and not args:
        return ["date", "-u", "+%Y-%m-%dT%H:%M:%SZ"]
    if kind == "pool_pace" and len(args) == 1 and re.fullmatch(r"[a-z][a-z0-9:_-]{0,63}", args[0]):
        endpoint = f"{_monitor_base()}/api/state/routing-budget?include_subscriptions=false"
        return ["curl", "--disable", "-fsS", "--proto", "=http,https", "--max-filesize", "4194304", "--", endpoint]
    if (
        kind in _PR_SLOTS.keys() | _RUN_SLOTS
        and len(args) == 2
        and _REPO.fullmatch(args[0])
        and _NUMBER.fullmatch(args[1])
    ):
        resource, fields = (
            ("pr", "number,state,headRefOid") if kind in _PR_SLOTS else ("run", "databaseId,status,conclusion")
        )
        return ["gh", resource, "view", args[1], "--repo", args[0], "--json", fields]
    if kind in _TASK_SLOTS and len(args) == 2 and _ID.fullmatch(args[0]) and _NONCE.fullmatch(args[1]):
        return [*_python_reader("lu_machinery.dispatch"), "status", args[0], "--run-nonce", args[1]]
    if kind == "tracker_id" and len(args) == 1 and _TRACKER_ID.fullmatch(args[0]):
        return [*_python_reader("lu_machinery.control_plane.driver_tracker"), "show", args[0]]
    if kind in {"context", "session_id"} and len(args) == 1 and validate_session_id(args[0]):
        if codex_rollout is not None:
            return ["jq", "-cn", _CODEX_USAGE_QUERY, str(codex_rollout)]
        return [*_python_reader("lu_machinery.lib.session_record"), "get", "--session-id", args[0]]
    raise _Refusal("invalid_selector" if kind in _SLOT_NAMES else "unknown_slot")


def _python_reader(module: str) -> list[str]:
    interpreter = os.environ.get("LU_PYTHON", "")
    if not Path(interpreter).is_absolute() or not interpreter.isprintable():
        raise _Refusal("missing_interpreter_binding")
    return [interpreter, "-I", "-m", module]


def _context(row: dict[str, Any], codex: bool) -> tuple[str, float]:
    if codex:
        sample = _object(row.get("sample"))
        at = _timestamp(_field(sample, "at", str))
        used = _field(sample, "used", int)
        window = _field(sample, "window", int)
    else:
        if row.get("model_mismatch") is not False or row.get("window_mismatch") is not False:
            raise _Refusal("unknown_reading")
        at = _field(row, "observed_context_used_at_epoch", int)
        used = _field(row, "observed_context_used_tokens", int)
        window = _field(row, "actual_context_window_tokens", int)
    if not 0 < used <= window:
        raise _Refusal("unknown_reading")
    return f"{100 * used / window:.1f}%", _freshness(at, _CONTEXT_MAX_AGE_S, future_slack=60)


def _select(kind: str, args: list[str], row: Any, codex: bool) -> tuple[str, float | None]:
    if kind == "utc":
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", row):
            raise _Refusal("invalid_output")
        _freshness(_timestamp(row), _READ_TIMEOUT_S)
        return row, None
    if kind == "pool_pace":
        pool = _object(_object(row.get("pools")).get(args[0]))
        diagnostics = _object(row.get("diagnostics"))
        if _field(pool, "stale", bool) or _field(diagnostics, "stale", bool):
            raise _Refusal("stale_reading")
        status = _field(pool, "status", str)
        reason = _field(pool, "pace_reason", str)
        if status not in {"cool", "near_cap"} or reason not in _POOL_PACE:
            raise _Refusal("unknown_reading")
        # A drain plan can override the status even when the underlying meter
        # has no reading. Require its measured usage as well as a verdict.
        if not 0 <= _number(pool, "used_pct") <= 100:
            raise _Refusal("invalid_output")
        age, threshold = _number(diagnostics, "data_age_s"), _number(diagnostics, "stale_threshold_s")
        if age < 0 or threshold <= 0:
            raise _Refusal("invalid_output")
        at = _timestamp(_field(row, "generated_at", str))
        # The API ages the metering source separately from the response timestamp.
        return _POOL_PACE[reason], _freshness(at - age, threshold)
    if kind in _PR_SLOTS:
        number = _field(row, "number", int)
        if str(number) != args[1]:
            raise _Refusal("wrong_identity")
        field = _PR_SLOTS[kind]
        if field == "number":
            return str(number), None
        value = _field(row, field, str)
        if not (_SHA.fullmatch(value) if field == "headRefOid" else value in {"OPEN", "CLOSED", "MERGED"}):
            raise _Refusal("unknown_reading")
        return value, None
    if kind in _RUN_SLOTS:
        number = _field(row, "databaseId", int)
        if str(number) != args[1]:
            raise _Refusal("wrong_identity")
        if kind == "run_id":
            return str(number), None
        state = _field(row, "status", str)
        if state not in _RUN_STATES:
            raise _Refusal("unknown_reading")
        if state == "completed":
            conclusion = _field(row, "conclusion", str)
            if conclusion not in _RUN_CONCLUSIONS:
                raise _Refusal("unknown_reading")
            return f"completed ({conclusion.replace('_', ' ')})", None
        return state.replace("_", " "), None
    if kind in _TASK_SLOTS:
        if [_field(row, "task_id", str), _field(row, "run_nonce", str)] != args:
            raise _Refusal("wrong_identity")
        state = _field(row, "status", str)
        if state == "stale":
            raise _Refusal("stale_reading")
        if state not in ACTIVE and state not in TERMINAL:
            raise _Refusal("unknown_reading")
        return _field(row, _TASK_SLOTS[kind], str), None
    identity = _field(row, "id" if kind == "tracker_id" else "session_id", str)
    if identity != args[0]:
        raise _Refusal("wrong_identity")
    return _context(row, codex) if kind == "context" else (identity, None)


def render(template: str, *, codex_rollout: Path | None = None) -> RenderedDraft | RefusedDraft:
    """Expand named slots atomically. Evidence is separate from the owner's body."""
    if codex_rollout is not None and (not codex_rollout.is_absolute() or not codex_rollout.name.endswith(".jsonl")):
        return RefusedDraft("invalid_context_source")
    evidence: list[ReadingEvidence] = []
    deadlines: list[tuple[float, ReadingEvidence]] = []
    body: list[str] = []
    end = 0
    for match in _SLOT.finditer(template):
        slot = match[1]
        if not slot or not slot.strip() or "\n" in slot or "\r" in slot:
            return RefusedDraft("invalid_template")
        kind, *args = slot.split()
        command = None
        try:
            argv = _choose_command(kind, args, codex_rollout)
            command = shlex.join(argv)
            value, deadline = _select(kind, args, _read(argv, json_output=kind != "utc"), codex_rollout is not None)
        except _Refusal as exc:
            return RefusedDraft(str(exc), kind, command)
        reading = ReadingEvidence(slot.strip(), value, command)
        if deadline is not None:
            deadlines.append((deadline, reading))
        evidence.append(reading)
        body.extend((template[end : match.start()], value))
        end = match.end()
    if not evidence:
        return RefusedDraft("missing_slots")
    now = time.time()
    for deadline, reading in deadlines:
        if now > deadline:
            return RefusedDraft("stale_reading", reading.slot, reading.command)
    body.append(template[end:])
    return RenderedDraft("".join(body), tuple(evidence))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render live readings into a CTO draft from standard input.\nUse immediately before preparing an owner message or handoff.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Slots:\n"
            "  {{utc}}                               UTC time\n"
            "  {{pool_pace POOL}}                    Monitor subscription pool pace\n"
            "  {{pr_state OWNER/REPO NUMBER}}        GitHub PR state (also pr_id and pr_head)\n"
            "  {{run_state OWNER/REPO NUMBER}}       GitHub Actions state (also run_id)\n"
            "  {{task_status TASK NONCE}}            Dispatch status (also task_id and task_nonce)\n"
            "  {{context SESSION}}                   Session context used, as a percentage (also session_id)\n"
            "  {{tracker_id C-0001}}                 Driver-state item ID\n"
            "Example:\n"
            "  printf '%s\\n' 'Checked at {{utc}}.' | .venv/bin/python -I -m lu_machinery.control_plane.cto_report\n"
            "Outputs: one JSON object. Success has body and evidence. Refusal has a reason and no body.\n"
            "Exit codes: 0 rendered, 2 invalid CLI arguments, 3 refused.\n"
            "Related: CTO skill, references/recipes.md and references/handoff.md, issue #2767.\n"
            "Python readers use the launcher-bound LU_PYTHON."
        ),
    )
    parser.add_argument(
        "--codex-rollout", type=Path, help="Absolute JSONL path of this session's verified Codex rollout."
    )
    args = parser.parse_args(argv)
    try:
        result = render(sys.stdin.read(), codex_rollout=args.codex_rollout)
    except OSError, UnicodeError:
        result = RefusedDraft("invalid_template")
    rendered = isinstance(result, RenderedDraft)
    print(json.dumps({"status": "rendered" if rendered else "refused", **asdict(result)}))
    return 0 if rendered else 3


if __name__ == "__main__":
    raise SystemExit(main())

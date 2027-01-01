"""Pinned per-epic driver facts and a pointer to authoritative database state.

Long-running driver sessions lose their launch prompt when the harness
compacts context. This module keeps the epic binding in a small local pointer
that the harness re-reads on every model call. Goals, tasks, decisions and full
handoff notes live in the driver-state database, not in the pointer.

State file: ``<repo>/.claude/<epic>-epic/DRIVER-STATE.md`` (gitignored local
state, next to the epic's driver handoffs). The launcher exports
``LU_DRIVER_STATE_FILE`` for driver sessions; without it, nothing is injected.

Commands::

    .venv/bin/python -m scripts.driver_state whoami     # epic, seat, legacy summaries
    .venv/bin/python -m scripts.driver_state goals      # full pinned pointer
    .venv/bin/python -m scripts.driver_state path [--epic E]
    .venv/bin/python -m scripts.driver_state packet --epic E [--recipient SLOT]
    .venv/bin/python -m scripts.driver_state init --epic E [--force]
    .venv/bin/python -m scripts.driver_state agy-hook          # AGY PreInvocation hook
    .venv/bin/python -m scripts.driver_state agy-stop-hook     # AGY Stop hook
    .venv/bin/python -m scripts.driver_state agy-pretool-hook  # AGY PreToolUse(ask_question)
    .venv/bin/python -m scripts.driver_state claude-hook       # Claude Code SessionStart/UserPromptSubmit
    .venv/bin/python -m scripts.driver_state claude-stop-hook  # Claude Code Stop

The ``agy-hook`` command implements the AGY ``PreInvocation`` contract: it
reads the hook payload on stdin and prints ``{"injectSteps": [{"ephemeralMessage":
...}]}``. An ephemeral message is transient (not stored in the transcript), so
it is re-injected before every model call and survives any compaction. The
hook rejects an oversized rendered envelope visibly, without clipping goals.

``agy-stop-hook`` implements the AGY ``Stop`` contract. A driver must not end a
turn on a question or a plan, or with fewer of its own workers running than the
private ``LU_DRIVER_MIN_WORKERS`` target.
An absent or invalid target is unknown and cannot force a worker-count continuation.
When continuation is required, it returns
``{"decision": "continue", "reason": ...}`` and AGY re-enters the loop with the
reason as a system message. A turn whose final text starts with
``CTO-ESCALATION:`` (deletes, money, security, rule changes) may stop. A
per-conversation counter caps consecutive continuations under an exclusive lock.
Exhaustion and counter storage errors return ``decision: allow`` with a visible
gate failure and record their typed cause when storage permits.
``agy-pretool-hook`` denies the interactive
``ask_question`` tool for driver sessions: nobody answers it in a driver pane.

``claude-hook`` and ``claude-stop-hook`` are the Claude Code adapter. On
``SessionStart`` and ``UserPromptSubmit`` the pinned pointer is returned as
``hookSpecificOutput.additionalContext``.
``Stop`` applies the same policy, worker target and
continuation cap as ``agy-stop-hook`` and answers ``{"decision": "block",
"reason": ...}`` to keep the turn going; gate failures allow the stop with a
visible ``systemMessage``. In a turn the transcript shows a human prompt
started, a final question or plan is conversation, so only that check is
skipped; an unclassifiable turn keeps it. The Claude CTO seat also may not end a
turn, an escalation included, unless a ``seat-wait`` of this exact session is
waiting on the ``claude-cto`` inbox: queued mail starts no turn by itself
(#3091). Unknown wait state refuses like a missing wait. Only a handover, a
final message starting ``CTO-HANDOVER:``, ends a turn without one. This one
check also holds when the launcher's best-effort pointer seed left no state
file, and when the retry counter cannot be stored: the harness's own
``stop_hook_active`` flag then bounds it to one refusal per turn. Both act only
in the launcher's driver session:
the Claude project directory must be the checkout that owns the state file.
Uses the shared project interpreter and its installed CommonMark parser.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

from markdown_it import MarkdownIt

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lu_machinery.common import json_depth
from lu_machinery.common.epic_selector import validate_epic
from lu_machinery.common.jsonl import jsonl_lines
from lu_machinery.common.repo_root import (
    HOOK_BOOTSTRAP_DIAGNOSTIC,
    HOOK_BOOTSTRAP_REASON,
    MachineryConfigError,
    configure_native_hook_roots,
)
from lu_machinery.common.safe_unit_install import InstallError, open_unit_dir, read_unit, write_unit
from lu_machinery.common.task_store_paths import tasks_dir
from lu_machinery.orchestration.task_record_store import read_task_record

# Deepest JSON this module reads (json_depth): hook payloads and Claude Code transcript rows.
_JSON_MAX_DEPTH = 512

# The machinery package's import name, which is also the directory its files have in checkout
# paths: from this module's package, or from its unresolved location when run as a file.
_MACHINERY = Path(os.path.abspath(__file__)).parents[0].name
_DISPATCH = f"{_MACHINERY}/dispatch.py"

STATE_ENV = "LU_DRIVER_STATE_FILE"
STATE_NAME = "DRIVER-STATE.md"
MIN_WORKERS_ENV = "LU_DRIVER_MIN_WORKERS"
MAX_CONSECUTIVE_CONTINUES = 4
# Counter values need only a few digits. Bound storage reads, including lock
# and failure-record validation, to keep Stop hooks responsive on corrupt files.
MAX_COUNTER_BYTES = 4096
COUNTER_STORAGE_ERRORS = (OSError, ValueError, InstallError)
ESCALATION_MARKER = "CTO-ESCALATION:"
HANDOVER_MARKER = "CTO-HANDOVER:"
CTO_INBOX_RECIPIENT = "claude-cto"
_CLAUDE_SESSION_ID_RE = re.compile(r"[A-Za-z0-9._-]+")
CTO_EPIC = "epics"
CTO_STATE_LANE = "cto"
MANAGED_BEGIN = "<!-- BEGIN GENERATED: driver-state -->"
MANAGED_END = "<!-- END GENERATED: driver-state -->"
LIVE_WORKER_STATUSES = frozenset({"spawning", "running"})
# AGY reports a normal end of turn as NO_TOOL_CALL (docs also show model_stop).
SKIP_TERMINATION_REASONS = frozenset({"ERROR", "MAX_INVOCATIONS", "MAX_STEPS_EXCEEDED", "USER_CANCELED", "HALTED_STEP"})

POLICY_TITLE = "Standing decision policy"
_OVERRIDE_POLICY_LINE = (
    "- Never ask for an admission or gate override; the answer is always no. "
    "Use the clean path (fresh recorded branch, rebase, new commit)."
)
_WORKER_POLICY_LINE = (
    "- End each turn with free worker slots filled with ready work and a wake-up armed "
    f"(a background `{_DISPATCH} wait` or the `schedule` tool), never with a question."
)


def _escalation_policy_line(*, is_cto: bool) -> str:
    if is_cto:
        return (
            "- Ask the operator only about deleting data, spending money, security or secrets, "
            "rule changes, a true conflict between two operator rules, or to get a yes for work that was not ordered. "
            f"Start the final message with `{ESCALATION_MARKER}`."
        )
    return (
        "- Ask the CTO only about deleting data, spending money, security or secrets, "
        "rule changes, or a true conflict between two operator rules. "
        f"Post it through Fleet Comms and start the final message with `{ESCALATION_MARKER}`."
    )


def render_policy(*, is_cto: bool = False) -> str:
    """Render the standing decision policy for a lane driver or the CTO seat.

    The owner talks to the CTO seat, so it answers first and starts only ordered work (#4268). A lane driver decides alone.
    """
    if is_cto:
        return (
            f"## {POLICY_TITLE}\n"
            "- Answer the operator first. A question is not an order.\n"
            "- Ordered work, standing orders included, runs to its end without asking again; decide its details yourself. "
            "Work that was not ordered starts only after a yes.\n"
            "- One topic per message, in plain words. Say \"done\" only with proof.\n"
            f"{_OVERRIDE_POLICY_LINE}\n"
            f"{_escalation_policy_line(is_cto=True)}\n"
            "- End each turn with free worker slots filled with ordered work and a wait armed, as the `cto` skill says.\n"
        )
    return (
        f"## {POLICY_TITLE}\n"
        "- Decide reversible, rule-following choices yourself and execute them now. "
        "Pick the option that obeys the rules (cross-family review, then CI Gate, then merge queue) and do it.\n"
        f"{_OVERRIDE_POLICY_LINE}\n"
        "- When you list an action for yourself, do it in the same turn; never end a turn on a plan.\n"
        f"{_escalation_policy_line(is_cto=False)}\n"
        f"{_WORKER_POLICY_LINE}\n"
    )


POLICY = render_policy()
_CTO_SEAT = "cto (the launcher owns the epics lease)"
_DRIVER_SEAT = "driver (one per stream; the launcher owns the lease)"
# Keep the existing envelope limit after removing the retired posting protocol.
MAX_ENVELOPE_CHARS = 9_381

TEMPLATE = f"""{MANAGED_BEGIN}
# Driver state: {{epic}}

<!-- Pinned facts pointer. Re-injected by the harness hooks (AGY, Claude Code).
     Keep this file under 4 KiB. Do not update it when a goal lands. -->

## Epic
- Stream: {{epic}}
- Seat: {{seat}}

## Database authority
- First run `lu-driver-state render --lane {{state_lane}}`, then `lu-driver-state check --lane {{state_lane}}` on startup or doubt.
{{continuity}}
- Keep only pinned provider/stream facts and render instructions here; record mutable state in the database.

## Hard rules
- Never self-merge; landing order is cross-family review at the exact head, then CI Gate, then the merge queue.
- No secrets or deployment details in the public repo.

{{policy}}{MANAGED_END}"""


class ManagedBlockError(ValueError):
    """Malformed managed-block markers in a pinned driver-state pointer."""


def render_managed_block(*, epic: str | None, is_cto: bool, state_lane: str | None) -> str:
    """Render the single managed pointer block for the resolved seat identity."""
    lane_label = state_lane or "<lane>"
    epic_label = epic or lane_label
    seat = _CTO_SEAT if is_cto else _DRIVER_SEAT
    return TEMPLATE.format(
        epic=epic_label,
        seat=seat,
        continuity=(
            "- Read the newest `handoff_note` if present. Inventory all live and just-settled CTO tasks.\n"
            "- For a planned handover, write one short DB `handoff_note` with live task IDs and full run nonces. "
            "Stop local waits and run `lu-start-cto --restart` last. Do not arm another wake after that."
            if is_cto else
            "- Read the newest full-content DB `handoff_note` as authority for goals, tasks, decisions and handoff state.\n"
            "- For each handoff, write exactly one full-content DB `handoff_note` with rollover/lineage IDs, "
            "full live task IDs/run nonces, open order message IDs, PR heads and the next three actions. "
            "A temporary path or markdown content cannot substitute."
        ),
        state_lane=lane_label,
        policy=render_policy(is_cto=is_cto),
    )


def render_template(epic: str) -> str:
    """Render the initial pinned pointer for ``epic`` with its seat's state lane and escalation target."""
    validate_epic(epic)
    is_cto = epic == CTO_EPIC
    state_lane = CTO_STATE_LANE if is_cto else epic
    return render_managed_block(epic=epic, is_cto=is_cto, state_lane=state_lane) + "\n"


def _epic_from_path(path: Path) -> str | None:
    """Extract a validated epic selector from the pointer path's anchored lexical parent directory.

    Returns ``None`` when the parent directory is not an ``<epic>-epic`` directory.
    Raises ``ValueError`` when an ``<epic>-epic`` directory carries an invalid selector.
    """
    try:
        parent = Path(os.path.abspath(path)).parent.name
    except OSError:
        return None
    if not parent.endswith("-epic"):
        return None
    epic = parent.removesuffix("-epic")
    validate_epic(epic)
    return epic


def _seat_context(path: Path) -> tuple[str | None, bool, str | None]:
    """Resolve ``(epic, is_cto, state_lane)`` from ``path`` first, then ``SESSION_EPIC``, then ``SESSION_SEAT``."""
    try:
        epic = _epic_from_path(path)
    except ValueError:
        return None, False, None
    if epic is not None:
        is_cto = epic == CTO_EPIC
        return epic, is_cto, (CTO_STATE_LANE if is_cto else epic)
    session_epic = os.environ.get("SESSION_EPIC", "").strip()
    if session_epic:
        try:
            validate_epic(session_epic)
        except ValueError:
            return None, False, None
        is_cto = session_epic == CTO_EPIC
        return session_epic, is_cto, (CTO_STATE_LANE if is_cto else session_epic)
    if os.environ.get("SESSION_SEAT", "").strip() == CTO_STATE_LANE:
        return CTO_EPIC, True, CTO_STATE_LANE
    return None, False, None


def _repo_root(start: Path | None = None) -> Path:
    start = start or Path.cwd()
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=start,
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout.strip()
        if out:
            return Path(out)
    except (OSError, subprocess.SubprocessError):
        pass
    return start


def state_path(epic: str | None = None, root: Path | None = None) -> Path | None:
    """Resolve the state file: explicit epic wins, then the launcher env."""
    if epic is not None:
        validate_epic(epic)
        return (root or _repo_root()) / ".claude" / f"{epic}-epic" / STATE_NAME
    env = os.environ.get(STATE_ENV, "").strip()
    if env:
        return Path(env)
    session_epic = os.environ.get("SESSION_EPIC", "").strip()
    if session_epic:
        validate_epic(session_epic)
        return (root or _repo_root()) / ".claude" / f"{session_epic}-epic" / STATE_NAME
    return None


def _state_root(path: Path) -> Path:
    # <root>/.claude/<epic>-epic/DRIVER-STATE.md -> <root>
    return path.resolve().parent.parent.parent


def _read_state(path: Path) -> str:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return handle.read()


def _section(text: str, title: str) -> list[str]:
    lines, inside = [], False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = line[3:].strip().lower().startswith(title.lower())
            continue
        if inside and line.strip():
            lines.append(line)
    return lines


def _split_lines_keepends(text: str) -> list[str]:
    return [match.group(0) for match in re.finditer(r"[^\r\n]*(?:\r\n|\n|\r)|[^\r\n]+", text)]


def _apply_managed_block(text: str, block: str) -> str:
    """Emit ``block`` at top level with one ordered marker pair replaced wholesale, or prepended when unmarked.

    Text outside the markers (or the entire body of an unmarked pointer) is preserved verbatim
    without parsing, trimming, or line-ending translation.
    """
    lines = _split_lines_keepends(text)
    begins = [index for index, line in enumerate(lines) if line.rstrip("\r\n") == MANAGED_BEGIN]
    ends = [index for index, line in enumerate(lines) if line.rstrip("\r\n") == MANAGED_END]
    if not begins and not ends:
        return f"{block}\n\n{text}" if text else block
    if len(begins) != 1 or len(ends) != 1 or begins[0] >= ends[0]:
        raise ManagedBlockError(
            "DRIVER-GATE-FAILED: malformed managed driver-state markers; "
            "expected zero or one ordered BEGIN/END marker line pair."
        )
    start, end = begins[0], ends[0]
    before = "".join(lines[:start])
    after = "".join(lines[end + 1 :])
    end_line = lines[end]
    end_nl = end_line[len(end_line.rstrip("\r\n")) :]
    if not before:
        return block + end_nl + after
    return f"{block}\n\n{before}{after}"


def render_injection(text: str, path: Path) -> str:
    epic, is_cto, state_lane = _seat_context(path)
    block = render_managed_block(epic=epic, is_cto=is_cto, state_lane=state_lane)
    rendered = _apply_managed_block(text, block)
    lane = state_lane or "<lane>"
    message = (
        "PINNED DRIVER STATE (pinned facts only; re-injected every model call). "
        "The managed block below is authoritative for stream, seat, database lane, escalation, "
        "and standing decision policy; any retained pointer text outside the managed markers "
        "(including legacy unmarked pointer text) is non-authoritative reference only and never "
        "overrides the managed block. "
        "Task state, goals, decisions and handoffs live in the driver-state database: "
        f"run `lu-driver-state render --lane {lane}` and `lu-driver-state check --lane {lane}` "
        "first and record every goal, decision and handoff there "
        "(`lu-driver-state add|note|status`), never in this file. Full file: "
        f"{path.name} under .claude/.\n\n" + rendered
    )
    if len(message) > MAX_ENVELOPE_CHARS:
        raise ValueError(
            "DRIVER-GATE-FAILED: complete driver-state envelope exceeds the allowed size; no goals injected."
        )
    return message


def codex_cto_pinned_facts(workspace: Path) -> str:
    """Render the existing CTO pointer through the same bounded policy envelope."""
    path = state_path(CTO_EPIC, workspace)
    if path is None:
        raise ValueError("cto-pinned-facts-missing")
    try:
        directory = open_unit_dir(path.parent)
        if directory is None:
            raise ValueError("cto-pinned-facts-missing")
        try:
            entry = read_unit(directory, path.name, max_bytes=4096)
            if entry is None:
                raise ValueError("cto-pinned-facts-missing")
            return render_injection(entry[0].decode(), path)
        finally:
            os.close(directory)
    except (InstallError, OSError) as exc:
        raise ValueError("cto-pinned-facts-unreadable") from exc


def _payload(stdin_text: str) -> dict:
    try:
        payload = json_depth.loads(stdin_text, max_depth=_JSON_MAX_DEPTH) if stdin_text.strip() else {}
    except (ValueError, RecursionError):
        # Malformed JSON, integer-digit limits and deep nesting are untrusted input, not driver errors.
        return {}
    return payload if isinstance(payload, dict) else {}


def _session_in(workspace: object, *, pointer_required: bool = True) -> Path | None:
    """State path when ``workspace`` is the launcher's driver checkout."""
    path = state_path() if os.environ.get(STATE_ENV, "").strip() else None
    if path is None or not os.environ.get("SESSION_HANDOFF_AGENT", "").strip():
        return None
    if pointer_required and not path.is_file():
        return None
    if not isinstance(workspace, str) or not workspace.strip():
        return None
    try:
        if Path(workspace).resolve() != _state_root(path):
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    return path


def _driver_session(payload: dict) -> Path | None:
    """State path when this AGY hook runs inside the launcher's driver session."""
    workspaces = payload.get("workspacePaths")
    if not isinstance(workspaces, list) or len(workspaces) != 1:
        return None
    return _session_in(workspaces[0])


def _claude_session(payload: dict, *, pointer_required: bool = True) -> Path | None:
    """State path when this Claude Code hook runs inside the launcher's driver session.

    The project directory is fixed for the session; workers in other checkouts
    inherit the launcher environment but have another project directory.
    """
    if os.getenv("SESSION_STREAM_HARNESS") == "claude-code":
        from lu_machinery.session_canary.claude_lane import candidate

        if not candidate():
            return None
        if payload.get("hook_event_name") == "SessionStart" and payload.get("source") not in {"startup", "resume", "clear"}:
            return None
    return _session_in(
        os.environ.get("CLAUDE_PROJECT_DIR", "").strip() or payload.get("cwd"), pointer_required=pointer_required
    )


def cmd_agy_hook(stdin_text: str) -> dict:
    payload = _payload(stdin_text)
    path = _driver_session(payload)
    if path is None:
        return {}
    text = _read_state(path)
    try:
        message = render_injection(text, path)
    except ManagedBlockError as exc:
        return _gate_failure(
            path, str(payload.get("conversationId") or ""), "invalid_managed_block", str(exc), hook="agy-hook"
        )
    except ValueError as exc:
        return _gate_failure(
            path, str(payload.get("conversationId") or ""), "state_envelope_oversized", str(exc), hook="agy-hook"
        )
    return {"injectSteps": [{"ephemeralMessage": message}]}


CLAUDE_INJECT_EVENTS = frozenset({"SessionStart", "UserPromptSubmit"})


def _claude_conversation(payload: dict) -> str:
    return "claude-" + str(payload.get("session_id") or "")


def cmd_claude_hook(stdin_text: str) -> dict:
    payload = _payload(stdin_text)
    event = payload.get("hook_event_name")
    if not isinstance(event, str) or event not in CLAUDE_INJECT_EVENTS:
        return {}
    # The compact hook supplies recovery instructions without replaying driver state.
    if event == "SessionStart" and payload.get("source") == "compact":
        return {}
    path = _claude_session(payload)
    if path is None:
        return {}
    try:
        message = render_injection(_read_state(path), path)
    except ManagedBlockError as exc:
        return _gate_failure(
            path, _claude_conversation(payload), "invalid_managed_block", str(exc), hook="claude-hook", event=event
        )
    except ValueError as exc:
        return _gate_failure(
            path, _claude_conversation(payload), "state_envelope_oversized", str(exc), hook="claude-hook", event=event
        )
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": message}}


_QUESTION_RE = re.compile(
    r"\b(should i|shall i|do you want|would you like|which (option|path) (do|would|should)|"
    r"please (confirm|choose|decide|advise)|awaiting (your|cto|operator)|let me know|"
    r"need(s)? (your|cto|operator) (decision|approval|input))",
    re.IGNORECASE,
)
_PLAN_RE = re.compile(
    r"\bi([’']ll| will)\s+(?:(?:now|next|then)\s+)?"
    r"(dispatch|rebase|start|run|open|fix|merge|enqueue|commit|push|implement|update|"
    r"check(?!\s+back\s+when\s+the\s+armed\s+wait\s+fires\b)|verify)\b",
    re.IGNORECASE | re.MULTILINE,
)
_PLAN_HEADING_RE = re.compile(r"^(?:#+\s*)?(next (steps?|actions?)|plan|pending actions?)(?:\s*:\s*(.*)|\s*)$", re.I)
_NO_PENDING_ACTION_RE = re.compile(r"^(?:none|nothing|complete|completed|done)\b(?:\s*[.!;—–-]|\s*$)", re.I)


def _message_prose(text: str) -> str:
    """Extract authored prose using CommonMark block and inline structure."""
    lines = []
    quote_depth = 0
    heading = False
    for token in MarkdownIt("commonmark").parse(text):
        if token.type == "blockquote_open":
            quote_depth += 1
        elif token.type == "blockquote_close":
            quote_depth -= 1
        elif token.type == "heading_open":
            heading = True
        elif token.type == "heading_close":
            heading = False
        elif token.type == "inline" and not quote_depth:
            prose = "".join(
                child.content if child.type == "text" else "\n" if child.type in {"softbreak", "hardbreak"} else " "
                for child in token.children or []
            )
            # Literal quoted questions in review prose are reported speech too.
            prose = re.sub(r'"[^"\n]*"|“[^”\n]*”|(?<!\w)\x27[^\x27\n]*\x27|‘[^’\n]*’', " ", prose)
            if prose.strip():
                lines.append(("# " if heading else "") + prose.strip())
    return "\n".join(lines)


def ends_on_question_or_plan(text: str) -> str | None:
    """Name why a final message must not end the turn, or None."""
    body = _message_prose(text).strip()
    if not body:
        return None
    tail = body[-1500:]
    last_line = body.splitlines()[-1].strip().rstrip("*_` ")
    if last_line.endswith("?"):
        return "your final message ends on a question"
    if _QUESTION_RE.search(tail):
        return "your final message asks for a decision"
    if _PLAN_RE.search(tail):
        return "your final message lists actions you have not done"
    lines = tail.splitlines()
    for i, line in enumerate(lines):
        match = _PLAN_HEADING_RE.match(line.strip())
        if match:
            actions = [(match[3] or "").strip(), *lines[i + 1 :]]
            actions = [action.strip() for action in actions if action.strip()]
            if actions and not _NO_PENDING_ACTION_RE.match(actions[0]):
                return "your final message lists actions you have not done"
    return None


def last_model_text(transcript_path: str | None) -> str:
    """Final text of the latest model response in an AGY transcript.jsonl."""
    if not transcript_path:
        return ""
    path = Path(os.path.expanduser(transcript_path))
    if not path.is_file():
        return ""
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        handle.seek(max(0, size - 512_000))
        chunk = handle.read().decode("utf-8", errors="replace")
    for line in reversed(jsonl_lines(chunk)):
        try:
            row = json_depth.loads(line, max_depth=_JSON_MAX_DEPTH)
        except json.JSONDecodeError:
            continue
        if row.get("source") == "MODEL" and row.get("type") == "PLANNER_RESPONSE":
            content = row.get("content")
            if isinstance(content, str) and content.strip():
                return content
            if not row.get("tool_calls"):
                return ""
    return ""


# A human-started turn can be long; scan this far back for its opening prompt, then enforce.
MAX_TRANSCRIPT_SCAN_BYTES = 64 * 1024 * 1024
_TRANSCRIPT_BLOCK_BYTES = 512 * 1024


def _reverse_jsonl_rows(path: Path):
    """Yield complete JSONL rows from the end of ``path``; an undecodable complete row raises ValueError."""
    with path.open("rb") as handle:
        position = handle.seek(0, os.SEEK_END)
        floor = max(0, position - MAX_TRANSCRIPT_SCAN_BYTES)
        pending = b""
        trailing = True  # the last line may still be being written
        while position > floor:
            size = min(_TRANSCRIPT_BLOCK_BYTES, position - floor)
            position -= size
            handle.seek(position)
            lines = (handle.read(size) + pending).split(b"\n")
            pending = lines.pop(0)
            for raw in reversed(lines):
                if trailing:
                    trailing = False
                    continue  # the text after the final newline is empty or still being written
                if raw.strip():
                    yield json_depth.loads(raw.decode("utf-8"), max_depth=_JSON_MAX_DEPTH)
        if position == 0 and pending.strip() and not trailing:
            yield json_depth.loads(pending.decode("utf-8"), max_depth=_JSON_MAX_DEPTH)


def claude_turn_started_by_human(transcript_path: object) -> bool:
    """True only when the Claude Code transcript shows the current turn began with a human prompt.

    The turn's opening row is the newest main-chain ``user`` row that is neither
    a tool result nor harness metadata (``isMeta``, such as Stop hook feedback).
    Claude Code marks it ``origin.kind`` and ``turnOrigin``; both must say
    human. Task notifications and other system-started turns, missing fields, an
    unreadable or undecodable transcript, or a turn start beyond the scan bound
    return False so the Stop policy keeps enforcing.
    """
    if not isinstance(transcript_path, str) or not transcript_path.strip():
        return False
    try:
        path = Path(os.path.expanduser(transcript_path))
        if not path.is_file():
            return False
        for row in _reverse_jsonl_rows(path):
            if not isinstance(row, dict):
                return False
            if row.get("type") != "user" or row.get("isSidechain") is True or row.get("isMeta") is True:
                continue
            message = row.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if (
                isinstance(content, list)
                and content
                and all(isinstance(block, dict) and block.get("type") == "tool_result" for block in content)
            ):
                continue
            origin = row.get("origin")
            return isinstance(origin, dict) and origin.get("kind") == "human" and row.get("turnOrigin") == "human"
    except (OSError, ValueError, RecursionError):
        return False
    return False


def minimum_workers() -> int | None:
    """Read the private worker target; absent or invalid configuration is unknown."""
    raw = os.environ.get(MIN_WORKERS_ENV, "").strip()
    if not raw.isascii() or not raw.isdecimal():
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def _fetch_monitor_task(task_id: str, *, run_nonce: str) -> dict | None:
    """Probe a legacy run through the shared Monitor client without changing it."""
    from lu_machinery.ai_agent_bridge.monitor_client import MonitorClient

    client = MonitorClient(os.environ.get("DELEGATE_MONITOR_API"), timeout_s=2)
    path = f"/api/delegate/tasks/{quote(task_id, safe='')}?run_nonce={quote(run_nonce, safe='')}"
    status, body, _ = client.get(path)
    return json_depth.loads(body, max_depth=_JSON_MAX_DEPTH) if status == 200 else None


def running_workers(initiator: str) -> int | None:
    """Count own live runs, reading both task schemas without settling records."""
    try:
        from lu_machinery.dispatcher.worker import _identity
        from lu_machinery.guardrails.delegate_ownership import TERMINAL_TASK_STATUSES
    except Exception:
        return None

    tasks = tasks_dir()
    if not initiator or not tasks.is_dir():
        return None
    count = 0
    deadline = time.monotonic() + 6
    for record in tasks.glob("*.json"):
        try:
            data = read_task_record(record)
            if data is None:
                continue
        except (OSError, ValueError, TypeError):
            return None
        if not isinstance(data, dict):
            return None
        if data.get("initiator") == initiator and data.get("status") in LIVE_WORKER_STATUSES:
            task_id, nonce = data.get("task_id"), data.get("run_nonce")
            if not isinstance(task_id, str) or not task_id or not isinstance(nonce, str) or not nonce:
                return None
            if time.monotonic() >= deadline:
                return None
            if data.get("schema_version") == 2:
                pid, expected = data.get("pid"), data.get("process_start")
                if type(pid) is not int or pid <= 0 or not isinstance(expected, str) or not expected:
                    return None
                actual = _identity(pid)
                count += actual == expected
                continue
            if data.get("schema_version", 1) != 1:
                return None
            try:
                live = _fetch_monitor_task(task_id, run_nonce=nonce)
            except Exception:
                return None
            task = live.get("task") if isinstance(live, dict) else None
            if (
                not isinstance(task, dict)
                or task.get("task_id") != task_id
                or task.get("run_nonce") != nonce
                or task.get("initiator") != initiator
            ):
                return None
            if task.get("status") not in LIVE_WORKER_STATUSES | TERMINAL_TASK_STATUSES | {"needs_finalize"}:
                return None
            if task.get("status") in LIVE_WORKER_STATUSES:
                if live.get("alive") is not True:
                    continue
                count += 1
    return count


@contextlib.contextmanager
def _counter_directory(directory: Path):
    directory_fd = open_unit_dir(directory, create=True, directory_mode=0o700)
    if directory_fd is None:
        raise ValueError("continuation counter directory vanished during creation")
    try:
        info = os.fstat(directory_fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PermissionError("continuation counter directory must be private and owned by the current user")
        yield directory_fd
    finally:
        os.close(directory_fd)


def _counter_path(state: Path, conversation_id: str) -> Path:
    directory = state.parent / "stop-counters"
    with _counter_directory(directory):
        pass
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", conversation_id or "unknown")[:80]
    return directory / f"stop-{safe}.count"


def _check_counter_parent(directory_fd: int, path: Path) -> None:
    with _counter_directory(path.parent) as current_fd:
        held, current = os.fstat(directory_fd), os.fstat(current_fd)
        if (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino):
            raise ValueError("continuation counter directory changed during operation")


def _write_counter_record(directory_fd: int, path: Path, content: bytes) -> None:
    _check_counter_parent(directory_fd, path)
    read_unit(directory_fd, path.name, max_bytes=MAX_COUNTER_BYTES)
    if path.suffix == ".count":
        read_unit(directory_fd, f"{path.name}.lock", max_bytes=MAX_COUNTER_BYTES)
    write_unit(directory_fd, path.name, content, mode=0o600)
    # A rename during the pinned write cannot redirect it, but can orphan it.
    # Report that storage failure instead of granting a continuation.
    _check_counter_parent(directory_fd, path)


@contextlib.contextmanager
def _counter_lock(path: Path):
    with _counter_directory(path.parent) as directory_fd:
        name = f"{path.name}.lock"
        read_unit(directory_fd, name, max_bytes=MAX_COUNTER_BYTES)
        lock_fd = os.open(
            name,
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
            0o600,
            dir_fd=directory_fd,
        )
        try:
            held = os.fstat(lock_fd)
            current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if not stat.S_ISREG(held.st_mode) or (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino):
                raise ValueError("continuation counter lock is not a stable regular file")
            os.fchmod(lock_fd, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino):
                raise ValueError("continuation counter lock changed during acquisition")
            yield directory_fd
        finally:
            os.close(lock_fd)


def _bump_counter(state: Path, conversation_id: str) -> int:
    path = _counter_path(state, conversation_id)
    with _counter_lock(path) as directory_fd:
        stored = read_unit(directory_fd, path.name, max_bytes=MAX_COUNTER_BYTES)
        try:
            previous = int(stored[0].decode("utf-8").strip()) if stored is not None else 0
        except ValueError:
            raise ValueError("invalid continuation counter") from None
        if previous < 0:
            raise ValueError("invalid continuation counter")
        value = previous + 1
        # Once exhausted, report the failure even if counter writes are broken.
        if value <= MAX_CONSECUTIVE_CONTINUES:
            _write_counter_record(directory_fd, path, str(value).encode("utf-8"))
        return value


def _reset_counter(state: Path, conversation_id: str) -> None:
    # Preserve existing resets on clean reports, leading CTO escalation, excluded
    # terminations, exhaustion and unexpected Stop errors. Attributed-progress
    # resets require an approved interface and are outside #10297's local C4 slice.
    path = _counter_path(state, conversation_id)
    with _counter_lock(path) as directory_fd:
        _write_counter_record(directory_fd, path, b"0")


def _gate_failure(
    state: Path, conversation: str, code: str, reason: str, *, hook: str = "agy-stop-hook", event: str = ""
) -> dict:
    """Persist a typed failure and return the hook's visible protocol result.

    Counter mutation belongs exclusively to Stop, never PreInvocation.
    """
    failure = {
        "schema": "driver-gate-failure.v1",
        "status": "failed",
        "code": code,
        "recorded_at": datetime.now(UTC).isoformat(),
        "reason": reason,
    }
    try:
        path = _counter_path(state, conversation).with_suffix(".failure.json")
        with _counter_directory(path.parent) as directory_fd:
            _write_counter_record(directory_fd, path, json.dumps(failure).encode("utf-8"))
    except COUNTER_STORAGE_ERRORS:
        # A storage fault must never turn a policy failure into a silent allow.
        print(json.dumps(failure), file=sys.stderr)
    if hook == "agy-hook":
        return {"injectSteps": [{"ephemeralMessage": reason}]}
    if hook == "claude-hook":
        return {"hookSpecificOutput": {"hookEventName": event or "UserPromptSubmit", "additionalContext": reason}}
    if hook == "claude-stop-hook":
        return {"systemMessage": reason}
    return {"decision": "allow" if hook == "agy-stop-hook" else "deny", "reason": reason}


def _context_refusal(hook: str) -> dict:
    """The native refusal of ``hook`` when its product or shared-state context cannot resolve.

    AGY PreInvocation injects a diagnostic, PreToolUse denies and Claude SessionStart/UserPromptSubmit stops. A Stop
    refusal keeps the turn going (AGY continue, Claude block) only in a driver session,
    the launcher's ``LU_DRIVER_STATE_FILE`` and ``SESSION_HANDOFF_AGENT`` pair; any
    other session ends the turn with the diagnostic, since a continuation nothing can
    satisfy re-enters Stop forever (#2191, contract in ``agent_runtime.agy_hook_config``).
    No counter or failure record is written, since no task state could be located.
    """
    driver = bool(os.environ.get(STATE_ENV)) and bool(os.environ.get("SESSION_HANDOFF_AGENT"))
    if hook == "agy-hook":
        return {"injectSteps": [{"ephemeralMessage": HOOK_BOOTSTRAP_REASON}]}
    if hook == "agy-stop-hook":
        return {"decision": "continue" if driver else "allow", "reason": HOOK_BOOTSTRAP_REASON}
    if hook == "claude-stop-hook":
        return {"decision": "block", "reason": HOOK_BOOTSTRAP_REASON} if driver else {"systemMessage": HOOK_BOOTSTRAP_REASON}
    if hook == "claude-hook":
        return {"continue": False, "stopReason": HOOK_BOOTSTRAP_REASON}
    return {"decision": "deny", "reason": HOOK_BOOTSTRAP_REASON}


def cmd_agy_stop_hook(stdin_text: str) -> dict:
    payload = _payload(stdin_text)
    path = _driver_session(payload)
    if path is None:
        return {"decision": "allow"}
    conversation = str(payload.get("conversationId") or "")
    reason = str(payload.get("terminationReason") or "").upper().removeprefix("EXECUTOR_TERMINATION_REASON_")
    if reason in SKIP_TERMINATION_REASONS:
        with contextlib.suppress(*COUNTER_STORAGE_ERRORS):
            _reset_counter(path, conversation)
        return {"decision": "allow"}  # errors, limits and user cancels are not policy decisions
    text = last_model_text(payload.get("transcriptPath"))
    verdict = _stop_policy(path, conversation, text, fully_idle=payload.get("fullyIdle") is True, hook="agy-stop-hook")
    if verdict is None:
        return {"decision": "allow"}
    if isinstance(verdict, str):
        return {"decision": "continue", "reason": verdict}
    return verdict


def cmd_claude_stop_hook(stdin_text: str) -> dict:
    payload = _payload(stdin_text)
    path = _claude_session(payload)
    wake_only = False
    if path is None:
        # The launcher seeds the pointer best effort. The CTO wake check needs only the session
        # binding, so it must not go silent with the file; the rest of the policy stays off.
        path = _claude_session(payload, pointer_required=False) if _claude_cto_seat() else None
        if path is None:
            return {}
        wake_only = True
    text = payload.get("last_assistant_message")
    text = text if isinstance(text, str) else ""
    verdict = _stop_policy(
        path,
        _claude_conversation(payload),
        text,
        fully_idle=False,
        hook="claude-stop-hook",
        # Questions and plans are normal conversation in a turn the operator started.
        allow_question_or_plan=claude_turn_started_by_human(payload.get("transcript_path")),
        wake_reason=None if _starts_with_marker(text, HANDOVER_MARKER) else _claude_cto_wake_reason(payload),
        wake_only=wake_only,
        first_stop=payload.get("stop_hook_active") is False,
    )
    if verdict is None:
        return {}
    if isinstance(verdict, str):
        return {"decision": "block", "reason": verdict}
    return verdict


def _starts_with_marker(text: str, marker: str) -> bool:
    return text.strip().startswith(marker) and _message_prose(text).startswith(marker)


def _claude_cto_seat() -> bool:
    return os.environ.get("SESSION_SEAT") == "cto" and os.environ.get("SESSION_STREAM_HARNESS") == "claude-code"


def _claude_cto_wake_reason(payload: dict) -> str | None:
    """Why the Claude CTO seat may not end this turn yet, or None when it may or this is another seat.

    Only a live ``seat-wait`` started with this session's consumer identity counts:
    a predecessor's surviving wait ends in a process that wakes nobody here.
    """
    if not _claude_cto_seat():
        return None
    session = payload.get("session_id")
    if not isinstance(session, str) or not _CLAUDE_SESSION_ID_RE.fullmatch(session):
        return "this session's identity is missing, so no inbox wake can be confirmed; do not end the turn"
    worker = f"{CTO_INBOX_RECIPIENT}-{session}"
    try:
        from lu_machinery.fleet_comms.seat_wait import seat_wait_armed

        armed = seat_wait_armed(recipient=CTO_INBOX_RECIPIENT, worker_id=worker)
    except (ImportError, OSError, RuntimeError, ValueError):
        armed = None  # unknown is refused below, never passed
    if armed is True:
        return None
    state = "no inbox wake is armed for this session" if armed is False else "the inbox wake state is unknown"
    return (
        f"{state}, and queued mail starts no turn by itself; start `LU_INBOX_WORKER={worker} "
        f'"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.fleet_comms seat-wait --recipient {CTO_INBOX_RECIPIENT} '
        "--watch-cto-tasks --timeout 2700` in the background, then end the turn "
        f"(only once a restart request was accepted or your HANDOFF-DONE is posted, start the final message "
        f"with `{HANDOVER_MARKER}` instead; after a refused restart you still own the inbox)"
    )


def _stop_policy(
    path: Path,
    conversation: str,
    text: str,
    *,
    fully_idle: bool,
    hook: str,
    allow_question_or_plan: bool = False,
    wake_reason: str | None = None,
    wake_only: bool = False,
    first_stop: bool = False,
) -> str | dict | None:
    """Shared Stop policy: None allows, a string is the continuation reason, a dict is a gate failure.

    ``wake_only`` judges nothing but ``wake_reason``, as an escalation does: a session whose pointer file is missing.
    ``first_stop`` is the harness's word that no Stop refusal started this continuation.
    """
    wake_only = wake_only or _starts_with_marker(text, ESCALATION_MARKER)
    if wake_only and wake_reason is None:
        with contextlib.suppress(*COUNTER_STORAGE_ERRORS):
            _reset_counter(path, conversation)
        return None
    _, is_cto, _ = _seat_context(path)
    reasons = [wake_reason] if wake_reason else []
    if not wake_only:
        seat = os.environ.get("SESSION_HANDOFF_AGENT", "").strip()
        minimum = minimum_workers()
        workers = running_workers(seat) if minimum is not None else None
        if minimum is not None and workers is None:
            reasons.append("live worker count is unknown; restore worker telemetry before stopping")
        elif workers is not None and workers < minimum:
            reasons.append("your running workers are below the privately configured target; dispatch ready work")
        why = None if allow_question_or_plan else ends_on_question_or_plan(text)
        if why:
            action = "go on with ordered work" if is_cto else "decide per the policy and execute it now"
            reasons.append(f"{why}; {action}")
    if not reasons and fully_idle:
        reasons.append(
            f"nothing is armed to wake you; start a background `{_DISPATCH} wait` or set a `schedule` timer, then end the turn"
        )
    if not reasons:
        with contextlib.suppress(*COUNTER_STORAGE_ERRORS):
            _reset_counter(path, conversation)
        return None
    try:
        if _bump_counter(path, conversation) > MAX_CONSECUTIVE_CONTINUES:
            with contextlib.suppress(*COUNTER_STORAGE_ERRORS):
                _reset_counter(path, conversation)
            return _gate_failure(
                path,
                conversation,
                "corrective_retry_budget_exhausted",
                "DRIVER-GATE-FAILED: corrective retry budget exhausted.",
                hook=hook,
            )
    except COUNTER_STORAGE_ERRORS:
        if wake_reason and first_stop:
            # The fault that lost the pointer may deny the counter too. The harness flag needs no
            # storage and still bounds the refusals to one per turn (#2191).
            return _continuation_reason(reasons, is_cto=is_cto)
        return _gate_failure(
            path,
            conversation,
            "continuation_counter_unavailable",
            "DRIVER-GATE-FAILED: continuation counter unavailable. " + _continuation_reason(reasons, is_cto=is_cto),
            hook=hook,
        )
    return _continuation_reason(reasons, is_cto=is_cto)


def _continuation_reason(reasons: list[str], *, is_cto: bool = False) -> str:
    escalation = (
        f"Ask the operator only about deletes, money, security or rule changes, or to get a yes for work that was not ordered, "
        f"with a final message starting `{ESCALATION_MARKER}`."
        if is_cto
        else f"Ask the CTO only about deletes, money, security or rule changes, via Fleet Comms, "
        f"with a final message starting `{ESCALATION_MARKER}`."
    )
    return "DRIVER-STATE standing decision policy: " + "; ".join(reasons) + ". " + escalation


def cmd_agy_pretool_hook(stdin_text: str) -> dict:
    payload = _payload(stdin_text)
    tool = (payload.get("toolCall") or {}).get("name")
    if tool != "ask_question":
        return {"decision": "allow"}
    path = _driver_session(payload)
    if path is None:
        return {"decision": "allow"}
    _, is_cto, _ = _seat_context(path)
    if is_cto:
        reason = (
            "Nobody answers a question dialog in the CTO seat. Go on with ordered work. For deletes, money, security or "
            "rule changes, or to get a yes for work that was not ordered, ask the operator "
            f"and start your final message with `{ESCALATION_MARKER}`."
        )
    else:
        reason = (
            "Driver sessions have no one at the prompt. Decide reversible, rule-following choices yourself and execute them. "
            "For deletes, money, security or rule changes, post to the CTO "
            f"via Fleet Comms and start your final message with `{ESCALATION_MARKER}`."
        )
    return {"decision": "deny", "reason": reason}


def cmd_whoami(path: Path | None) -> int:
    epic = os.environ.get("SESSION_EPIC", "") or "(unset)"
    seat = os.environ.get("SESSION_HANDOFF_AGENT", "") or "(unset)"
    print(f"epic: {epic}")
    print(f"seat: {seat}")
    if path is None:
        print("state: (no LU_DRIVER_STATE_FILE / SESSION_EPIC; not a driver session)")
        return 1
    print("state: (configured)")
    if not path.is_file():
        print("state file missing; create it with: init --epic <epic>")
        return 1
    text = path.read_text(encoding="utf-8")
    for title in ("Epic", "Next step"):
        body = _section(text, title)
        if body:
            print(f"{title.lower()}:")
            print("\n".join(body))
    goals = _section(text, "Current goals")
    if goals:
        print("goals:")
        print("\n".join(goals))
    return 0


def main(argv: list[str] | None = None) -> int:
    # Named as it was started: by its import name under ``-m``, else by its file.
    entry = f"-m {__spec__.name}" if __spec__ is not None else os.fspath(__file__)
    parser = argparse.ArgumentParser(
        prog="driver_state",
        description="Pinned per-epic driver state survives context compaction.\nUse in launcher-owned drivers; ordinary sessions receive no driver policy.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""Examples:
  .venv/bin/python {entry} whoami
  .venv/bin/python {entry} init --epic infra
  .venv/bin/python {entry} packet --epic infra
  .venv/bin/python {entry} agy-stop-hook < hook-payload.json
  .venv/bin/python {entry} claude-hook < hook-payload.json
Outputs: init writes private driver state; hooks emit JSON and private failure/counter records.
Exit codes: 0 success (hooks report failures in JSON); 1 invalid epic, missing state or refused overwrite.
Related: {_MACHINERY}/agy_hooks/driver_state_inject.sh; #10201, #10297.
""",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("whoami", help="Print epic, seat, goals and next step.")
    sub.add_parser("goals", help="Print the full pinned state file.")
    p_path = sub.add_parser("path", help="Print the state file path.")
    p_path.add_argument("--epic", help="Epic selector, for example infra (default: launcher environment).")
    p_init = sub.add_parser("init", help="Write a template state file for an epic.")
    p_init.add_argument("--epic", required=True, help="Epic selector to initialize, for example infra.")
    p_init.add_argument("--force", action="store_true", help="Overwrite an existing file (default: false).")
    p_packet = sub.add_parser("packet", help="Print one bounded orientation packet for a lane.")
    p_packet.add_argument("--epic", required=True, help="Lane selector, for example monitor.")
    p_packet.add_argument("--recipient", help="Fleet recipient whose unconsumed order ids to include.")
    sub.add_parser("agy-hook", help="AGY PreInvocation hook: stdin payload -> injectSteps JSON.")
    sub.add_parser("agy-stop-hook", help="AGY Stop hook: continue when the turn ends against policy.")
    sub.add_parser("agy-pretool-hook", help="AGY PreToolUse hook: deny ask_question for drivers.")
    sub.add_parser("claude-hook", help="Claude Code SessionStart/UserPromptSubmit hook: additionalContext JSON.")
    sub.add_parser("claude-stop-hook", help="Claude Code Stop hook: block when the turn ends against policy.")
    p_codex = sub.add_parser(
        "codex-cto-identity",
        help="Check the official Codex CTO hook identity from stdin.",
        description="Verify a native CTO hook payload against the current launcher lease. Only exit 0 permits work.",
        epilog=f"Example: .venv/bin/python {entry} codex-cto-identity PreToolUse < hook-payload.json\n"
        "Outputs: verified inbox worker on success. Exit codes: 0 verified, 75 Monitor temporarily unavailable, "
        "2 unverified. Related: codex_hook_entry.sh (#2737).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_codex.add_argument("event", choices=("SessionStart", "PreToolUse", "UserPromptSubmit"), help="Expected hook event.")
    p_codex.add_argument("--bind", action="store_true", help="Bind a validated startup event to its current lease.")
    args = parser.parse_args(argv)
    if args.cmd == "codex-cto-identity":
        from lu_machinery.session_supervisor import SupervisorError, codex_cto_hook_identity
        from lu_machinery.session_supervisor.remote import RemoteUnavailableError

        payload = sys.stdin.read(1_048_577)
        if len(payload) > 1_048_576:
            print("cto-codex-hook-payload-too-large", file=sys.stderr)
            return 2
        try:
            configure_native_hook_roots(Path.cwd())
            print(codex_cto_hook_identity(_payload(payload), args.event, bind=args.bind))
            return 0
        except SupervisorError as exc:
            if isinstance(exc.__cause__, RemoteUnavailableError):
                print("cto-codex-hook-monitor-unavailable", file=sys.stderr)
                return os.EX_TEMPFAIL
            print(str(exc), file=sys.stderr)
            return 2
        except (MachineryConfigError, OSError, ValueError):
            print("cto-codex-hook-host-context-unverified", file=sys.stderr)
            return 2
    if getattr(args, "epic", None) is not None:
        try:
            validate_epic(args.epic)
        except ValueError as exc:
            print(f"driver_state: {exc}", file=sys.stderr)
            return 1

    hooks = {
        "agy-hook": cmd_agy_hook,
        "agy-stop-hook": cmd_agy_stop_hook,
        "agy-pretool-hook": cmd_agy_pretool_hook,
        "claude-hook": cmd_claude_hook,
        "claude-stop-hook": cmd_claude_stop_hook,
    }
    if args.cmd in hooks:
        stdin_text = sys.stdin.read()
        # The direct hook boundary: missing roots come from the working directory by the
        # shared shell rule before any task state is read; invalid configured roots refuse.
        try:
            configure_native_hook_roots(Path.cwd())
        except (OSError, ValueError):
            sys.stderr.write(HOOK_BOOTSTRAP_DIAGNOSTIC + "\n")
            sys.stdout.write(json.dumps(_context_refusal(args.cmd)))
            return 0
        try:
            result = hooks[args.cmd](stdin_text)
        except MachineryConfigError:
            sys.stderr.write(HOOK_BOOTSTRAP_DIAGNOSTIC + "\n")
            result = _context_refusal(args.cmd)
        except Exception:  # keep the hook protocol valid and expose driver errors
            payload = _payload(stdin_text)
            claude = args.cmd.startswith("claude-")
            path = _claude_session(payload) if claude else _driver_session(payload)
            conversation = _claude_conversation(payload) if claude else str(payload.get("conversationId") or "")
            if path is not None:
                if args.cmd in {"agy-stop-hook", "claude-stop-hook"}:
                    with contextlib.suppress(*COUNTER_STORAGE_ERRORS):
                        _reset_counter(path, conversation)
                result = _gate_failure(
                    path,
                    conversation,
                    "hook_error",
                    "DRIVER-GATE-FAILED: driver-state hook error.",
                    hook=args.cmd,
                    event=str(payload.get("hook_event_name") or ""),
                )
            else:
                result = {} if args.cmd in {"agy-hook", "claude-hook", "claude-stop-hook"} else {"decision": "allow"}
        sys.stdout.write(json.dumps(result))
        return 0
    if args.cmd == "whoami":
        return cmd_whoami(state_path())
    if args.cmd == "goals":
        path = state_path()
        if path is None or not path.is_file():
            print("no pinned driver state (see: whoami)", file=sys.stderr)
            return 1
        sys.stdout.write(path.read_text(encoding="utf-8"))
        return 0
    if args.cmd == "path":
        path = state_path(args.epic)
        if path is None:
            print("no epic: pass --epic or run inside a driver session", file=sys.stderr)
            return 1
        print(path)
        return 0
    if args.cmd == "packet":
        from lu_machinery.orientation_packet import render_packet

        sys.stdout.write(render_packet(args.epic, recipient=getattr(args, "recipient", None)))
        return 0
    if args.cmd == "init":
        path = state_path(args.epic)
        assert path is not None
        if path.exists() and not args.force:
            print(f"exists: {path} (use --force to overwrite)", file=sys.stderr)
            return 1
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_text(render_template(args.epic), encoding="utf-8")
        print(path)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

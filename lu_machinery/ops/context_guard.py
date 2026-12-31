"""Hand driver lanes to a fresh session before their context grows too large (#10814).

Runs every 5 minutes from ``learn-ukrainian-context-guard.timer``. Lanes come from
``scripts/config/driver_lanes.json`` and are resolved by tmux session name.
Per lane (state in ``$XDG_STATE_HOME/learn-ukrainian/context-guard/``):

watch
    Claude lanes: the status line ``ctx: …K/…K (N%)`` reaches
    ``claude_handoff_pct``. Codex lanes: the session compacted
    ``codex_max_compactions`` times, counted from top-level ``compacted`` events
    in the rollout held open by that pane's agent process. An unidentifiable or
    unreadable rollout is logged as unknown and sends no handoff. At a known
    threshold the guard types ``HANDOFF NOW`` (and posts it to Fleet Comms) and enters ``handoff``. A
    lane that already printed or posted ``HANDOFF-DONE`` enters ``handoff``
    at once, done, so it does not idle until the next threshold.
handoff
    ``HANDOFF NOW`` is re-sent every ``handoff_renudge_seconds`` until
    ``HANDOFF-DONE`` arrives; once it has, and the pane is idle, the guard checks
    a Codex lane's handoff with the launcher's own anchor selector
    (:func:`lu_machinery.session_canary.handoff_select.check_handoff_anchors`) and only
    then types ``/exit`` (Claude) or ``/quit`` (Codex). Claude retries on the next
    tick; Codex retries every ``quit_retry_seconds``. After Claude's ``/exit``, it
    re-captures the pane for
    up to 10 seconds in the same tick and answers an exit dialog with
    "Exit and stop tasks". Both the digit and Enter require the same dialog,
    human and snapshot checks. After an interrupted answer, a new command
    waits for an empty prompt. A failing anchor check sends the
    lane back with the shortfall and repair instructions instead of exiting; the check
    is bounded and alerts ``claude-cto`` once per distinct failure. A check error or a missing handoff fails
    open, with one alert, so the anchor check can never wedge a lane. Once
    HANDOFF-DONE has been seen and the agent and its launcher have exited, the
    pane is respawned with the lane's launcher
    (fresh session; it reads its goal file). If the same idle Claude agent survives
    two exits after HANDOFF-DONE, the guard ends it first: it stops the agent's
    ``lu-driver`` systemd scope (read from the agent's cgroup), waits up to
    ``PREDECESSOR_EXIT_SECONDS`` until the scope is inactive, the agent process is
    gone and the launcher has exited, and only then respawns, so the successor's
    single-instance check never meets the predecessor (#12562). If the
    predecessor does not exit in time, or its scope cannot be identified, nothing is
    respawned and ``claude-cto`` is alerted once. The ordinary relaunch (the agent exited by
    itself or on ``/exit``) takes the same wait without the stop (#12569): the agent's scope is
    read and checkpointed with the agent's pid and start time while it is alive, before any
    ``/exit`` (none is typed when that fails), and the respawn waits until that scope is gone.
    A scope that was never recorded, or whose state cannot be read, holds the relaunch and
    alerts ``claude-cto`` after ``UNKNOWN_SCOPE_ALERT_SECONDS``; it never relaunches blind. A completed relaunch alerts
    ``claude-cto`` once with a redacted pane tail. Other stalled handoffs alert
    ``claude-cto`` once after ``handoff_alert_seconds``. After a respawn it
    watches the launcher; a non-zero launcher exit alerts once with the pane's
    stderr tail and is not relaunched in a loop. The one exception is the
    launcher's single-instance refusal (rc 3 with its "process is still running"
    text) while no predecessor process remains: that relaunch is retried once on
    the next tick, and a second refusal alerts as any other failure.

An open Claude question (a permission prompt or any other dialog with an "esc to cancel"
footer) stops a lane nobody watches. The guard alerts ``claude-cto`` on the first tick that
shows it, then hourly while it stays open. It types nothing into such a pane: a digit or
Enter would answer the question, and "Yes" is preselected for a command that auto mode
blocked. It looks again before each Enter. A handoff behind a question takes the forced
relaunch path instead, but only when Fleet holds its ``HANDOFF-DONE`` post: an open
question means an unfinished turn, so a pane line alone proves nothing.

A missing session is logged on every tick. For a lead lane (the CTO) it also
alerts ``claude-cto`` once it has been missing for 15 minutes, then hourly, with
what tmux reported; a socket file gone while tmux servers still run is named as
the recoverable case (SIGUSR1 to that server recreates it). The guard itself
never signals or starts anything for a missing session.

For the lead Claude lane (including when the CTO user service owns restarts),
the guard also tracks unread ``claude-cto`` Fleet Comms mail and idle pane
state under ``state[session]["inbox_wake"]`` (#3091 AC-02). The bordered input
check accepts either a plain top border or a top border carrying one short
session label (``────…──── cto ─``) directly above the empty prompt row and a
plain bottom border of the same uniform rule character and exact terminal width.
When ``claude-cto`` has unread mail while the lead Claude pane is idle (not in a
tmux mode and with input enabled) on two consecutive ticks, and no human is
active or pane synchronization enabled, the guard re-checks the pane snapshot,
idle state, human activity, and tmux input flags before typing one ``INBOX WAKE``
line, and re-checks human activity, pane/agent ownership, the exact typed draft,
and tmux input flags again before pressing Enter, at most once per 15 minutes.
Unreadable mail or tmux telemetry fails closed without typing, and no handoff,
exit or respawn is triggered by this path. When a Claude seat is idle by its
transcript record (last turn finished), has waiting mail for 15 minutes and its
window layout cannot be read, the guard reports that finished turn once: by
standalone owner email for ``cto`` (which cannot read Fleet mail while unwoken)
and by ``CTO-ALERT`` for other Claude lanes. An unknown reading never starts
and never ends a case; a new finished turn starts a new case.

The same path wakes the seat for work that arrives without mail (#3179): settled
CTO tasks that ``seat-wait`` has not reported yet, or fewer live CTO tasks than
the seat's own ``LU_DRIVER_MIN_WORKERS``. These need about 15 minutes of idle
time and must wait on two consecutive ticks, because a healthy ``seat-wait``
wakes the seat for fresh work itself. Every wake shares the one 15-minute limit. An active ``cto`` lane pause
stops them all. The shared ``lu-cto-watch.timer`` runs ``tick --lane cto`` every 5 minutes.

``HANDOFF-DONE`` counts only as a standalone response line, never as the echo
of the guard's own prompt. ``ctx_pct`` is logged on every tick in both phases.
No input is typed while a human typed into that tmux session within
``human_active_seconds``. Keep-alive tools skip lanes listed by the
``handoff-sessions`` subcommand.

Unknown never acts. Pane or process telemetry that fails, times out or does not
parse makes the tick log and retry; it never types, exits or respawns.
Unreadable client telemetry counts as a human present. Each tick reads the pane
pid, the process table once, and the pane pid again; a pane replaced in between,
or a pane pid absent from the table, is unknown. The pane's shell and its agent
are each identified by pid and start time from that one table; a different pane
or agent in a lane in ``handoff`` (for example a human relaunch) is a new
session, so the lane returns to ``watch`` with fresh timers before any further
input. Right before ``respawn-pane -k`` and before typing ``1`` at the exit
dialog or ``/exit``/``/quit``, the guard takes a fresh snapshot and acts only if
it equals the tick's. Residual (owner: Infra): tmux has no compare-and-swap, so a
pane or agent replaced after that re-check and before the tmux call itself
(about one second while text is typed) is not detected.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import time
import unicodedata
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import MachineryConfigError, state_root
from lu_machinery.driver_state import MIN_WORKERS_ENV
from lu_machinery.lib.context_profiles import CONFIG_PATH as CONTEXT_PROFILES_PATH
from lu_machinery.lib.context_profiles import ContextProfileError, get_profile
from lu_machinery.lib.readonly_sqlite import open_readonly
from lu_machinery.lib.session_record import (
    SessionRecordError,
    parse_claude_compactions,
    read_record,
    validate_session_id,
    validate_transcript_path,
)
from lu_machinery.ops.driver_lanes import (
    EXIT_MARKER,
    RELAUNCH_ID_ENV,
    START_MARKER,
    Lane,
    LaneConfigError,
    Registry,
    default_local_config_path,
    launch_plan,
    load_local_config,
    load_registry,
)
from lu_machinery.secret_redactor import redact_text

# Deepest JSON this module reads (json_depth): Codex rollout records.
_JSON_MAX_DEPTH = 512
_WORKER_STATE_MAX_DEPTH = 8

# The machinery package's directory name, which is also its import name. Taken from this file's
# unresolved location, so a short import spelling does not change it.
_MACHINERY = Path(os.path.abspath(__file__)).parents[1].name

STATE_ENV = "LU_CONTEXT_GUARD_STATE_DIR"
CAPTURE_LINES = 80
AGENT_COMMANDS = {"claude": "claude", "codex": "codex"}
CLAUDE_PCT_RE = re.compile(r"ctx: ([0-9.]+)K/([0-9.]+)K \((\d+)%\)")
CODEX_PCT_RE = re.compile(r"Context (\d+)% used")
CLAUDE_BUSY_RE = re.compile(r"esc to interrupt|ing… \(")
# An idle Claude Code input prompt line (`>` or `❯`) and box border/divider rules (`─`/`━`/`═`).
# Alternation (rather than a non-ASCII character class) avoids Semgrep's parser issue.
CLAUDE_PROMPT_LINE_RE = re.compile(r"^\s*(?:>|❯)(.*)$")
CLAUDE_BORDERED_PROMPT_RE = re.compile(r"^\s*❯\s*$")
CLAUDE_BORDERED_DRAFT_RE = re.compile(r"^\s*❯(.*)$")
CLAUDE_RULE_LINE_RE = re.compile(r"^(?:─|━|═){10,}\s*$")
CLAUDE_DIVIDER_LINE_RE = re.compile(r"^\s*(?:─|━|═){3,}\s*$")
_CLAUDE_RULE_CHARS = frozenset(("─", "━", "═"))
_CLAUDE_TOP_LABEL_MAX_LEN = 64  # not-a-parameter: Claude Code session label display bound
_CLAUDE_TRANSCRIPT_TAIL_BYTES = 512 * 1024  # not-a-parameter: bounded tail read for JSONL turn-end inspection
_CLAUDE_TRANSCRIPT_META_TYPES = frozenset(
    ("file-history-snapshot", "last-prompt", "custom-title", "agent-name")
)
_CLAUDE_TRANSCRIPT_NEUTRAL_SYSTEM_SUBTYPES = frozenset(("stop_hook_summary", "informational", "local_command"))
_CLAUDE_TRANSCRIPT_ACTIVE_STOP_REASONS = frozenset(("tool_use", "pause_turn", "max_tokens"))
PANE_SAFE_SEND_FORMAT = "#{&&:#{==:#{pane_in_mode},0},#{&&:#{==:#{pane_synchronized},0},#{==:#{pane_input_off},0}}}"
# A response line, optionally behind the CLI's response bullet. The guard's own
# prompt quotes the token mid-sentence, so its echo never starts a line with it.
# Alternation, not a class of these marks: a class makes Semgrep's redos analyzer
# abort the file with a spanless syntax error, so the scan cannot see the module.
DONE_LINE_RE = re.compile(r"^\s*(?:(?:●|⏺|•|✦)\s*)?HANDOFF-DONE(?=\s|:|$)")
EXIT_DIALOG = ("Move to background and exit", "Exit and stop tasks")
# The fixed pane script prints this after the launcher exits (scripts/ops/driver_lanes.py).
LAUNCHER_EXIT_RE = re.compile(rf"{re.escape(EXIT_MARKER)}(-?\d+) id=([0-9a-f]{{32}})")
ANCHOR_MAX_SENDBACKS = 3
ANCHOR_SENDBACK_PREFIX = "ANCHOR CHECK"
RELAUNCH_SETTLE_SECONDS = 900
# The last lines of an open Claude question; the exit dialog is answered on its own path.
CLAUDE_QUESTION_RE = re.compile(r"\besc to cancel\s*$", re.IGNORECASE)
QUESTION_ALERT_LINES = 16  # not-a-parameter: the height of its permission prompt
# A forced relaunch waits this long for the predecessor's scope and agent to exit before it respawns.
PREDECESSOR_EXIT_SECONDS = 60
# An ordinary relaunch held because the predecessor's scope is unknown alerts claude-cto after this long.
UNKNOWN_SCOPE_ALERT_SECONDS = 600
# The agent's driver scope, from its cgroup path (``scripts/lib/driver_scope.sh`` verifies the same shape).
# The agent may sit in a sub-cgroup of the scope, so the unit is the component under ``lu-driver.slice``.
DRIVER_SCOPE_RE = re.compile(r"/lu\.slice/lu-driver\.slice/(lu-[A-Za-z0-9_.:-]+\.scope)(?:/|$)")
# ``systemctl is-active`` states: a scope in either set has a definite answer; anything else is unknown.
SCOPE_GONE_STATES = frozenset({"inactive", "failed"})
SCOPE_LIVE_STATES = frozenset({"active", "activating", "deactivating", "reloading", "refreshing", "maintenance"})
# A lane launcher's single-instance refusal: exit 3 and this line. rc 3 alone
# is not enough, since the repository launchers also exit 3 for interpreter and git-metadata failures.
SINGLE_INSTANCE_RC = 3
SINGLE_INSTANCE_REFUSAL_RE = re.compile(r"refused: .*process is still running")
RELAUNCH_TAIL_LINES = 6
ALERT_DETAIL_CHARS = 600
# Lane handoff copies and CTO alerts are both handled by ordinary inbox drains.
ALERT = "request"
HANDOFF_REQUEST = ALERT
# A lead lane (the CTO) whose session is missing alerts claude-cto after this long, then hourly.
LEAD_MISSING_ALERT_SECONDS = 900
LEAD_MISSING_REALERT_SECONDS = 3600
# Lead Claude inbox-wake backstop (#3091 AC-02): type one wake line after two consecutive idle ticks
# with unread mail for claude-cto, at most once per 15 minutes, recorded in guard state.
CTO_INBOX_RECIPIENT = "claude-cto"
INBOX_WAKE_TICKS = 2
INBOX_WAKE_COOLDOWN_SECONDS = 900
INBOX_WAKE_STALE_TICK_SECONDS = 900
INBOX_WAKE_PREFIX = "INBOX WAKE"
# Report an idle Claude seat whose window cannot be read once mail has waited 15 minutes.
UNREADABLE_WINDOW_ALERT_SECONDS = LEAD_MISSING_ALERT_SECONDS
# Work without mail wakes the seat after 15 minutes idle, less a minute for timer and start-up jitter:
# with 5-minute ticks a strict 15 would slip a late tick to 25 minutes (#3179).
WORK_WAKE_IDLE_SECONDS = 840
# tmux names its socket when it cannot reach a server: a stale socket file, or none at all.
# The whole line is the path (it may hold spaces); tmux appends strerror in parentheses to the second form.
TMUX_SOCKET_ERROR_RE = re.compile(r"^(?:no server running on (.+)|error connecting to (.+) \([^()]*\))$", re.MULTILINE)
TMUX_SERVER_PGREP = ["pgrep", "-a", "-x", "tmux: server"]
# lstart is five words (``Fri Oct 16 12:10:40 2026``) only in the C locale; comm stays last.
PS_ARGV = ["env", "LC_ALL=C", "ps", "-eo", "pid=,ppid=,lstart=,comm="]
LSTART_FORMAT = "%a %b %d %H:%M:%S %Y"


class TelemetryUnavailable(RuntimeError):
    """Pane or process telemetry failed, timed out, did not parse or was inconsistent: the state is unknown."""


@dataclass(frozen=True)
class SeatWork:
    """CTO tasks in the hot store: settled but not yet reported to the seat, and live. None is unknown."""

    settled: int | None = None
    live: int | None = None


@dataclass(frozen=True)
class ClaudeTranscriptTurn:
    """Observed main-chain turn state from a live Claude agent's transcript."""

    status: str  # "finished" | "active" | "unknown"
    turn_id: str | None = None


@dataclass(frozen=True)
class PaneSnapshot:
    """A pane and the processes under it, from one process-table read.

    ``pane`` is ``<pid>@<start time>`` of the pane's shell (``PANE_SCRIPT`` ends in
    ``exec bash``, so it outlives the launcher); ``agent`` is the same for the first
    process named after the lane's agent under that shell, or None; ``busy`` is true
    while anything runs under the shell.
    """

    pane: str
    agent: str | None
    busy: bool


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(microsecond=0)


def iso(moment: dt.datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def done_lines(text: str) -> int:
    """Count standalone HANDOFF-DONE response lines."""
    return sum(1 for line in text.splitlines() if DONE_LINE_RE.match(line))


@dataclass(frozen=True)
class ClaudeCompactionState:
    """Observed Claude compaction count and latest post-compaction base for one pane agent."""

    compaction_count: int | None
    last_compact_pre_tokens: int | None
    last_post_compact_base_tokens: int | None


def _dialog_lines(text: str) -> list[str]:
    """The end of a pane with an open Claude dialog, else nothing.

    Claude hides its prompt and status line behind a dialog, so the footer is the last filled line. A tall pane adds
    empty ones.
    """
    lines = [line for line in text.splitlines() if line.strip()][-8:]
    return lines if lines and CLAUDE_QUESTION_RE.search(lines[-1]) else []


def exit_dialog_open(text: str) -> bool:
    """Require the selected exit choice and its complete menu at the foot of the pane."""
    return [line.strip() for line in _dialog_lines(text)[-4:]] == [
        f"❯ 1. {EXIT_DIALOG[1]}",
        f"2. {EXIT_DIALOG[0]}",
        "3. Stay",
        "enter to confirm · esc to cancel",
    ]


def question_open(text: str) -> bool:
    """True when a Claude pane ends in an open question, other than the exit dialog the guard answers."""
    return bool(_dialog_lines(text)) and not exit_dialog_open(text)


def context_pct(kind: str, text: str) -> int | None:
    """Extract the live context percentage from pane text.

    For Claude, compute the percentage from ``usedK / budgetK`` rather than
    trusting the parenthesized ``used_percentage``, which native Claude Code
    can report relative to its ~400K auto-compact window on a 1M model.
    """
    if kind == "claude":
        found = CLAUDE_PCT_RE.findall(text)
        if not found:
            return None
        used_raw, budget_raw, _raw_pct = found[-1]
        try:
            used = float(used_raw)
            budget = float(budget_raw)
        except ValueError:
            return None
        if budget <= 0 or used < 0:
            return None
        return int(used * 100.0 / budget)
    found_codex = CODEX_PCT_RE.findall(text)
    return int(found_codex[-1]) if found_codex else None


def launcher_exit(text: str, occurrence: str | None) -> tuple[int | None, str]:
    """The watched launcher's exit status and its preceding output tail.

    Only a standalone exit marker with this occurrence's ID is evidence. The
    start marker bounds the tail so retained predecessor output is excluded.
    If it has scrolled out of the capture, the remaining lines are already newer.
    Watches saved before occurrence IDs were introduced cannot attribute exits.
    """
    lines = text.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        match = LAUNCHER_EXIT_RE.fullmatch(lines[index].strip())
        if match is None or match.group(2) != occurrence:
            continue
        start = max(0, index - RELAUNCH_TAIL_LINES)
        for boundary in range(index - 1, start - 1, -1):
            if lines[boundary].strip() == f"{START_MARKER}{occurrence}":
                start = boundary + 1
                break
        tail = " | ".join(line.strip() for line in lines[start:index] if line.strip())
        return int(match.group(1)), tail[-ALERT_DETAIL_CHARS:]
    return None, ""


Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def default_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)


@dataclass
class Tmux:
    """The tmux and process-table calls the guard and the relaunch need."""

    run: Runner = default_runner
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.time
    monotonic: Callable[[], float] = time.monotonic
    proc_root: Path = Path("/proc")

    def tmux(self, *args: str) -> subprocess.CompletedProcess[str]:
        return self.run(["tmux", *args])

    def has_session(self, session: str) -> tuple[bool, str]:
        """Whether ``session`` exists, and tmux's error text when it does not."""
        result = self.tmux("has-session", "-t", f"={session}")
        return result.returncode == 0, (result.stderr or "").strip()

    def session_exists(self, session: str) -> bool:
        return self.has_session(session)[0]

    def server_diagnosis(self, error: str) -> str:
        """Explain a failed ``has-session`` for an alert, without touching the server.

        The recoverable case is a socket file removed under a running server:
        attached clients keep working, new clients (this guard) cannot connect,
        and SIGUSR1 makes the server recreate its socket.
        """
        detail = f"tmux: {error[-ALERT_DETAIL_CHARS:] or '(no error text)'}"
        match = TMUX_SOCKET_ERROR_RE.search(error)
        socket = match and (match.group(1) or match.group(2))
        if not socket or os.path.lexists(socket):
            return detail
        try:
            servers = self.run(TMUX_SERVER_PGREP)
        except (subprocess.SubprocessError, OSError) as exc:
            return f"{detail}. The socket file {socket} is gone; tmux server processes unknown ({type(exc).__name__})."
        rows = [row[:160] for row in (servers.stdout or "").splitlines() if row.strip()]
        if servers.returncode not in (0, 1):  # pgrep: 1 is "no match", anything else failed
            return f"{detail}. The socket file {socket} is gone; tmux server processes unknown (pgrep rc={servers.returncode})."
        if not rows:
            return f"{detail}. The socket file {socket} is gone and no tmux server runs."
        return (
            f"{detail}. The socket file {socket} is gone while tmux server processes still run "
            f"({'; '.join(rows)}): attached clients keep working but no new client can reach the server. "
            "Recoverable: kill -USR1 <pid of the server that owned it> recreates the socket; it fails while a parent "
            f"directory of {socket} is missing, so restore those first (owner-only permissions). "
            "The guard sends no signal."
        )

    def _query(self, argv: list[str], what: str) -> str:
        """Run a telemetry command; any failure raises ``TelemetryUnavailable``."""
        try:
            result = self.run(argv)
        except (subprocess.SubprocessError, OSError) as exc:
            raise TelemetryUnavailable(f"{what}: {type(exc).__name__}") from exc
        if result.returncode != 0:
            raise TelemetryUnavailable(f"{what}: rc={result.returncode} {(result.stderr or '').strip()[-120:]}")
        return result.stdout or ""

    def capture(self, target: str) -> str:
        return self._query(
            ["tmux", "capture-pane", "-p", "-J", "-S", f"-{CAPTURE_LINES}", "-t", target], "capture-pane"
        )

    def service_pane(self, session: str) -> str | None:
        """Return the unique live CTO service pane ID inside ``session``, independent of focus.

        Matches the ``cto_service`` pane start command. Returns None when no live service pane
        exists, and raises ``TelemetryUnavailable`` when tmux is unreadable or ambiguous.
        """
        rows = self._query(
            [
                "tmux",
                "list-panes",
                "-a",
                "-f",
                f"#{{==:#{{session_name}},{session}}}",
                "-F",
                "#{pane_id}\t#{pane_dead}\t#{m:env -i *LU_CTO_INVOCATION=* bash --noprofile --norc -c * cto * * *,#{pane_start_command}}",
            ],
            "service pane",
        ).splitlines()
        matches: list[str] = []
        for row in rows:
            parts = row.split("\t")
            if (
                len(parts) != 3
                or not (parts[0].startswith("%") and parts[0][1:].isdigit())
                or parts[1] not in {"0", "1"}
                or parts[2] not in {"0", "1"}
            ):
                raise TelemetryUnavailable(f"service pane: unparseable row {row[:80]!r}")
            if parts[1] == "0" and parts[2] == "1":
                matches.append(parts[0])
        if len(matches) > 1:
            raise TelemetryUnavailable(f"service pane: ambiguous ({len(matches)} live service panes)")
        return matches[0] if matches else None

    def pane_pid(self, target: str) -> str:
        pid = self._query(["tmux", "display-message", "-p", "-t", target, "#{pane_pid}"], "pane pid").strip()
        if not pid.isdigit():
            raise TelemetryUnavailable(f"pane pid: unparseable {pid[:40]!r}")
        return pid

    def pane_input_flags(self, target: str) -> tuple[bool, bool, bool]:
        """Return ``(in_mode, synchronized, input_off)`` for ``target``; fail closed on unreadable output."""
        raw = self._query(
            [
                "tmux",
                "display-message",
                "-p",
                "-t",
                target,
                "#{pane_in_mode}\t#{pane_synchronized}\t#{pane_input_off}",
            ],
            "pane input flags",
        ).strip()
        parts = raw.split("\t")
        if (
            len(parts) != 3
            or not parts[0].isdigit()
            or parts[1] not in {"0", "1"}
            or parts[2] not in {"0", "1"}
        ):
            raise TelemetryUnavailable(f"pane input flags: unparseable {raw[:60]!r}")
        return int(parts[0]) != 0, parts[1] == "1", parts[2] == "1"

    def _process_table(self) -> tuple[dict[str, str], dict[str, list[tuple[str, str, str]]]]:
        """One read of the whole process table: pid -> start time, and parent pid -> [(pid, start time, comm)]."""
        rows = self._query(PS_ARGV, "process table").splitlines()
        if not rows:
            raise TelemetryUnavailable("process table: empty")
        starts: dict[str, str] = {}
        children: dict[str, list[tuple[str, str, str]]] = {}
        for row in rows:
            parts = row.split(None, 7)
            try:
                if len(parts) != 8 or not (parts[0].isdigit() and parts[1].isdigit()):
                    raise ValueError(row)
                start = dt.datetime.strptime(" ".join(parts[2:7]), LSTART_FORMAT).isoformat()
            except ValueError as exc:
                raise TelemetryUnavailable(f"process table: unparseable row {row[:80]!r}") from exc
            starts[parts[0]] = start
            children.setdefault(parts[1], []).append((parts[0], start, parts[7].strip()))
        return starts, children

    def snapshot(self, target: str, command: str) -> PaneSnapshot:
        """One consistent view of the pane: its pid, then the process table once, then its pid again.

        A pane replaced between the reads, or a pane pid missing from the table,
        raises ``TelemetryUnavailable``; it is never read as "nothing running".
        The agent and "anything running" both come from the one table.
        """
        pid = self.pane_pid(target)
        starts, children = self._process_table()
        again = self.pane_pid(target)
        if again != pid:
            raise TelemetryUnavailable(f"pane pid changed {pid} -> {again} while reading the process table")
        if pid not in starts:
            raise TelemetryUnavailable(f"pane pid {pid} not in the process table")
        agent = None
        stack = [pid]
        while stack and agent is None:
            for child, start, comm in children.get(stack.pop(), []):
                if comm == command:
                    agent = f"{child}@{start}"
                    break
                stack.append(child)
        return PaneSnapshot(pane=f"{pid}@{starts[pid]}", agent=agent, busy=bool(children.get(pid)))

    def agent_scope(self, agent: str, *, strict: bool = False) -> str | None:
        """The ``lu-driver`` scope unit holding the agent ``<pid>@<start>``, or None when it is not in one.

        Raises ``TelemetryUnavailable`` when the cgroup cannot be read (for example the process just exited).
        ``strict`` treats output without a unified (``0::``) line, or with a relative or deleted path, as
        unreadable, not as "in no scope"; the forced relaunch keeps the lenient read.
        """
        pid = agent.split("@", 1)[0]
        for line in self._query(["cat", f"/proc/{pid}/cgroup"], "agent cgroup").splitlines():
            if line.startswith("0::"):
                path = line[3:]
                if strict and not (path.startswith("/") and not path.endswith("(deleted)")):
                    raise TelemetryUnavailable(f"agent cgroup: malformed unified path {path[:60]!r}")
                match = DRIVER_SCOPE_RE.search(path)
                return match.group(1) if match else None
        if strict:
            raise TelemetryUnavailable("agent cgroup: no unified cgroup line")
        return None

    def scope_active(self, unit: str) -> bool:
        """Whether the user-manager scope ``unit`` still exists (any state but inactive or failed).

        An unknown or unparseable answer raises ``TelemetryUnavailable``; it is never read as "gone".
        """
        try:
            result = self.run(["systemctl", "--user", "is-active", unit])
        except (subprocess.SubprocessError, OSError) as exc:
            raise TelemetryUnavailable(f"scope state: {type(exc).__name__}") from exc
        state = (result.stdout or "").strip()
        if state in SCOPE_GONE_STATES:
            return False
        if state in SCOPE_LIVE_STATES:
            return True
        raise TelemetryUnavailable(f"scope state: rc={result.returncode} {state[:40]!r} {(result.stderr or '').strip()[-80:]}")

    def stop_scope(self, unit: str) -> subprocess.CompletedProcess[str]:
        """Queue the stop of ``unit`` without waiting for it: systemd's own SIGKILL timeout can exceed the runner's."""
        return self.run(["systemctl", "--user", "stop", "--no-block", unit])

    def process_exists(self, agent: str) -> bool:
        """Whether the process ``<pid>@<start>`` is still in the process table (a reused pid has another start)."""
        starts, _children = self._process_table()
        return starts.get(agent.split("@", 1)[0]) == agent.split("@", 1)[1]

    def codex_compactions(self, agent: str) -> int:
        """Count the exact pane agent's open rollout, never a recent session or pane text.

        Both process identity and the open file must survive the read. A partial
        JSONL write is unknown until the next tick, not a smaller count.
        """
        def rollout() -> Path:
            if not self.process_exists(agent):
                raise TelemetryUnavailable("Codex compactions unknown: agent changed")
            paths = set()
            for fd in (self.proc_root / agent.split("@", 1)[0] / "fd").iterdir():
                try:
                    path = fd.resolve(strict=True)
                except FileNotFoundError:  # an unrelated descriptor may close during enumeration
                    continue
                if path.name.startswith("rollout-") and path.suffix == ".jsonl":
                    paths.add(path)
            if len(paths) != 1:
                raise TelemetryUnavailable("Codex compactions unknown: no unique open rollout")
            return paths.pop()

        try:
            path = rollout()
            count = 0
            records = 0
            with path.open(encoding="utf-8") as handle:
                identity = os.fstat(handle.fileno())
                for index, line in enumerate(handle):
                    if not line.endswith("\n"):
                        raise ValueError("incomplete rollout record")
                    record = json_depth.loads(line, max_depth=_JSON_MAX_DEPTH)
                    if not isinstance(record, dict):
                        raise ValueError("rollout record is not an object")
                    if index == 0:
                        if record.get("type") != "session_meta":
                            raise ValueError("missing session metadata")
                        session_id = record["payload"]["id"]
                        if not isinstance(session_id, str):
                            raise ValueError("invalid session identity")
                        uuid.UUID(session_id)
                    records += 1
                    count += record.get("type") == "compacted"
                if not records:
                    raise ValueError("empty rollout")
            current = rollout().stat()
            if (current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino):
                raise ValueError("rollout changed")
            return count
        except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
            raise TelemetryUnavailable(f"Codex compactions unknown: {type(exc).__name__}") from exc

    def _agent_environ(self, pid: str) -> dict[str, str]:
        """Read the bounded session-identity env keys from ``/proc/<pid>/environ``."""
        wanted = {
            "LEARN_UKRAINIAN_SESSION_ID",
            "SESSION_SUPERVISOR_CAPSULE_PATH",
            "LEARN_UKRAINIAN_TRANSCRIPT_PATH",
            MIN_WORKERS_ENV,
        }
        result: dict[str, str] = {}
        try:
            raw = (self.proc_root / pid / "environ").read_bytes()
        except OSError:
            return result
        for entry in raw.split(b"\x00"):
            if b"=" not in entry:
                continue
            key_bytes, val_bytes = entry.split(b"=", 1)
            key = key_bytes.decode("utf-8", errors="ignore")
            if key in wanted:
                result[key] = val_bytes.decode("utf-8", errors="ignore")
        return result

    def worker_target(self, agent: str) -> int | None:
        """The seat's own private worker target, read from its agent process; absent or invalid is unknown."""
        raw = self._agent_environ(agent.split("@", 1)[0]).get(MIN_WORKERS_ENV, "").strip()
        return int(raw) if re.fullmatch(r"0*[1-9][0-9]{0,5}", raw, re.ASCII) else None

    def _open_claude_transcript(self, pid: str) -> Path | None:
        """Return a unique open non-Codex ``.jsonl`` transcript held by ``pid``, if any."""
        paths: set[Path] = set()
        try:
            entries = list((self.proc_root / pid / "fd").iterdir())
        except OSError:
            return None
        for fd in entries:
            try:
                path = fd.resolve(strict=True)
            except OSError:
                continue
            if path.suffix == ".jsonl" and not path.name.startswith("rollout-"):
                paths.add(path)
        return paths.pop() if len(paths) == 1 else None

    @staticmethod
    def _is_existing_file(path: Path) -> bool:
        try:
            return path.is_file()
        except OSError:
            return False

    def _resolve_claude_transcript(
        self,
        agent: str,
        *,
        state_root_dir: Path | None = None,
    ) -> tuple[str | None, dict[str, Any] | None, Path | None]:
        """Resolve ``(session_id, session_record, transcript_path)`` for a live Claude agent."""
        pid = agent.split("@", 1)[0]
        env = self._agent_environ(pid)
        session_id: str | None = None
        raw_sid = env.get("LEARN_UKRAINIAN_SESSION_ID", "")
        if raw_sid and validate_session_id(raw_sid):
            session_id = raw_sid
        elif (capsule_raw := env.get("SESSION_SUPERVISOR_CAPSULE_PATH")) and validate_transcript_path(capsule_raw):
            capsule_path = Path(capsule_raw)
            allowed = True
            if state_root_dir is not None:
                capsules_root = (state_root_dir / ".agent" / "session-capsules").resolve()
                try:
                    allowed = capsule_path.resolve().is_relative_to(capsules_root)
                except OSError:
                    allowed = False
            if allowed and self._is_existing_file(capsule_path):
                try:
                    capsule = json_depth.loads(capsule_path.read_text(encoding="utf-8"), max_depth=8)
                except (OSError, ValueError, RecursionError):
                    capsule = None
                native_sid = capsule.get("native_session_id") if isinstance(capsule, dict) else None
                if isinstance(native_sid, str) and validate_session_id(native_sid):
                    session_id = native_sid

        record: dict[str, Any] | None = None
        if session_id is not None and state_root_dir is not None:
            with contextlib.suppress(SessionRecordError, OSError):
                record = read_record(session_id, state_root=state_root_dir)

        transcript_path: Path | None = None
        if record and isinstance(record.get("transcript_path"), str) and validate_transcript_path(record["transcript_path"]):
            candidate = Path(record["transcript_path"])
            if self._is_existing_file(candidate):
                transcript_path = candidate
        if transcript_path is None:
            transcript_path = self._open_claude_transcript(pid)
        if transcript_path is None:
            env_transcript = env.get("LEARN_UKRAINIAN_TRANSCRIPT_PATH", "")
            if env_transcript and validate_transcript_path(env_transcript):
                candidate = Path(env_transcript)
                if self._is_existing_file(candidate):
                    transcript_path = candidate
        return session_id, record, transcript_path

    def claude_compaction_state(
        self,
        agent: str,
        *,
        state_root_dir: Path | None = None,
    ) -> ClaudeCompactionState | None:
        """Read exact Claude compaction state for ``agent`` (``<pid>@<start>``), or None if unavailable."""
        if not self.process_exists(agent):
            return None
        session_id, record, transcript_path = self._resolve_claude_transcript(agent, state_root_dir=state_root_dir)

        summary = (
            parse_claude_compactions(transcript_path, session_id=session_id)
            if transcript_path is not None
            else None
        )
        if not self.process_exists(agent):
            return None
        if summary is not None:
            return ClaudeCompactionState(
                compaction_count=summary.compaction_count,
                last_compact_pre_tokens=summary.last_pre_tokens,
                last_post_compact_base_tokens=summary.last_post_compact_base_tokens,
            )
        if record is not None and (
            record.get("compaction_count") is not None
            or record.get("last_post_compact_base_tokens") is not None
        ):
            return ClaudeCompactionState(
                compaction_count=record.get("compaction_count"),
                last_compact_pre_tokens=record.get("last_compact_pre_tokens"),
                last_post_compact_base_tokens=record.get("last_post_compact_base_tokens"),
            )
        return None

    def claude_transcript_turn(
        self,
        agent: str,
        *,
        state_root_dir: Path | None = None,
    ) -> ClaudeTranscriptTurn:
        """Inspect ``agent``'s Claude transcript tail: ``finished`` (with ``turn_id``), ``active``, or ``unknown``."""
        try:
            if not self.process_exists(agent):
                return ClaudeTranscriptTurn("unknown")
            session_id, _record, transcript_path = self._resolve_claude_transcript(agent, state_root_dir=state_root_dir)
            if transcript_path is None:
                return ClaudeTranscriptTurn("unknown")
            turn = _claude_transcript_turn_state(transcript_path, session_id=session_id)
            if not self.process_exists(agent):
                return ClaudeTranscriptTurn("unknown")
            return turn
        except (TelemetryUnavailable, subprocess.SubprocessError, OSError):
            return ClaudeTranscriptTurn("unknown")

    def human_activity(self, session: str, window_s: int) -> str | None:
        """Why a human may be using ``session``, or None when no client of it had input within ``window_s``.

        Failed or unparseable client telemetry counts as a human present (fail
        closed), except when no tmux server runs at all.
        """
        try:
            result = self.tmux("list-clients", "-F", "#{client_session}\t#{client_activity}")
        except (subprocess.SubprocessError, OSError) as exc:
            return f"client telemetry unavailable ({type(exc).__name__})"
        if result.returncode != 0:
            if "no server running" in (result.stderr or ""):
                return None
            return f"client telemetry unavailable (rc={result.returncode})"
        now = self.clock()
        for row in (result.stdout or "").splitlines():
            name, tab, activity = row.rpartition("\t")
            if not tab or not activity.isdigit():
                return f"client telemetry unparseable ({row[:60]!r})"
            if name == session and now - int(activity) < window_s:
                return f"input {int(now - int(activity))}s ago"
        return None

    @staticmethod
    def _tmux_quote(arg: str) -> str:
        """Quote one single-line argument for tmux's internal command parser (e.g. inside if-shell)."""
        return "'" + arg.replace("'", "'\"'\"'") + "'"

    def _guarded_send_keys(self, target: str, *, literal: str | None = None, key: str | None = None) -> str:
        """Send literal text or one key only when tmux evaluates safe pane flags atomically in the server."""
        if (literal is None) == (key is None):
            raise ValueError("specify exactly one of literal or key")
        values = (target, literal) if literal is not None else (target, key)
        if any(ch in value for value in values if value is not None for ch in ("\n", "\r", "\x00")):
            return "failed"
        q_target = self._tmux_quote(target)
        if literal is not None:
            send_cmd = f"send-keys -t {q_target} -l -- {self._tmux_quote(literal)}"
        else:
            assert key is not None
            key_token = key if key.isalnum() else self._tmux_quote(key)
            send_cmd = f"send-keys -t {q_target} {key_token}"
        true_cmd = f"{send_cmd} ; display-message -p -l sent"
        false_cmd = "display-message -p -l withheld"
        result = self.tmux("if-shell", "-F", "-t", target, PANE_SAFE_SEND_FORMAT, true_cmd, false_cmd)
        if result.returncode != 0:
            return "failed"
        status = (result.stdout or "").strip()
        return status if status in {"sent", "withheld"} else "failed"

    def type_line(
        self,
        target: str,
        text: str,
        *,
        before_enter: Callable[[], str | None] | None = None,
        guard_pane_flags: bool = False,
    ) -> str:
        """Type ``text`` literally into ``target`` and press Enter.

        When ``guard_pane_flags`` is True, each send runs inside a synchronous tmux
        ``if-shell -F`` conditional checking ``pane_in_mode``, ``pane_synchronized`` and
        ``pane_input_off`` in the same server command sequence.
        When ``before_enter`` is supplied, it runs after the post-write pause and returns
        ``None`` to submit or a reason string to withhold Enter (``"enter_withheld"``).

        Returns ``"sent"``, ``"write_withheld"``, ``"write_failed"``,
        ``"enter_withheld"``, or ``"enter_failed"``.
        """
        if guard_pane_flags:
            write_status = self._guarded_send_keys(target, literal=text)
            if write_status == "withheld":
                return "write_withheld"
            if write_status != "sent":
                return "write_failed"
            self.sleep(1)
            if before_enter is not None and before_enter() is not None:
                return "enter_withheld"
            enter_status = self._guarded_send_keys(target, key="Enter")
            if enter_status == "withheld":
                return "enter_withheld"
            return "sent" if enter_status == "sent" else "enter_failed"
        typed = self.tmux("send-keys", "-t", target, "-l", text)
        if typed.returncode != 0:
            return "write_failed"
        self.sleep(1)
        if before_enter is not None and before_enter() is not None:
            return "enter_withheld"
        entered = self.tmux("send-keys", "-t", target, "Enter")
        return "sent" if entered.returncode == 0 else "enter_failed"


def _claude_transcript_row_state(row: dict[str, Any]) -> str | None:
    """Classify one main-chain Claude transcript row as ``finished``, ``active``, ``unknown``, or None to skip."""
    rtype = row.get("type")
    if not isinstance(rtype, str):
        return "unknown"
    if rtype in _CLAUDE_TRANSCRIPT_META_TYPES:
        return None
    if rtype in ("user", "progress"):
        return "active"
    if rtype == "system":
        subtype = row.get("subtype")
        if not isinstance(subtype, str):
            return "unknown"
        if subtype == "turn_duration":
            return "finished"
        if subtype == "compact_boundary":
            return "active"
        if subtype in _CLAUDE_TRANSCRIPT_NEUTRAL_SYSTEM_SUBTYPES:
            return None
        return "unknown"
    if rtype == "assistant":
        message = row.get("message")
        if not isinstance(message, dict):
            return "unknown"
        content = message.get("content")
        if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_use" for b in content):
            return "active"
        stop_reason = message.get("stop_reason")
        if stop_reason == "end_turn":
            return "finished"
        if stop_reason is None or (isinstance(stop_reason, str) and stop_reason in _CLAUDE_TRANSCRIPT_ACTIVE_STOP_REASONS):
            return "active"
        return "unknown"
    return "unknown"


def _claude_transcript_turn_state(path: Path, *, session_id: str | None = None) -> ClaudeTranscriptTurn:
    """Inspect the tail of one Claude JSONL transcript; return ``finished`` (with ``turn_id``), ``active``, or ``unknown``."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return ClaudeTranscriptTurn("unknown")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
            return ClaudeTranscriptTurn("unknown")
        start = max(0, info.st_size - _CLAUDE_TRANSCRIPT_TAIL_BYTES)
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            handle.seek(start)
            chunk = handle.read(_CLAUDE_TRANSCRIPT_TAIL_BYTES + 1)
    except OSError:
        return ClaudeTranscriptTurn("unknown")
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
    if len(chunk) > _CLAUDE_TRANSCRIPT_TAIL_BYTES or not chunk.endswith(b"\n"):
        return ClaudeTranscriptTurn("unknown")
    pos = start
    indexed_lines: list[tuple[int, bytes]] = []
    for raw_with_end in chunk.splitlines(keepends=True):
        indexed_lines.append((pos, raw_with_end.rstrip(b"\r\n")))
        pos += len(raw_with_end)
    if start > 0 and indexed_lines:
        indexed_lines = indexed_lines[1:]
    for line_offset, raw in reversed(indexed_lines):
        if not raw.strip():
            continue
        try:
            row = json_depth.loads(raw.decode("utf-8"), max_depth=_JSON_MAX_DEPTH)
        except (UnicodeDecodeError, ValueError, RecursionError):
            return ClaudeTranscriptTurn("unknown")
        if not isinstance(row, dict):
            return ClaudeTranscriptTurn("unknown")
        if (
            row.get("isSidechain") is True
            or row.get("parent_tool_use_id") is not None
            or row.get("parentToolUseID") is not None
        ):
            continue
        row_sid = row.get("sessionId") or row.get("session_id")
        if session_id is not None and isinstance(row_sid, str) and row_sid and row_sid != session_id:
            return ClaudeTranscriptTurn("unknown")
        verdict = _claude_transcript_row_state(row)
        if verdict is None:
            continue
        if verdict == "finished":
            digest = hashlib.sha256(raw).hexdigest()[:16]
            return ClaudeTranscriptTurn("finished", f"{info.st_dev}:{info.st_ino}:{line_offset}:{digest}")
        return ClaudeTranscriptTurn(verdict)
    return ClaudeTranscriptTurn("unknown")


def _unknown_unread(_recipient: str) -> int | None:
    return None


def _never_paused() -> bool:
    return False


def _unconfigured_owner_alert(_subject: str, _body: str, _key: str) -> str:
    return "failed"


@dataclass
class Guard:
    registry: Registry
    repo_root: Path
    tmux: Tmux
    log: Callable[[str], None]
    send: Callable[[str, str, str, str], bool | None]  # (recipient, body, key, kind); False when it failed
    handoff_posts: Callable[[str, str], set[str] | None]
    unread_count: Callable[[str], int | None] = _unknown_unread
    seat_work: Callable[[], SeatWork] = SeatWork
    wake_paused: Callable[[], bool] = _never_paused
    owner_alert: Callable[[str, str, str], str] = _unconfigured_owner_alert
    local: dict[str, dict[str, Any]] = field(default_factory=dict)
    now: Callable[[], dt.datetime] = utcnow
    # Saves the whole state; the forced relaunch calls it before the stop, so the scope it is about to end
    # survives a pass that the service timeout cuts off before the end-of-run save.
    checkpoint: Callable[[dict[str, Any]], None] = lambda _state: None
    context_profiles_path: Path | None = None
    _exit_poll_remaining: float = field(default=0, init=False)

    def setting(self, key: str) -> int:
        return self.registry.settings[key]

    # ---- helpers -------------------------------------------------------
    def _prompt(self, lane: Lane, reason: str, reminder: int) -> str:
        again = f"reminder {reminder}, " if reminder > 1 else ""
        # The CTO launcher holds the epics lease, but its driver-state DB lane is cto (launcher_core.sh).
        state_lane = "cto" if Path(lane.launcher).name == "start-claude-cto.sh" else lane.epic
        handoff = f"record a DB handoff_note for lane {state_lane}"
        stop_tasks = (
            "stop every background task you started (background Bash tasks and Monitor streams), "
            if lane.kind == "claude"
            else ""
        )
        return (
            f"HANDOFF NOW ({again}CTO automated, {iso(self.now())}): {reason} Finish the current step only, "
            f"{handoff} (in-flight workers with task ids, waits with nonces, PRs, holds, "
            f"orders and their status, next actions), {stop_tasks}post 'HANDOFF-DONE {lane.name} {lane.goal}' to Fleet "
            "Comms recipient claude-cto, then stop. The guard exits and relaunches your seat; running workers keep "
            "running and the fresh session adopts them."
        )

    def _reason(self, lane: Lane, s: dict[str, Any], pct: int | None) -> str:
        if lane.kind == "claude":
            return f"your context is {pct}% (hand off at {self.setting('claude_handoff_pct')}%)."
        return (
            f"this session has compacted {s.get('compactions', 0)} times; the operator wants a fresh "
            "session instead of an ever-growing history."
        )

    def _human(self, lane: Lane) -> bool:
        reason = self.tmux.human_activity(lane.session, self.setting("human_active_seconds"))
        if reason:
            self.log(
                f"{lane.name} deferred: human possibly active in session {lane.session} ({reason}); retry next tick"
            )
            return True
        return False

    def _type_message(self, lane: Lane, what: str, text: str) -> bool:
        """Type one line and Enter, except into an open question: any key could answer it."""

        def question() -> str | None:
            return "question" if lane.kind == "claude" and question_open(self.tmux.capture(lane.target)) else None

        if question() or self.tmux.type_line(lane.target, text, before_enter=question) == "enter_withheld":
            self.log(f"{lane.name}: question open in the pane; {what} withheld, retry next tick")
            return False
        return True

    def _question_alert(self, lane: Lane, s: dict[str, Any], text: str) -> None:
        """Alert claude-cto when a question is open in the lane's pane, then hourly until it closes."""
        if not question_open(text):
            since = s.pop("question_since", None)
            s.pop("question_alerted", None)
            if since:
                self.log(f"{lane.name}: question closed, open for up to {int(self._seconds_since(since) // 60)} min")
            return
        since = s.setdefault("question_since", iso(self.now()))
        if self._seconds_since(s.get("question_alerted")) < LEAD_MISSING_REALERT_SECONDS or self._human(lane):
            return
        stamp = iso(self.now())
        lines = [line.strip() for line in (redact_text(text) or "").splitlines() if re.search(r"\w", line)]
        tail = " | ".join(lines[-QUESTION_ALERT_LINES:])[-ALERT_DETAIL_CHARS:]
        self.log(f"{lane.name}: question open since {since}; alerting claude-cto")
        sent = self.send(
            CTO_INBOX_RECIPIENT,
            f"CTO-ALERT {stamp}: {lane.name} waits for an answer in tmux session {lane.session} (seen since {since}). "
            f"The guard types nothing while it is open. Pane tail: {tail or '(none captured)'}",
            f"question-{lane.name}-{stamp}",
            ALERT,
        )
        if sent is not False:
            s["question_alerted"] = stamp

    def _nudge(self, lane: Lane, s: dict[str, Any], pct: int | None) -> None:
        reminder = int(s.get("nudges", 0)) + 1
        body = self._prompt(lane, self._reason(lane, s, pct), reminder)
        if not self._type_message(lane, "HANDOFF NOW", body):
            return
        stamp = iso(self.now())
        self.send(lane.sender, body, f"{lane.kind}-handoff-{lane.name}-{stamp}", HANDOFF_REQUEST)
        s.update(nudges=reminder, last_nudge=stamp)

    def _seconds_since(self, value: str | None) -> float:
        if not value:
            return float("inf")
        return (self.now() - parse_iso(value)).total_seconds()

    def _pane_done(self, s: dict[str, Any], marks: int, snap: PaneSnapshot) -> bool:
        """A new standalone HANDOFF-DONE line from the current agent process.

        The baseline is the lowest count seen for this agent in this pane, so lines
        from a previous session, or lines that scrolled out, never count as new.
        """
        if snap.agent is None or (s.get("agent_id"), s.get("pane_id")) != (snap.agent, snap.pane):
            s.update(agent_id=snap.agent, pane_id=snap.pane, done_marks=marks)
            return False
        baseline = min(int(s.get("done_marks", marks)), marks)
        s["done_marks"] = baseline
        return marks > baseline

    def _start_watch(self, lane: Lane, s: dict[str, Any]) -> None:
        # Fleet stamps have whole seconds. A post already visible at the first
        # observation of this pane and agent could belong to their predecessor.
        s["watch_since"] = iso(self.now())
        posts = self.handoff_posts(lane.sender, s["watch_since"])
        s["initial_posts"] = sorted(posts) if posts is not None else None

    def _posted(self, lane: Lane, s: dict[str, Any], since: str) -> bool:
        initial = s.get("initial_posts")
        if not isinstance(initial, list) or not all(isinstance(mid, str) and mid for mid in initial):
            # An unreadable first lookup or older saved state cannot prove ordering.
            next_second = dt.timedelta(seconds=1)  # not-a-parameter: the precision of iso()
            since = max(since, iso(parse_iso(s["watch_since"]) + next_second))
            initial = []
        posts = self.handoff_posts(lane.sender, since)
        return bool(posts and posts.difference(initial))

    def _enter_handoff(self, s: dict[str, Any], pct: int | None, *, done: bool) -> None:
        s.update(
            phase="handoff",
            since=iso(self.now()),
            pct_at_trigger=pct,
            quit_sent=None,
            quit_attempts=0,
            alerted=False,
            predecessor_alerted=False,
            done_seen=done,
            nudges=0,
            last_nudge=None,
            done_floor=s["watch_since"] if done else None,
            anchor_sendbacks=0,
            anchor_alerts=[],
            anchor_blocked=False,
            anchor_check_failed=False,
        )

    def _unchanged(
        self,
        lane: Lane,
        snap: PaneSnapshot,
        action: str,
        pct: int | None,
        *,
        target: str | None = None,
    ) -> bool:
        """Re-read pane and process table right before ``action``; True only if they still match ``snap``.

        An unreadable re-check raises ``TelemetryUnavailable``, so nothing is done.
        tmux has no compare-and-swap, so a change between the read and the
        tmux call itself stays possible. Recheck after any typing delay.
        """
        now = self.tmux.snapshot(target or lane.target, AGENT_COMMANDS[lane.kind])
        if now == snap:
            return True
        self.log(
            f"{lane.name} handoff ctx_pct={pct}: pane changed before {action} (pane {snap.pane} -> {now.pane}, "
            f"agent {snap.agent} -> {now.agent}, busy {snap.busy} -> {now.busy}); nothing done, retry next tick"
        )
        return False

    # ---- launcher anchor check (issue #11404) --------------------------
    def _anchor_verdict(self, lane: Lane) -> Any:
        """The launcher's own anchor verdict for this lane's handoff.

        Read the newest active DB handoff note for the lane and the stream
        entries the Codex launcher passes to its minter.

        The stream comes from ``handoff_select.launcher_stream_id``, which is the
        shell SSOT the launcher itself passes as ``--stream``, not
        ``resolve_stream_id``: one guard process watches every lane, so an
        ambient ``SESSION_STREAM_ID`` from the guard's own shell must never be
        applied to another lane's handoff.
        """
        from lu_machinery.session_canary import handoff_select

        stream_id = handoff_select.launcher_stream_id(lane.epic)
        stream_entries = handoff_select.load_stream_entries(stream_id)
        return handoff_select.check_handoff_anchors(
            repo=self.repo_root,
            epic=lane.epic,
            stream_id=stream_id,
            stream_entries=stream_entries,
        )

    def _anchor_alert(self, lane: Lane, s: dict[str, Any], body: str, key: str) -> None:
        """Send one Fleet alert per occurrence; ``key`` dedupes only this handoff phase.

        The Fleet plane keeps an idempotency key forever and refuses a reused key
        with a different payload (``authority._check_idempotency_tx``); every body
        here carries a timestamp, so a fixed key would silently drop every repeat
        alert after the first. The stable cause key therefore stays in
        ``anchor_alerts`` for the once-per-phase check, and the send appends the
        phase start (``since``) so a later phase is a new occurrence.
        """
        phase = s.get("since") or iso(self.now())
        self.send("claude-cto", body, f"{key}-{phase}", ALERT)
        alerts = s.setdefault("anchor_alerts", [])
        if key not in alerts:
            alerts.append(key)

    def _anchor_gate(self, lane: Lane, s: dict[str, Any], text: str) -> bool:
        """True when the exit may proceed; False after a send-back or a block.

        A helper error or an absent handoff fails open with one alert, so a bug
        in the new check never wedges a lane that would otherwise rotate.
        """
        if lane.kind != "codex":
            return True
        try:
            verdict = self._anchor_verdict(lane)
        except Exception as exc:  # fail open: a check bug must not wedge the lane
            if not s.get("anchor_check_failed"):
                detail = f"{type(exc).__name__}: {str(exc)[-ALERT_DETAIL_CHARS:]}"
                self.log(f"{lane.name} handoff: anchor check unavailable ({detail}); exiting as before")
                self._anchor_alert(
                    lane,
                    s,
                    f"CTO-ALERT {iso(self.now())}: {lane.name} anchor check unavailable "
                    f"({detail}); exiting as before (fail-open)",
                    f"anchor-fail-open-{lane.name}",
                )
                s["anchor_check_failed"] = True
            return True
        if verdict.ok:
            return True
        if verdict.no_handoff:
            if not s.get("anchor_check_failed"):
                self.log(f"{lane.name} handoff: no readable DB handoff note; exiting as before")
                self._anchor_alert(
                    lane,
                    s,
                    f"CTO-ALERT {iso(self.now())}: {lane.name} has no readable DB handoff note to anchor-check; "
                    "exiting as before (fail-open)",
                    f"anchor-fail-open-{lane.name}",
                )
                s["anchor_check_failed"] = True
            return True
        sendbacks = int(s.get("anchor_sendbacks", 0))
        if sendbacks >= ANCHOR_MAX_SENDBACKS:
            if not s.get("anchor_blocked"):
                self.log(f"{lane.name} handoff: cannot produce a valid handoff after {sendbacks} send-backs")
                self._anchor_alert(
                    lane,
                    s,
                    f"CTO-ALERT {iso(self.now())}: {lane.name} cannot produce a valid handoff after "
                    f"{sendbacks} send-backs; pane left as is (no forced kill). {verdict.shortfall}",
                    f"anchor-blocked-{lane.name}",
                )
                s["anchor_blocked"] = True
            return False
        message = (
            f"{ANCHOR_SENDBACK_PREFIX}: handoff would give {verdict.anchors}/{verdict.target} anchors: "
            f"next={verdict.next_count}. Add numbered next actions and working-set details to the lane's DB note "
            "or record missing facts in the stream, then post HANDOFF-DONE again."
        )
        if not self._type_message(lane, ANCHOR_SENDBACK_PREFIX, message):
            return False
        s["anchor_sendbacks"] = sendbacks + 1
        s["done_seen"] = False
        s["done_marks"] = done_lines(text)
        s["done_floor"] = iso(self.now())
        signature = f"{verdict.anchors}-{verdict.next_count}-{verdict.hands_off_count}"
        key = f"anchor-shortfall-{lane.name}-{signature}"
        if key not in s.setdefault("anchor_alerts", []):
            self._anchor_alert(
                lane,
                s,
                f"CTO-ALERT {iso(self.now())}: {lane.name} handoff would give {verdict.anchors} anchors "
                f"(next={verdict.next_count}, hands-off={verdict.hands_off_count}); sent back to fix it. "
                f"{verdict.shortfall}",
                key,
            )
        self.log(
            f"{lane.name} handoff: anchor shortfall {verdict.anchors}/{verdict.target} (next={verdict.next_count}, "
            f"hands-off={verdict.hands_off_count}); send-back {s['anchor_sendbacks']}/{ANCHOR_MAX_SENDBACKS}, no exit"
        )
        return False

    # ---- one lane ------------------------------------------------------
    def tick(self, lane: Lane, st: dict[str, Any]) -> None:
        if lane.restart_owner == "keeper":
            # Keep the legacy registry spelling. Only the service restarts the CTO.
            existing = st.get(lane.session)
            saved_wake = existing.get("inbox_wake") if isinstance(existing, dict) else None
            st.pop(lane.session, None)
            self.log(f"{lane.name}: restart owned by {'service' if lane.session == 'cto' else 'keeper'}")
            if lane.lead and lane.kind == "claude":
                if isinstance(saved_wake, dict):
                    st[lane.session] = {"inbox_wake": saved_wake}
                self._lead_inbox_wake(lane, st)
            return
        s = st.setdefault(lane.session, {"phase": "watch"})
        s.setdefault("watch_since", iso(self.now()))
        present, error = self.tmux.has_session(lane.session)
        if not present:
            self.log(f"{lane.name} {s['phase']}: tmux session {lane.session} missing")
            if lane.lead:
                self._lead_missing_alert(lane, s, error)
                if lane.kind == "claude" and isinstance(s.get("inbox_wake"), dict):
                    self._reset_inbox_wake_streak(s["inbox_wake"], stamp=iso(self.now()), unread=None, idle=None)
            return
        s.pop("missing_since", None)
        s.pop("missing_alerted", None)
        try:
            text = self.tmux.capture(lane.target)
            pct = context_pct(lane.kind, text)
            snap = self.tmux.snapshot(lane.target, AGENT_COMMANDS[lane.kind])
            if lane.kind == "claude":
                self._question_alert(lane, s, text if snap.agent is not None else "")
            if s["phase"] == "watch":
                self._watch(lane, st, s, text, pct, snap)
                if lane.lead and lane.kind == "claude":
                    if s["phase"] == "watch" and st.get(lane.session) is s:
                        self._lead_inbox_wake(lane, st, text=text, snap=snap)
                    elif isinstance(s.get("inbox_wake"), dict):
                        self._clear_unreadable_window(s["inbox_wake"])
                        self._reset_inbox_wake_streak(s["inbox_wake"], stamp=iso(self.now()), unread=None, idle=None)
                elif lane.kind == "claude" and s["phase"] == "watch":
                    current = st.get(lane.session)
                    if isinstance(current, dict) and current is s:
                        self._non_lead_unreadable_window_check(lane, st, current, text, snap)
            else:
                if lane.lead and lane.kind == "claude" and isinstance(s.get("inbox_wake"), dict):
                    self._clear_unreadable_window(s["inbox_wake"])
                    self._reset_inbox_wake_streak(s["inbox_wake"], stamp=iso(self.now()), unread=None, idle=None)
                s.pop("unreadable_window", None)
                self._handoff(lane, st, s, text, pct, snap)
        except TelemetryUnavailable as exc:
            if lane.lead and lane.kind == "claude" and isinstance(s.get("inbox_wake"), dict):
                self._reset_inbox_wake_streak(s["inbox_wake"], stamp=iso(self.now()), unread=None, idle=None)
            self.log(f"{lane.name} {s['phase']}: telemetry unavailable ({exc}); no input or respawn, retry next tick")

    def _safe_seconds_since(self, value: object) -> float | None:
        if not isinstance(value, str) or not value:
            return None
        try:
            return (self.now() - parse_iso(value)).total_seconds()
        except ValueError:
            return None

    @staticmethod
    def _claude_plain_rule(line: str) -> tuple[str, int] | None:
        """Return ``(rule_char, width)`` for a uniform plain Claude input-box border, else None."""
        if CLAUDE_RULE_LINE_RE.match(line) is None:
            return None
        stripped = line.rstrip()
        ch = stripped[0]
        return (ch, len(stripped)) if stripped == ch * len(stripped) else None

    @staticmethod
    def _claude_label_cell_width(label: str) -> int | None:
        """Terminal display width of ``label`` in cells, or None when any character's width is indeterminate."""
        total = 0
        for idx, ch in enumerate(label):
            code = ord(ch)
            cat = unicodedata.category(ch)
            if cat[0] == "C" or cat in ("Mc", "Me", "Zl", "Zp"):
                return None
            if (
                0xFE00 <= code <= 0xFE0F
                or 0xE0100 <= code <= 0xE01EF
                or 0x1F1E6 <= code <= 0x1F1FF
                or 0x1F3FB <= code <= 0x1F3FF
                or 0x1160 <= code <= 0x11FF
                or 0xD7B0 <= code <= 0xD7FF
                or code == 0xFFA0
            ):
                return None
            if cat == "Mn":
                if idx == 0 or label[idx - 1] == " ":
                    return None
                continue
            eaw = unicodedata.east_asian_width(ch)
            if eaw in ("F", "W"):
                total += 2
            elif eaw in ("N", "Na", "H") or (eaw == "A" and cat[0] == "L"):
                total += 1
            else:
                return None
        return total

    @classmethod
    def _claude_labelled_rule(cls, line: str, *, rule_char: str | None = None, width: int | None = None) -> bool:
        """True when ``line`` is a Claude top border carrying one short label (``─── label ─``)."""
        stripped = line.rstrip()
        if not stripped:
            return False
        ch = stripped[0]
        if ch not in _CLAUDE_RULE_CHARS or (rule_char is not None and ch != rule_char):
            return False
        left = len(stripped) - len(stripped.lstrip(ch))
        right = len(stripped) - len(stripped.rstrip(ch))
        if left < 1 or right < 1 or left + right < 4 or left + right + 2 >= len(stripped):
            return False
        if stripped[left] != " " or stripped[len(stripped) - right - 1] != " ":
            return False
        label = stripped[left + 1 : len(stripped) - right - 1]
        if not (1 <= len(label) <= _CLAUDE_TOP_LABEL_MAX_LEN):
            return False
        if label != label.strip() or "  " in label or not label.isprintable():
            return False
        if any(c in _CLAUDE_RULE_CHARS or (c.isspace() and c != " ") for c in label):
            return False
        label_width = cls._claude_label_cell_width(label)
        if label_width is None or not (1 <= label_width <= _CLAUDE_TOP_LABEL_MAX_LEN):
            return False
        total_width = left + 1 + label_width + 1 + right
        if width is not None:
            return width >= 10 and total_width == width
        return total_width >= 10

    @classmethod
    def _claude_box_borders_match(cls, top_line: str, bottom_line: str) -> bool:
        """True when ``bottom_line`` is a plain rule and ``top_line`` matches it (plain or one short label)."""
        bottom = cls._claude_plain_rule(bottom_line)
        if bottom is None:
            return False
        ch, width = bottom
        return top_line.rstrip() == bottom_line.rstrip() or cls._claude_labelled_rule(
            top_line, rule_char=ch, width=width
        )

    @classmethod
    def _is_claude_rule_line(cls, line: str) -> bool:
        return CLAUDE_RULE_LINE_RE.match(line) is not None or cls._claude_labelled_rule(line)

    @classmethod
    def _is_claude_divider_line(cls, line: str) -> bool:
        return CLAUDE_DIVIDER_LINE_RE.match(line) is not None or cls._claude_labelled_rule(line)

    @staticmethod
    def _strip_prompt_leading_space(raw: str) -> str:
        """Strip at most one separator space (ASCII space or NBSP) right after the prompt glyph."""
        return (raw[1:] if raw[:1] in {" ", "\xa0"} else raw).rstrip()

    def _claude_wake_idle(self, text: str) -> bool:
        """True when a Claude pane shows an identifiable, completely empty input box and is not busy or exiting."""
        return self._claude_wake_idle_layout(text) is not None

    @classmethod
    def _claude_wake_idle_layout(cls, text: str) -> str | None:
        """Return ``"bordered"`` or ``"unbordered"`` for an unambiguous empty idle Claude prompt, else None."""
        lines = text.splitlines()
        while lines and not lines[-1].strip():
            lines.pop()
        if not lines:
            return None
        tail_8 = "\n".join(lines[-8:])
        if (
            CLAUDE_BUSY_RE.search(tail_8) is not None
            or any(marker in tail_8 for marker in EXIT_DIALOG)
            or CLAUDE_QUESTION_RE.search(lines[-1]) is not None
        ):
            return None
        tail_lines = lines[-12:]
        offset = len(lines) - len(tail_lines)
        divider_indices = [i for i, line in enumerate(tail_lines) if cls._is_claude_divider_line(line)]
        if divider_indices:
            # Bordered Claude Code input box: inspect the active bottom box (last two borders),
            # accepting one short label on the top border when it matches the plain bottom border's width.
            if len(divider_indices) < 2:
                return None
            top_rule, bottom_rule = divider_indices[-2], divider_indices[-1]
            if bottom_rule != top_rule + 2:
                return None
            top_line, bottom_line = tail_lines[top_rule], tail_lines[bottom_rule]
            if not cls._claude_box_borders_match(top_line, bottom_line) or len(tail_lines) - 1 - bottom_rule > 4:
                return None
            if CLAUDE_BORDERED_PROMPT_RE.match(tail_lines[top_rule + 1]) is None:
                return None
            if any(CLAUDE_PROMPT_LINE_RE.match(line) is not None for line in tail_lines[bottom_rule + 1 :]):
                return None
            # Defer if an earlier rule in the capture already opens a bordered prompt (tall draft scrolled top border).
            prefix_end = offset + top_rule
            for idx in range(prefix_end - 1):
                if (
                    cls._is_claude_rule_line(lines[idx])
                    and CLAUDE_PROMPT_LINE_RE.match(lines[idx + 1]) is not None
                ):
                    return None
            return "bordered"
        for idx in range(len(tail_lines) - 1, -1, -1):
            match = CLAUDE_PROMPT_LINE_RE.match(tail_lines[idx])
            if match is None:
                continue
            if match.group(1).strip() != "" or idx + 1 >= len(tail_lines):
                return None
            return "unbordered" if CLAUDE_PCT_RE.search(tail_lines[idx + 1]) is not None else None
        return None

    @staticmethod
    def _wrapped_parts_equal(parts: list[str], expected: str) -> bool:
        """Check whether single- or soft-wrapped draft rows equal ``expected`` with no extra text."""
        if not parts or any(not part for part in parts):
            return False
        if len(parts) == 1:
            return parts[0] == expected
        pos = 0
        for idx, part in enumerate(parts):
            if idx > 0 and pos < len(expected) and expected[pos] == " ":
                pos += 1
            if not expected.startswith(part, pos):
                return False
            pos += len(part)
        return pos == len(expected)

    @classmethod
    def _claude_wake_draft_matches(cls, text: str, expected: str, *, layout: str | None = None) -> bool:
        """True only when the active Claude input prompt holds ``expected`` as the entire draft.

        When ``layout`` is ``"bordered"`` or ``"unbordered"`` (carried from the pre-write idle check),
        matching is constrained to that layout so an older transcript divider above an unbordered prompt
        is never misread as a bordered box while an unexpected layout change still fails closed.
        """
        lines = text.splitlines()
        while lines and not lines[-1].strip():
            lines.pop()
        if not lines:
            return False
        tail_8 = "\n".join(lines[-8:])
        if (
            CLAUDE_BUSY_RE.search(tail_8) is not None
            or any(marker in tail_8 for marker in EXIT_DIALOG)
            or CLAUDE_QUESTION_RE.search(lines[-1]) is not None
        ):
            return False
        tail_lines = lines[-16:]
        offset = len(lines) - len(tail_lines)
        divider_indices = [i for i, line in enumerate(tail_lines) if cls._is_claude_divider_line(line)]
        use_bordered = (layout == "bordered") if layout is not None else bool(divider_indices)
        if use_bordered:
            if len(divider_indices) < 2:
                return False
            top_rule, bottom_rule = divider_indices[-2], divider_indices[-1]
            if bottom_rule < top_rule + 2:
                return False
            top_line, bottom_line = tail_lines[top_rule], tail_lines[bottom_rule]
            if not cls._claude_box_borders_match(top_line, bottom_line) or len(tail_lines) - 1 - bottom_rule > 4:
                return False
            if any(CLAUDE_PROMPT_LINE_RE.match(line) is not None for line in tail_lines[bottom_rule + 1 :]):
                return False
            prefix_end = offset + top_rule
            for idx in range(prefix_end - 1):
                if (
                    cls._is_claude_rule_line(lines[idx])
                    and CLAUDE_PROMPT_LINE_RE.match(lines[idx + 1]) is not None
                ):
                    return False
            box_lines = tail_lines[top_rule + 1 : bottom_rule]
            first_match = CLAUDE_BORDERED_DRAFT_RE.match(box_lines[0])
            if first_match is None:
                return False
            first_part = cls._strip_prompt_leading_space(first_match.group(1))
            parts = [first_part, *(row.strip() for row in box_lines[1:])]
            return cls._wrapped_parts_equal(parts, expected)
        for idx in range(len(tail_lines) - 1, -1, -1):
            match = CLAUDE_PROMPT_LINE_RE.match(tail_lines[idx])
            if match is None:
                continue
            if idx > 0 and cls._is_claude_rule_line(tail_lines[idx - 1]):
                return False
            if any(cls._is_claude_divider_line(line) for line in tail_lines[idx:]):
                return False
            pct_idx = next(
                (i for i in range(idx + 1, len(tail_lines)) if CLAUDE_PCT_RE.search(tail_lines[i]) is not None),
                None,
            )
            if pct_idx is None or len(tail_lines) - 1 - pct_idx > 4:
                return False
            if any(CLAUDE_PROMPT_LINE_RE.match(line) is not None for line in tail_lines[pct_idx + 1 :]):
                return False
            first_part = cls._strip_prompt_leading_space(match.group(1))
            parts = [first_part, *(row.strip() for row in tail_lines[idx + 1 : pct_idx])]
            return cls._wrapped_parts_equal(parts, expected)
        return False

    @staticmethod
    def _is_box_drawing_line(line: str) -> bool:
        """True when ``line`` looks like a horizontal border or box-drawing rule."""
        stripped = line.strip()
        if not stripped:
            return False
        if sum(1 for ch in stripped if 0x2500 <= ord(ch) <= 0x257F) >= 3:
            return True
        if len(stripped) >= 2 and 0x2500 <= ord(stripped[0]) <= 0x257F and 0x2500 <= ord(stripped[-1]) <= 0x257F:
            return True
        return len(stripped) >= 3 and set(stripped) <= {"-", "=", "_", "+", "|", " "}

    @classmethod
    def _is_claude_box_border(cls, line: str) -> bool:
        """True when ``line`` is a plausible top or bottom border of a Claude input box (valid or crooked)."""
        stripped = line.strip()
        if not stripped:
            return False
        if cls._is_claude_rule_line(line):
            return True
        if len(stripped) >= 10 and cls._is_box_drawing_line(line):
            return True
        return len(stripped) >= 2 and stripped[0] in "╭┌╰└" and stripped[-1] in "╮┐╯┘"

    @classmethod
    def _claude_has_recognized_draft(cls, lines: list[str]) -> bool:
        """True when ``lines`` clearly shows words drafted inside a Claude prompt."""
        tail_lines = lines[-12:]
        offset = len(lines) - len(tail_lines)
        border_indices = [i for i, line in enumerate(tail_lines) if cls._is_claude_box_border(line)]
        if border_indices:
            bottom_idx = border_indices[-1]
            if (
                len(tail_lines) - 1 - bottom_idx <= 4
                and not any(
                    CLAUDE_PROMPT_LINE_RE.match(line) is not None for line in tail_lines[bottom_idx + 1 :]
                )
            ):
                bottom_abs = offset + bottom_idx
                for i in range(bottom_abs - 1, 0, -1):
                    if cls._is_claude_divider_line(lines[i]) or cls._is_box_drawing_line(lines[i]):
                        break
                    first = CLAUDE_BORDERED_DRAFT_RE.match(lines[i])
                    if first is not None:
                        if cls._is_claude_box_border(lines[i - 1]):
                            box_rest = lines[i + 1 : bottom_abs]
                            if first.group(1).strip() != "" or any(row.strip() != "" for row in box_rest):
                                return True
                        break
        for idx in range(len(tail_lines) - 1, -1, -1):
            match = CLAUDE_PROMPT_LINE_RE.match(tail_lines[idx])
            if match is None:
                continue
            if idx > 0 and (
                cls._is_claude_divider_line(tail_lines[idx - 1]) or cls._is_box_drawing_line(tail_lines[idx - 1])
            ):
                return False
            if any(
                cls._is_claude_divider_line(line) or cls._is_box_drawing_line(line) for line in tail_lines[idx:]
            ):
                return False
            pct_idx = next(
                (i for i in range(idx + 1, len(tail_lines)) if CLAUDE_PCT_RE.search(tail_lines[i]) is not None),
                None,
            )
            if pct_idx is None or len(tail_lines) - 1 - pct_idx > 4:
                return False
            if any(CLAUDE_PROMPT_LINE_RE.match(line) is not None for line in tail_lines[pct_idx + 1 :]):
                return False
            between = tail_lines[idx + 1 : pct_idx]
            return match.group(1).strip() != "" or any(row.strip() != "" for row in between)
        return False

    @classmethod
    def _claude_window_unreadable(cls, text: str) -> bool:
        """True when ``text`` is neither a readable idle prompt, live busy footer, dialog, nor draft."""
        lines = text.splitlines()
        while lines and not lines[-1].strip():
            lines.pop()
        if not lines:
            return True
        if CLAUDE_QUESTION_RE.search(lines[-1]) is not None:
            return False
        tail_8 = lines[-8:]
        footer_anchor = next(
            (
                i
                for i in range(len(tail_8) - 1, -1, -1)
                if cls._is_claude_divider_line(tail_8[i])
                or cls._is_box_drawing_line(tail_8[i])
                or CLAUDE_PROMPT_LINE_RE.match(tail_8[i]) is not None
            ),
            None,
        )
        if footer_anchor is not None:
            footer_text = "\n".join(tail_8[footer_anchor + 1 :])
            if CLAUDE_BUSY_RE.search(footer_text) is not None or any(marker in footer_text for marker in EXIT_DIALOG):
                return False
        elif (
            CLAUDE_BUSY_RE.search("\n".join(lines[-2:])) is not None
            or any(marker in "\n".join(lines[-4:]) for marker in EXIT_DIALOG)
        ):
            return False
        if cls._claude_wake_idle_layout(text) is not None:
            return False
        return not cls._claude_has_recognized_draft(lines)

    def _verify_wake_before_enter(
        self, lane: Lane, snap: PaneSnapshot, target: str, expected_line: str, *, layout: str
    ) -> tuple[str, bool] | None:
        """Re-check human activity, pane/agent ownership, draft exactness, and tmux flags before Enter.

        Returns ``None`` when safe to press Enter, or ``(reason, telemetry_unknown)`` to withhold Enter.
        """
        if self._human(lane):
            return ("human active before Enter", False)
        try:
            if not self._unchanged(lane, snap, "inbox-wake", None, target=target):
                return ("pane or agent changed before Enter", True)
            after_text = self.tmux.capture(target)
        except (TelemetryUnavailable, subprocess.SubprocessError, OSError) as exc:
            return (f"re-check unavailable before Enter ({exc})", True)
        if not self._claude_wake_draft_matches(after_text, expected_line, layout=layout):
            return ("prompt draft does not match wake line before Enter", False)
        if self._human(lane):
            return ("human active before Enter", False)
        try:
            in_mode, synchronized, input_off = self.tmux.pane_input_flags(target)
        except (TelemetryUnavailable, subprocess.SubprocessError, OSError) as exc:
            return (f"pane input flags unavailable before Enter ({exc})", True)
        if in_mode or input_off:
            return ("pane in mode or input disabled before Enter", False)
        if synchronized:
            return ("pane synchronization enabled before Enter", False)
        return None

    @staticmethod
    def _inbox_wake_line(unread: int, stamp: str, *, settled: int = 0, short: tuple[int, int] | None = None) -> str:
        pending = []
        if unread:
            pending.append(f"{unread} unread Fleet Comms {'message' if unread == 1 else 'messages'}")
        if settled:
            pending.append(f"{settled} settled {'task' if settled == 1 else 'tasks'} not yet reported by seat-wait")
        if short:
            pending.append(f"{short[0]} live workers for a target of {short[1]}")
        return (
            f"{INBOX_WAKE_PREFIX} ({stamp}): {CTO_INBOX_RECIPIENT} has {', '.join(pending)}; "
            f"drain your {CTO_INBOX_RECIPIENT} inbox, act on this work and re-arm seat-wait."
        )

    @staticmethod
    def _reset_inbox_wake_streak(
        wake: dict[str, Any],
        *,
        stamp: str,
        unread: int | None,
        idle: bool | None,
        pane_id: str | None = None,
        agent_id: str | None = None,
    ) -> None:
        raw_count = wake.get("wake_count")
        wake_count = raw_count if type(raw_count) is int and raw_count >= 0 else 0
        wake.update(
            checked_at=stamp,
            recipient=CTO_INBOX_RECIPIENT,
            unread_count=unread,
            idle=idle,
            idle_with_unread_since=None,
            idle_with_unread_ticks=0,
            idle_with_work_ticks=0,
            idle_since=None,
            pane_id=pane_id,
            agent_id=agent_id,
            wake_count=wake_count,
        )
        wake.setdefault("last_wake_at", None)

    @staticmethod
    def _clear_unreadable_window(container: dict[str, Any], *, keep_alerted: bool = False) -> None:
        existing = container.get("unreadable_window")
        if (
            keep_alerted
            and isinstance(existing, dict)
            and isinstance(existing.get("alerted_at"), str)
            and existing["alerted_at"]
        ):
            return
        container.pop("unreadable_window", None)

    def _send_unreadable_window_alert(
        self,
        lane: Lane,
        *,
        since: str,
        elapsed: float,
        unread: int,
        stamp: str,
        use_owner_email: bool,
    ) -> bool:
        minutes = int(elapsed // 60)
        key = f"unreadable-window-{lane.name}-{since}"
        if use_owner_email:
            subject = "Action required: CTO window cannot be read"
            body = (
                f"The CTO seat finished its turn and has had waiting mail for {minutes} minutes "
                f"(since {since}), but the idle check cannot read its terminal window.\n"
                "No automatic wake was typed.\n"
                "Please write one line in the CTO's window to wake it, and check the idle-wake layout."
            )
            self.log(f"{lane.name} unreadable-window: idle by transcript with {unread} unread for {minutes}m; emailing owner")
            return self.owner_alert(subject, body, key) in {"sent", "unconfirmed"}
        self.log(f"{lane.name} unreadable-window: idle by transcript with {unread} unread for {minutes}m; alerting claude-cto")
        sent = self.send(
            CTO_INBOX_RECIPIENT,
            f"CTO-ALERT {stamp}: {lane.name} finished its turn in its transcript and has {unread} unread "
            f"Fleet Comms {'message' if unread == 1 else 'messages'} for {minutes} min (since {since}), "
            f"but the guard cannot read its tmux window {lane.session}. "
            "No wake was typed; write one line in its window and check the idle-wake layout.",
            key,
            ALERT,
        )
        return sent is not False

    def _check_unreadable_window_alert(
        self,
        lane: Lane,
        st: dict[str, Any],
        container: dict[str, Any],
        text: str,
        snap: PaneSnapshot,
        *,
        unread: int | None,
        use_owner_email: bool,
    ) -> None:
        """Report once per finished turn when an idle Claude seat has waiting mail > 15 min and an unreadable window."""
        if unread == 0:
            self._clear_unreadable_window(container, keep_alerted=True)
            return
        if type(unread) is not int or unread < 0:
            # Unknown unread count never starts and never ends a case.
            return
        if snap.agent is None:
            self._clear_unreadable_window(container)
            return
        if not self._claude_window_unreadable(text):
            self._clear_unreadable_window(container, keep_alerted=True)
            return
        turn = self.tmux.claude_transcript_turn(snap.agent, state_root_dir=self.repo_root)
        if turn.status == "unknown":
            # Unknown transcript reading never starts and never ends a case.
            return
        if turn.status != "finished" or not turn.turn_id:
            self._clear_unreadable_window(container)
            return
        stamp = iso(self.now())
        raw_prev = container.get("unreadable_window")
        prev: dict[str, Any] | None = (
            raw_prev
            if isinstance(raw_prev, dict)
            and (raw_prev.get("pane_id"), raw_prev.get("agent_id"), raw_prev.get("turn_id"))
            == (snap.pane, snap.agent, turn.turn_id)
            else None
        )
        if prev is not None and isinstance(prev.get("alerted_at"), str) and prev["alerted_at"]:
            prev["checked_at"] = stamp
            return
        prev_since = prev.get("since") if prev is not None else None
        prev_since_age = self._safe_seconds_since(prev_since) if isinstance(prev_since, str) else None
        since = (
            prev_since
            if (prev is not None and isinstance(prev_since, str) and prev_since_age is not None and prev_since_age >= 0)
            else stamp
        )
        record = {
            "since": since,
            "checked_at": stamp,
            "pane_id": snap.pane,
            "agent_id": snap.agent,
            "turn_id": turn.turn_id,
            "alerted_at": None,
        }
        container["unreadable_window"] = record
        elapsed = self._safe_seconds_since(since)
        if elapsed is None or elapsed < UNREADABLE_WINDOW_ALERT_SECONDS:
            self.log(
                f"{lane.name} unreadable-window: idle by transcript with {unread} unread "
                f"({int(elapsed or 0)}s/{UNREADABLE_WINDOW_ALERT_SECONDS}s); waiting"
            )
            return
        if self._human(lane):
            return
        if self._send_unreadable_window_alert(
            lane, since=since, elapsed=elapsed, unread=unread, stamp=stamp, use_owner_email=use_owner_email
        ):
            record["alerted_at"] = stamp
            self.checkpoint(st)

    def _non_lead_unreadable_window_check(
        self,
        lane: Lane,
        st: dict[str, Any],
        s: dict[str, Any],
        text: str,
        snap: PaneSnapshot,
    ) -> None:
        """Check non-lead Claude lanes for an unreadable window while idle by transcript with waiting mail."""
        if snap.agent is None:
            self._clear_unreadable_window(s)
            return
        if not self._claude_window_unreadable(text):
            self._clear_unreadable_window(s, keep_alerted=True)
            return
        try:
            in_mode, _synchronized, input_off = self.tmux.pane_input_flags(lane.target)
        except (TelemetryUnavailable, subprocess.SubprocessError, OSError):
            return
        if in_mode or input_off:
            self._clear_unreadable_window(s, keep_alerted=True)
            return
        try:
            unread = self.unread_count(lane.sender)
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            unread = None
        if type(unread) is not int or unread < 0:
            unread = None
        self._check_unreadable_window_alert(lane, st, s, text, snap, unread=unread, use_owner_email=False)

    def _lead_inbox_wake(
        self,
        lane: Lane,
        st: dict[str, Any],
        *,
        text: str | None = None,
        snap: PaneSnapshot | None = None,
    ) -> None:
        """Type one wake line into an idle lead Claude pane while CTO work waits (#3091 AC-02, #3179)."""
        stamp = iso(self.now())
        slot = st.get(lane.session)
        if not isinstance(slot, dict):
            slot = {}
            st[lane.session] = slot
        wake = slot.get("inbox_wake")
        if not isinstance(wake, dict):
            wake = {}
            slot["inbox_wake"] = wake
        prev_checked_at = wake.get("checked_at")

        if self.wake_paused():
            self.log(f"{lane.name} inbox-wake: the cto lane is paused or its pause is unreadable; no input")
            self._reset_inbox_wake_streak(wake, stamp=stamp, unread=None, idle=None)
            return
        try:
            unread = self.unread_count(CTO_INBOX_RECIPIENT)
        except Exception as exc:  # fail closed: unknown inbox never wakes
            self.log(f"{lane.name} inbox-wake: unread count error ({type(exc).__name__})")
            unread = None
        if type(unread) is not int or unread < 0:
            self.log(f"{lane.name} inbox-wake: unread count unknown")
            unread = None
        work = self.seat_work()
        wake.update(settled_count=work.settled, live_workers=work.live, worker_target=None)
        if not unread and not work.settled and work.live is None:
            if unread == 0:
                self._clear_unreadable_window(wake, keep_alerted=True)
            self._reset_inbox_wake_streak(wake, stamp=stamp, unread=unread, idle=None)
            return

        target = lane.target
        if text is None or snap is None:
            try:
                present, _error = self.tmux.has_session(lane.session)
                if not present:
                    self.log(f"{lane.name} inbox-wake: tmux session {lane.session} missing (unread={unread})")
                    self._reset_inbox_wake_streak(wake, stamp=stamp, unread=unread, idle=None)
                    return
                if lane.restart_owner == "keeper":
                    resolved = self.tmux.service_pane(lane.session)
                    if resolved is None:
                        self.log(
                            f"{lane.name} inbox-wake: no unique live service pane in session {lane.session} "
                            f"(unread={unread}); no input"
                        )
                        self._clear_unreadable_window(wake, keep_alerted=True)
                        self._reset_inbox_wake_streak(wake, stamp=stamp, unread=unread, idle=None)
                        return
                    target = resolved
                text = self.tmux.capture(target)
                snap = self.tmux.snapshot(target, AGENT_COMMANDS[lane.kind])
            except (TelemetryUnavailable, subprocess.SubprocessError, OSError) as exc:
                self.log(f"{lane.name} inbox-wake: telemetry unavailable ({exc}); no input")
                self._reset_inbox_wake_streak(wake, stamp=stamp, unread=unread, idle=None)
                return

        if snap.agent is None:
            self.log(f"{lane.name} inbox-wake: no claude agent in session {lane.session} (unread={unread}); no input")
            self._clear_unreadable_window(wake, keep_alerted=True)
            self._reset_inbox_wake_streak(wake, stamp=stamp, unread=unread, idle=None, pane_id=snap.pane, agent_id=None)
            return

        try:
            in_mode, _synchronized, input_off = self.tmux.pane_input_flags(target)
        except (TelemetryUnavailable, subprocess.SubprocessError, OSError) as exc:
            self.log(f"{lane.name} inbox-wake: telemetry unavailable ({exc}); no input")
            self._reset_inbox_wake_streak(wake, stamp=stamp, unread=unread, idle=None)
            return
        if in_mode or input_off:
            state_reason = "in tmux mode" if in_mode else "input disabled"
            self.log(f"{lane.name} inbox-wake: pane {state_reason} (unread={unread}); streak reset")
            self._clear_unreadable_window(wake, keep_alerted=True)
            self._reset_inbox_wake_streak(
                wake, stamp=stamp, unread=unread, idle=False, pane_id=snap.pane, agent_id=snap.agent
            )
            return

        worker_target = self.tmux.worker_target(snap.agent)
        wake["worker_target"] = worker_target
        short = (
            (work.live, worker_target)
            if work.live is not None and worker_target is not None and work.live < worker_target
            else None
        )

        if not self._claude_wake_idle(text):
            self.log(f"{lane.name} inbox-wake: pane busy (unread={unread}); streak reset")
            self._reset_inbox_wake_streak(
                wake, stamp=stamp, unread=unread, idle=False, pane_id=snap.pane, agent_id=snap.agent
            )
            self._check_unreadable_window_alert(
                lane, st, wake, text, snap, unread=unread, use_owner_email=lane.lead or lane.session == "cto"
            )
            return
        self._clear_unreadable_window(wake, keep_alerted=True)

        prev_checked_age = self._safe_seconds_since(prev_checked_at)
        prev_since = wake.get("idle_with_unread_since")
        prev_since_age = self._safe_seconds_since(prev_since)
        raw_ticks = wake.get("idle_with_unread_ticks")
        prev_ticks = raw_ticks if type(raw_ticks) is int and raw_ticks >= 1 else 0
        watched = (
            (wake.get("pane_id"), wake.get("agent_id")) == (snap.pane, snap.agent)
            and prev_checked_age is not None
            and 0 <= prev_checked_age <= INBOX_WAKE_STALE_TICK_SECONDS
        )
        consecutive = (
            watched
            and prev_ticks >= 1
            and isinstance(prev_since, str)
            and prev_since_age is not None
            and prev_since_age >= 0
        )
        since = (prev_since if consecutive else stamp) if unread else None
        ticks = (prev_ticks + 1 if consecutive else 1) if unread else 0
        # A healthy seat-wait wakes the seat for fresh work itself, so work must outlast one tick.
        raw_work_ticks = wake.get("idle_with_work_ticks") if watched else 0
        prev_work_ticks = raw_work_ticks if type(raw_work_ticks) is int and raw_work_ticks > 0 else 0
        work_ticks = prev_work_ticks + 1 if work.settled or short is not None else 0
        idle_age = self._safe_seconds_since(wake.get("idle_since")) if watched else None
        if idle_age is None or idle_age < 0:
            wake["idle_since"], idle_age = stamp, 0.0
        raw_count = wake.get("wake_count")
        wake_count = raw_count if type(raw_count) is int and raw_count >= 0 else 0
        wake.update(
            checked_at=stamp,
            recipient=CTO_INBOX_RECIPIENT,
            unread_count=unread,
            idle=True,
            idle_with_unread_since=since,
            idle_with_unread_ticks=ticks,
            idle_with_work_ticks=work_ticks,
            pane_id=snap.pane,
            agent_id=snap.agent,
            wake_count=wake_count,
        )
        wake.setdefault("last_wake_at", None)

        if not unread and not work_ticks:
            return
        if ticks < INBOX_WAKE_TICKS and not (
            work_ticks >= INBOX_WAKE_TICKS and idle_age >= WORK_WAKE_IDLE_SECONDS
        ):
            self.log(
                f"{lane.name} inbox-wake: idle {int(idle_age)}s with {unread} unread (tick {ticks}/{INBOX_WAKE_TICKS}), "
                f"settled={work.settled}, live={work.live}, target={worker_target} "
                f"(tick {work_ticks}/{INBOX_WAKE_TICKS}); waiting"
            )
            return

        last_wake_at = wake.get("last_wake_at")
        if last_wake_at is not None:
            since_wake = self._safe_seconds_since(last_wake_at)
            if since_wake is None:
                self.log(f"{lane.name} inbox-wake: unreadable last_wake_at; no input")
                return
            if since_wake < INBOX_WAKE_COOLDOWN_SECONDS:
                remaining = int(max(0, INBOX_WAKE_COOLDOWN_SECONDS - since_wake))
                self.log(
                    f"{lane.name} inbox-wake: idle with {unread} unread (tick {ticks}, since {since}); "
                    f"cooldown active ({remaining}s left)"
                )
                return

        if self._human(lane):
            return

        try:
            if not self._unchanged(lane, snap, "inbox-wake", None, target=target):
                self._reset_inbox_wake_streak(wake, stamp=stamp, unread=unread, idle=None)
                return
            fresh_text = self.tmux.capture(target)
        except (TelemetryUnavailable, subprocess.SubprocessError, OSError) as exc:
            self._reset_inbox_wake_streak(wake, stamp=stamp, unread=unread, idle=None)
            self.log(f"{lane.name} inbox-wake: re-check unavailable ({exc}); no input")
            return
        fresh_layout = self._claude_wake_idle_layout(fresh_text)
        if fresh_layout is None:
            self._reset_inbox_wake_streak(
                wake, stamp=stamp, unread=unread, idle=False, pane_id=snap.pane, agent_id=snap.agent
            )
            self.log(f"{lane.name} inbox-wake: pane busy or prompt non-empty before wake; streak reset")
            return
        if self._human(lane):
            return

        try:
            in_mode, synchronized, input_off = self.tmux.pane_input_flags(target)
        except (TelemetryUnavailable, subprocess.SubprocessError, OSError) as exc:
            self._reset_inbox_wake_streak(wake, stamp=stamp, unread=unread, idle=None)
            self.log(f"{lane.name} inbox-wake: pane input flags unavailable ({exc}); no input")
            return
        if in_mode or input_off:
            self._reset_inbox_wake_streak(
                wake, stamp=stamp, unread=unread, idle=False, pane_id=snap.pane, agent_id=snap.agent
            )
            self.log(f"{lane.name} inbox-wake: pane in mode or input disabled before wake; streak reset")
            return
        if synchronized:
            self.log(f"{lane.name} inbox-wake: pane synchronization enabled before wake; deferring")
            return

        line = self._inbox_wake_line(unread or 0, stamp, settled=work.settled or 0, short=short)
        withhold_info: list[tuple[str, bool]] = []

        def _confirm_before_enter() -> str | None:
            blocked = self._verify_wake_before_enter(lane, snap, target, line, layout=fresh_layout)
            if blocked is not None:
                withhold_info.append(blocked)
                return blocked[0]
            return None

        try:
            outcome = self.tmux.type_line(
                target, line, before_enter=_confirm_before_enter, guard_pane_flags=True
            )
        except (subprocess.SubprocessError, OSError) as exc:
            self._reset_inbox_wake_streak(wake, stamp=stamp, unread=unread, idle=None)
            self.log(f"{lane.name} inbox-wake: send-keys failed ({type(exc).__name__}); will re-check next tick")
            return
        if outcome == "write_withheld":
            try:
                in_mode, synchronized, input_off = self.tmux.pane_input_flags(target)
            except (TelemetryUnavailable, subprocess.SubprocessError, OSError):
                self._reset_inbox_wake_streak(wake, stamp=stamp, unread=unread, idle=None)
                self.log(f"{lane.name} inbox-wake: literal write withheld and flags unreadable; streak reset")
                return
            if in_mode or input_off or not synchronized:
                self._reset_inbox_wake_streak(
                    wake, stamp=stamp, unread=unread, idle=False, pane_id=snap.pane, agent_id=snap.agent
                )
                self.log(f"{lane.name} inbox-wake: literal write withheld by tmux pane guard; streak reset")
            else:
                self.log(f"{lane.name} inbox-wake: literal write withheld (pane synchronization enabled); deferring")
            return
        if outcome == "write_failed":
            self.log(f"{lane.name} inbox-wake: send-keys literal write returned non-zero; will retry next tick")
            return
        if outcome == "enter_withheld":
            reason, unknown = (
                withhold_info[0] if withhold_info else ("tmux pane guard withheld Enter", False)
            )
            self._reset_inbox_wake_streak(
                wake,
                stamp=stamp,
                unread=unread,
                idle=None if unknown else False,
                pane_id=None if unknown else snap.pane,
                agent_id=None if unknown else snap.agent,
            )
            self.log(f"{lane.name} inbox-wake: Enter withheld ({reason}); waiting for a clean prompt")
            return
        if outcome != "sent":
            self._reset_inbox_wake_streak(
                wake, stamp=stamp, unread=unread, idle=False, pane_id=snap.pane, agent_id=snap.agent
            )
            self.log(
                f"{lane.name} inbox-wake: send-keys Enter failed after literal write; "
                "input buffer may hold wake text, waiting for an empty prompt before retrying"
            )
            return

        submitted_at = iso(self.now())
        wake["last_wake_at"] = submitted_at
        wake["wake_count"] = wake_count + 1
        wake["last_wake_unread"] = unread
        wake["idle_since"] = None  # the wake starts a turn, so idle time starts again after it
        self.checkpoint(st)
        self.log(
            f"{lane.name} inbox-wake: typed wake line (unread={unread}, settled={work.settled}, live={work.live}, "
            f"target={worker_target}, ticks={ticks}, since={since}, "
            f"wakes={wake['wake_count']})"
        )

    def _lead_missing_alert(self, lane: Lane, s: dict[str, Any], error: str) -> None:
        """Alert claude-cto once a lead lane's session is missing for 15 minutes, then hourly.

        A missing session leaves the guard nothing to hand off or relaunch, so a
        log line alone let the CTO seat sit idle all night unnoticed.
        """
        s.setdefault("missing_since", iso(self.now()))
        missing = self._seconds_since(s["missing_since"])
        if missing < LEAD_MISSING_ALERT_SECONDS:
            return
        if self._seconds_since(s.get("missing_alerted")) < LEAD_MISSING_REALERT_SECONDS:
            return
        stamp = iso(self.now())
        s["missing_alerted"] = stamp
        self.log(f"{lane.name} {s['phase']}: session {lane.session} missing {int(missing)}s; alerting claude-cto")
        self.send(
            "claude-cto",
            f"CTO-ALERT {stamp}: lead lane {lane.name} has no tmux session {lane.session} for {int(missing // 60)} min "
            f"(since {s['missing_since']}); the guard cannot hand it off or relaunch it. "
            f"{self.tmux.server_diagnosis(error)}",
            f"lead-missing-{lane.name}-{stamp}",
            ALERT,
        )

    def _claude_warning_thresholds(self) -> tuple[int | None, int | None]:
        """Return ``(post_compact_base_warning_tokens, compact_count_backstop)`` for native Claude."""
        try:
            profile = get_profile(
                "native_claude",
                config_path=self.context_profiles_path or CONTEXT_PROFILES_PATH,
            )
        except ContextProfileError as exc:
            self.log(f"context_profiles unavailable ({exc}); post-compaction warnings skipped")
            return None, None
        raw_base = profile.get("post_compact_base_warning_tokens")
        raw_backstop = profile.get("compact_count_backstop")
        base_limit = (
            raw_base if isinstance(raw_base, int) and not isinstance(raw_base, bool) and raw_base > 0 else None
        )
        backstop_limit = (
            raw_backstop
            if isinstance(raw_backstop, int) and not isinstance(raw_backstop, bool) and raw_backstop > 0
            else None
        )
        return base_limit, backstop_limit

    def _check_claude_compaction_warnings(
        self,
        lane: Lane,
        s: dict[str, Any],
        snap: PaneSnapshot,
    ) -> str:
        """Observe Claude post-compaction state and emit once-per-threshold warnings without spamming."""
        if snap.agent is None:
            return ""
        state = self.tmux.claude_compaction_state(snap.agent, state_root_dir=self.repo_root)
        if state is None:
            return " compactions=unknown"
        s["claude_compactions"] = state.compaction_count
        s["post_compact_base_tokens"] = state.last_post_compact_base_tokens
        base_label = (
            str(state.last_post_compact_base_tokens)
            if state.last_post_compact_base_tokens is not None
            else "unknown"
        )
        extra = f" compactions={state.compaction_count} post_compact_base={base_label}"
        base_limit, backstop_limit = self._claude_warning_thresholds()
        warned: list[str] = s.setdefault("post_compact_warnings", [])
        session_epoch = s.get("watch_since") or iso(self.now())

        if (
            base_limit is not None
            and state.last_post_compact_base_tokens is not None
            and state.last_post_compact_base_tokens > base_limit
            and "post_compact_base" not in warned
        ):
            warned.append("post_compact_base")
            stamp = iso(self.now())
            self.log(
                f"{lane.name} watch: post-compaction base warning "
                f"({state.last_post_compact_base_tokens} > {base_limit})"
            )
            self.send(
                "claude-cto",
                f"CTO-ALERT {stamp}: {lane.name} post-compaction base is "
                f"{state.last_post_compact_base_tokens} tokens (provisional threshold {base_limit}; "
                f"compactions={state.compaction_count}, pre_tokens={state.last_compact_pre_tokens}). "
                "Warning only; compaction and handoff rules unchanged.",
                f"post-compact-base-{lane.name}-{session_epoch}",
                ALERT,
            )

        if (
            backstop_limit is not None
            and state.compaction_count is not None
            and state.compaction_count >= backstop_limit
            and "compact_count_backstop" not in warned
        ):
            warned.append("compact_count_backstop")
            stamp = iso(self.now())
            self.log(
                f"{lane.name} watch: compact_count_backstop warning "
                f"({state.compaction_count} >= {backstop_limit})"
            )
            self.send(
                "claude-cto",
                f"CTO-ALERT {stamp}: {lane.name} compaction count reached {state.compaction_count} "
                f"(compact_count_backstop={backstop_limit}; post_compact_base={base_label}). "
                "Warning only; compaction and handoff rules unchanged.",
                f"compact-count-backstop-{lane.name}-{session_epoch}",
                ALERT,
            )
        return extra

    def _watch(
        self, lane: Lane, st: dict[str, Any], s: dict[str, Any], text: str, pct: int | None, snap: PaneSnapshot
    ) -> None:
        retry_due = bool(s.get("relaunch_retry"))  # set on an earlier tick; a refusal seen now waits for the next
        if snap.agent is not None:
            for key in (
                "relaunch_watch",
                "relaunch_id",
                "relaunch_hold",
                "relaunch_retry",
                "relaunch_retry_pane",
                "relaunch_retried",
            ):
                s.pop(key, None)
            s.pop("predecessor_scope", None)
            s.pop("exit_evidence", None)
        else:
            self._watch_launcher_exit(lane, s, text, snap)
        if snap.agent is None:
            self.log(f"{lane.name} watch: agent not running in session {lane.session}")
            if retry_due and s.get("relaunch_retry_pane") != snap.pane:
                # A person replaced the pane since the refusal: that pane is theirs, not the failed launch's.
                s.pop("relaunch_retry", None)
                s.pop("relaunch_retry_pane", None)
                self.log(f"{lane.name} watch: pane replaced since the launcher's refusal; pending retry cancelled")
            elif retry_due and not snap.busy:
                self.log(f"{lane.name} watch: retrying the relaunch once after the launcher's single-instance refusal")
                self._relaunch(lane, st, s, None, snap)
            return
        new_session = (s.get("agent_id"), s.get("pane_id")) != (snap.agent, snap.pane)
        if new_session:
            # A new agent process (or pane) is a new session: earlier HANDOFF-DONE posts and compactions were
            # its predecessor's.
            self._start_watch(lane, s)
            s.pop("compactions", None)
            s.pop("claude_compactions", None)
            s.pop("post_compact_base_tokens", None)
            s.pop("post_compact_warnings", None)
            s.pop("last_pct", None)
        extra = ""
        if lane.kind == "claude":
            extra = self._check_claude_compaction_warnings(lane, s, snap)
        elif lane.kind == "codex":
            s.pop("last_pct", None)
            s["compactions"] = None
            try:
                s["compactions"] = self.tmux.codex_compactions(snap.agent)
            except TelemetryUnavailable as exc:
                extra = f" compactions=unknown ({exc})"
            else:
                extra = f" compactions={s['compactions']}"
            extra += f" compacting_now={'Compacting context' in text}"
        self.log(f"{lane.name} watch ctx_pct={pct}{extra}")
        pane_done = self._pane_done(s, done_lines(text), snap)
        if pane_done or (not new_session and self._posted(lane, s, s["watch_since"])):
            self.log(f"{lane.name} watch: HANDOFF-DONE seen before the prompt -> handoff (done)")
            self._enter_handoff(s, pct, done=True)
            self._record_scope(lane, st, s, snap, pct)
            return
        if lane.kind == "claude":
            due = pct is not None and pct >= self.setting("claude_handoff_pct")
        else:
            compactions = s.get("compactions")
            due = (
                compactions is not None
                and compactions >= self.setting("codex_max_compactions")
                and "Compacting context" not in text
            )
        if not due or self._human(lane):
            return
        self._enter_handoff(s, pct, done=False)
        self._nudge(lane, s, pct)
        self.log(f"{lane.name} watch -> handoff: HANDOFF NOW {'sent' if s['nudges'] else 'withheld'}")
        self._record_scope(lane, st, s, snap, pct)

    def _predecessor_remains(self, s: dict[str, Any], snap: PaneSnapshot) -> str | None:
        """Why the predecessor may still be running after a relaunch, or None when nothing of it remains.

        Called with no agent in the pane. Its recorded scope, when the relaunch ended one, must be
        inactive too; an unreadable scope state counts as remaining.
        """
        if snap.busy:
            return "the pane still runs a process"
        unit = s.get("predecessor_scope")
        if unit:
            try:
                if self.tmux.scope_active(unit):
                    return f"scope {unit} is still active"
            except TelemetryUnavailable as exc:
                return f"scope state unknown ({exc})"
        return None

    def _watch_launcher_exit(self, lane: Lane, s: dict[str, Any], text: str, snap: PaneSnapshot) -> None:
        """Alert once when the launcher a relaunch started has exited non-zero.

        The relaunch records its timestamp and occurrence ID; the pane script
        tags the exit status with that ID. A non-zero exit keeps ``relaunch_hold``
        so the same failure is never relaunched in a loop. An agent appearing
        clears the watch, ID and hold. The one exception is the launcher's
        single-instance refusal while no predecessor process remains: it is
        retried once, on the next tick (``relaunch_retry``), and ``relaunch_retried``
        makes a second refusal an ordinary failure.
        """
        started = s.get("relaunch_watch")
        if not started:
            return
        rc, tail = launcher_exit(text, s.get("relaunch_id"))
        if rc is None:
            if self._seconds_since(started) > RELAUNCH_SETTLE_SECONDS:
                s.pop("relaunch_watch", None)
                s.pop("relaunch_id", None)
                self.log(f"{lane.name} watch: no launcher exit within {RELAUNCH_SETTLE_SECONDS}s of relaunch")
            return
        s.pop("relaunch_watch", None)
        occurrence = s.pop("relaunch_id")
        if rc == 0:
            self.log(f"{lane.name} watch: relaunched launcher exited rc=0")
            return
        if rc == SINGLE_INSTANCE_RC and SINGLE_INSTANCE_REFUSAL_RE.search(tail) and not s.get("relaunch_retried"):
            remains = self._predecessor_remains(s, snap)
            if remains is None:
                s["relaunch_retry"] = True
                s["relaunch_retry_pane"] = snap.pane  # the retry belongs to this pane only
                s["relaunch_retried"] = True
                self.log(
                    f"{lane.name} watch: relaunched launcher refused (single instance) with no predecessor "
                    "process remaining; relaunch retried once next tick"
                )
                return
            self.log(f"{lane.name} watch: single-instance refusal and the predecessor may remain: {remains}")
        s["relaunch_hold"] = rc
        self.log(f"{lane.name} watch: relaunched launcher exited rc={rc}; alerting once, no relaunch loop")
        self.send(
            "claude-cto",
            f"CTO-ALERT {iso(self.now())}: {lane.name} launcher exited rc={rc} after relaunch; "
            f"pane left as is (no relaunch loop). stderr tail: {tail or '(none captured)'}",
            # Keyed on the relaunch occurrence: a fixed key makes the Fleet plane
            # refuse the next, differently timestamped alert for the same lane and rc.
            f"launcher-exit-{lane.name}-{rc}-{occurrence}",
            ALERT,
        )

    def _idle(self, lane: Lane, text: str) -> bool:
        tail = "\n".join(text.splitlines()[-8:])
        if lane.kind == "claude":
            return CLAUDE_BUSY_RE.search(tail) is None
        return "Ready" in tail and "Working" not in tail

    def _answer_exit_dialog(
        self, lane: Lane, st: dict[str, Any], text: str, pct: int | None, snap: PaneSnapshot, *, recorded: bool
    ) -> bool:
        """Handle a visible Claude exit dialog, deferring if either guard refuses.

        Answering ends the agent, so an agent whose scope is not recorded (``recorded`` False) is held instead.
        """
        if lane.kind != "claude" or not exit_dialog_open(text):
            return False
        s = st[lane.session]
        if not recorded:
            self._hold_unknown(lane, s, "the agent's scope could not be recorded, so the exit dialog was not answered")
            return True
        dialog = _dialog_lines(text)

        def recheck() -> str | None:
            if self._human(lane) or not self._unchanged(lane, snap, "the exit-dialog answer", pct):
                return "human or changed pane"
            if _dialog_lines(self.tmux.capture(lane.target)) != dialog:
                return "dialog changed"
            return None

        # A guard restart during the pause must not append /exit to a stray digit.
        # Never try to erase it: the prompt may now contain a person's input.
        pending = s.get("exit_answer_pending")
        s["exit_answer_pending"] = True
        self.checkpoint(st)
        try:
            if recheck() is not None:
                outcome = "write_withheld"
            else:
                outcome = self.tmux.type_line(lane.target, "1", before_enter=recheck, guard_pane_flags=True)
        except (TelemetryUnavailable, subprocess.SubprocessError, OSError) as exc:
            outcome = f"unavailable ({type(exc).__name__})"
        if outcome == "sent" or (outcome == "write_withheld" and not pending):
            s.pop("exit_answer_pending", None)
        if outcome == "sent":
            self.log(f"{lane.name} handoff ctx_pct={pct}: exit dialog -> chose Exit and stop tasks")
        elif outcome != "write_withheld":
            self.log(f"{lane.name} handoff ctx_pct={pct}: exit answer {outcome}, possible partial input left alone")
        return True

    def _handoff(
        self, lane: Lane, st: dict[str, Any], s: dict[str, Any], text: str, pct: int | None, snap: PaneSnapshot
    ) -> None:
        waited = int(self._seconds_since(s.get("since")))
        change = ""
        if s.get("pane_id") != snap.pane:
            change = f"pane changed {s.get('pane_id')} -> {snap.pane}"
        elif snap.agent is not None and s.get("agent_id") != snap.agent:
            change = f"agent changed {s.get('agent_id')} -> {snap.agent}"
        if change:
            # A different pane or agent (a human relaunch, or a reused pid with a new start time) is a new
            # session: its predecessor's HANDOFF-DONE, exit attempts, timers and relaunch must not reach it.
            self.log(f"{lane.name} handoff ctx_pct={pct}: {change}; handoff state reset -> watch")
            st[lane.session] = {
                **{key: s[key] for key in ("last_handoff", "last_pct_at_trigger") if key in s},
                "phase": "watch",
                "agent_id": snap.agent,
                "pane_id": snap.pane,
                "done_marks": done_lines(text),
            }
            self._start_watch(lane, st[lane.session])
            return
        floor = s.get("done_floor") or s["since"]
        if snap.agent is None:
            s["done_seen"] = bool(s.get("done_seen")) or self._posted(lane, s, floor)
            if not s["done_seen"]:
                self.log(f"{lane.name} handoff ctx_pct={pct}: agent gone without HANDOFF-DONE; no relaunch")
                self._stall_alert(lane, s, waited)
                return
            if snap.busy:
                # Respawning now would kill the launcher's own exit path (lease release, handoff writes).
                self.log(f"{lane.name} handoff ctx_pct={pct}: agent gone, launcher still exiting; relaunch next tick")
                return
            self._relaunch(lane, st, s, pct, snap)
            return
        recorded = self._record_scope(lane, st, s, snap, pct)
        tail = ""
        if s.get("quit_sent") and lane.kind == "claude":
            redacted = redact_text(text) or ""
            tail = " | ".join(line.strip() for line in redacted.rstrip().splitlines()[-RELAUNCH_TAIL_LINES:])
            tail = tail[-ALERT_DETAIL_CHARS:]
            self.log(
                f"{lane.name} handoff ctx_pct={pct}: agent survived /exit attempt {s.get('quit_attempts', 0)}; "
                f"pane tail: {tail or '(none captured)'}"
            )
        if s.get("anchor_blocked"):
            self.log(f"{lane.name} handoff ctx_pct={pct}: handoff cannot meet the anchor check; pane left as is")
            return
        pane_done = self._pane_done(s, done_lines(text), snap)
        done = bool(s.get("done_seen")) or pane_done or self._posted(lane, s, floor)
        s["done_seen"] = done
        idle = self._idle(lane, text)
        # After two swallowed exits an idle, completed handoff takes the guarded
        # relaunch path even if an exit dialog remains on screen.
        force_exit = lane.kind == "claude" and done and idle and int(s.get("quit_attempts", 0)) >= 2
        if force_exit and question_open(text):
            force_exit = self._posted(lane, s, floor)
        if not force_exit and self._answer_exit_dialog(lane, st, text, pct, snap, recorded=recorded):
            return
        if s.get("exit_answer_pending"):
            if self._claude_wake_idle(text):
                s.pop("exit_answer_pending")
            elif not (done and _dialog_lines(text)):
                # Only a completed handoff behind a dialog can still progress without keys.
                self._stall_alert(lane, s, waited)
                return
        quit_due = (
            lane.kind == "claude"
            or not s.get("quit_sent")
            or self._seconds_since(s.get("quit_sent")) >= self.setting("quit_retry_seconds")
        )
        if done and idle and quit_due and not self._human(lane):
            if not self._anchor_gate(lane, s, text):
                return
            if force_exit:
                self._relaunch(lane, st, s, pct, snap)
                if st.get(lane.session) is not s:
                    self.send(
                        "claude-cto",
                        f"CTO-ALERT {iso(self.now())}: {lane.name} survived two /exit attempts after "
                        f"HANDOFF-DONE; idle agent ended through the relaunch path. "
                        f"Pane tail: {tail or '(none captured)'}",
                        f"failed-exit-{lane.name}-{s['since']}",
                        ALERT,
                    )
                else:
                    self._stall_alert(lane, s, waited)
                return
            command = "/exit" if lane.kind == "claude" else "/quit"
            if not recorded:
                # The ordinary relaunch waits for this agent's scope, so it must be on disk before the agent exits.
                # Without the record no exit is sent, so the hold must alert, or the lane would stall in silence.
                self._hold_unknown(lane, s, f"the agent's scope could not be recorded, so no {command} was sent")
                return
            if not self._unchanged(lane, snap, command, pct):
                return
            # A question replacing the dialog still counts as a withheld exit. Never
            # submit the partial answer, even if the question closes during this tick.
            if s.get("exit_answer_pending") or not self._type_message(lane, command, command):
                # Counts as a swallowed exit, so the second one leads to the forced relaunch, which types nothing.
                s["quit_attempts"] = int(s.get("quit_attempts", 0)) + 1
                return
            s["quit_sent"] = iso(self.now())
            s["quit_attempts"] = int(s.get("quit_attempts", 0)) + 1
            self.log(
                f"{lane.name} handoff ctx_pct={pct}: HANDOFF-DONE seen, pane idle -> {command} sent "
                f"(attempt {s['quit_attempts']})"
            )
            if lane.kind == "claude":
                while self._exit_poll_remaining > 0:
                    started = self.tmux.monotonic()
                    delay = 0.0
                    try:
                        if self.tmux.snapshot(lane.target, "claude").agent is None:
                            break
                        remaining = self._exit_poll_remaining - (self.tmux.monotonic() - started)
                        if remaining <= 0:
                            break
                        delay = min(1, remaining)
                        self.tmux.sleep(delay)
                        if self.tmux.monotonic() - started >= self._exit_poll_remaining:
                            break
                        dialog = self.tmux.capture(lane.target)
                        if self.tmux.monotonic() - started >= self._exit_poll_remaining:
                            break
                        if self._answer_exit_dialog(lane, st, dialog, pct, snap, recorded=recorded):
                            break
                    finally:
                        # One run shares this budget, including time spent reading telemetry.
                        self._exit_poll_remaining -= max(delay, self.tmux.monotonic() - started)
            return
        renudge_due = self._seconds_since(s.get("last_nudge")) >= self.setting("handoff_renudge_seconds")
        if not done and renudge_due and not self._human(lane):
            before = int(s.get("nudges", 0))
            self._nudge(lane, s, pct)
            if int(s.get("nudges", 0)) > before:
                self.log(f"{lane.name} handoff ctx_pct={pct}: HANDOFF NOW re-sent (reminder {s['nudges']})")
            else:
                self._stall_alert(lane, s, waited)
            return
        self.log(
            f"{lane.name} handoff ctx_pct={pct} waited={waited}s done={done} idle={idle} "
            f"quit_sent={s.get('quit_sent')} nudges={s.get('nudges', 0)}"
        )
        self._stall_alert(lane, s, waited)

    def _stall_alert(self, lane: Lane, s: dict[str, Any], waited: int) -> None:
        if waited > self.setting("handoff_alert_seconds") and not s.get("alerted"):
            self.send(
                "claude-cto",
                f"CTO-ALERT {iso(self.now())}: {lane.name} handoff still incomplete {waited}s after HANDOFF NOW; "
                f"no forced kill. Check tmux session {lane.session}",
                f"handoff-alert-{lane.name}-{iso(self.now())}",
                ALERT,
            )
            s["alerted"] = True

    def _record_scope(self, lane: Lane, st: dict[str, Any], s: dict[str, Any], snap: PaneSnapshot, pct: int | None) -> bool:
        """Checkpoint the live agent's driver scope with its pid and start time; False when that is not possible.

        The ordinary relaunch happens after the agent is gone, when its cgroup can no longer be
        read, so the evidence is taken while it runs and saved before anything ends it (#12569).
        The scope is trusted only if the agent ``<pid>@<start>`` is still in the process table after
        the cgroup read, so a reused pid never lends another process's scope. ``exit_evidence`` is
        ``{"agent": ..., "scope": unit or None}`` (None: the agent is in no driver scope). A save
        that fails raises and leaves nothing recorded.
        """
        agent = snap.agent
        if agent is None:
            return False
        evidence = s.get("exit_evidence")
        if isinstance(evidence, dict) and evidence.get("agent") == agent:
            return True
        try:
            unit = self.tmux.agent_scope(agent, strict=True)
            if not self.tmux.process_exists(agent):
                raise TelemetryUnavailable(f"agent {agent} exited or its pid was reused while its scope was read")
        except TelemetryUnavailable as exc:
            self.log(f"{lane.name} handoff ctx_pct={pct}: agent scope not recorded ({exc}); retry next tick")
            return False
        s["exit_evidence"] = {"agent": agent, "scope": unit}
        try:
            self.checkpoint(st)
        except BaseException:
            s.pop("exit_evidence", None)
            raise
        s.pop("relaunch_held_since", None)  # an earlier failed read no longer ages a later hold
        return True

    def _hold_unknown(self, lane: Lane, s: dict[str, Any], reason: str) -> None:
        """Hold an ordinary relaunch whose predecessor scope is unknown; alert once the hold passes the bound."""
        held = s.setdefault("relaunch_held_since", iso(self.now()))
        waited = self._seconds_since(held)
        if waited >= UNKNOWN_SCOPE_ALERT_SECONDS:
            self._predecessor_alert(lane, s, f"{reason}, held {int(waited)}s")
        else:
            self.log(f"{lane.name} relaunch held: {reason}; no respawn, retry next tick")

    def _predecessor_alert(self, lane: Lane, s: dict[str, Any], reason: str) -> None:
        """Alert claude-cto once per handoff phase that a relaunch is held because the predecessor is not gone."""
        self.log(f"{lane.name} relaunch held: {reason}; no respawn, retry next tick")
        if s.get("predecessor_alerted"):
            return
        s["predecessor_alerted"] = True
        stamp = iso(self.now())
        self.send(
            "claude-cto",
            f"CTO-ALERT {stamp}: {lane.name} relaunch held, nothing respawned: {reason}. The successor's "
            f"single-instance check would refuse while the predecessor runs. Check tmux session {lane.session}",
            f"relaunch-held-{lane.name}-{s.get('since') or stamp}",
            ALERT,
        )

    def _end_predecessor(
        self, lane: Lane, st: dict[str, Any], s: dict[str, Any], snap: PaneSnapshot, pct: int | None
    ) -> tuple[PaneSnapshot, str | None] | None:
        """End a live predecessor and wait until it is really gone; None means nothing may be respawned.

        A live agent (forced relaunch after two swallowed exits) is ended through its ``lu-driver``
        scope, read from its cgroup: stopping the scope takes the agent and its background tasks with
        it. The scope is recorded in ``predecessor_scope`` and saved (``checkpoint``) before the stop,
        because an empty pane does not prove it is gone: background tasks can keep it active after the
        agent exits, so a later tick (and a pending single-instance retry) holds for the recorded scope
        too, even when the service timeout ends this pass before the end-of-run save. A save that fails
        raises, so nothing is stopped without its record. The respawn
        follows only once that scope is inactive, the agent's pid and start time are out of the process
        table and the pane's launcher has exited, the state the successor's single-instance check
        needs. That takes seconds, so the wait ends at an absolute deadline,
        ``PREDECESSOR_EXIT_SECONDS`` after the stop, however long each telemetry call takes; a call
        that itself hangs raises ``TelemetryUnavailable`` through the runner's timeout and ends the
        tick without a respawn. On expiry, or when the scope cannot be identified, the guard alerts
        and leaves the pane as it is. Returns the pane snapshot taken once the predecessor is gone,
        and the scope that held it.
        """
        ordinary, watched = False, snap.agent
        if snap.agent is not None:
            unit = self.tmux.agent_scope(snap.agent)
            if not self.tmux.process_exists(snap.agent):
                # A pid is only unique while its process lives: the cgroup just read may be another process's.
                self.log(
                    f"{lane.name} relaunch ctx_pct={pct}: agent {snap.agent} exited or its pid was reused while "
                    "its scope was read; nothing recorded or stopped, retry next tick"
                )
                return None
            if unit is None:
                self._predecessor_alert(
                    lane, s, f"agent {snap.agent} is not in a lu-driver scope, so it cannot be ended safely"
                )
                return None
            s["predecessor_scope"] = unit
            self.checkpoint(st)
        else:
            unit = s.get("predecessor_scope")
            if not unit:
                # The ordinary relaunch: the agent exited by itself, so only the evidence taken while it ran
                # says which scope it held (#12569). No evidence is a hold, never a pass.
                evidence = s.get("exit_evidence")
                if not isinstance(evidence, dict) or not evidence.get("agent") or "scope" not in evidence:
                    self._hold_unknown(lane, s, "no scope was recorded for the agent that exited")
                    return None
                ordinary, watched, unit = True, evidence["agent"], evidence["scope"]
        try:
            return self._wait_for_scope(lane, s, snap, pct, unit, watched, stop=not ordinary)
        except TelemetryUnavailable as exc:
            if not ordinary:
                raise
            self._hold_unknown(lane, s, f"scope state unknown ({exc})")
            return None

    def _wait_for_scope(
        self,
        lane: Lane,
        s: dict[str, Any],
        snap: PaneSnapshot,
        pct: int | None,
        unit: str | None,
        watched: str | None,
        *,
        stop: bool,
    ) -> tuple[PaneSnapshot, str | None] | None:
        """Wait until ``unit`` is inactive, ``watched`` (``<pid>@<start>``) is gone and the launcher has exited.

        ``stop`` first queues the stop of an active scope (the forced relaunch); the ordinary relaunch
        only waits, because the agent left by itself and its leftover tasks are not ours to kill. A
        ``unit`` of None (the agent was in no driver scope) skips the systemd calls, not the identity wait.
        """
        if not stop and not (unit and self.tmux.scope_active(unit)) and not (watched and self.tmux.process_exists(watched)):
            return snap, unit  # already gone: the caller's own re-check of this snapshot guards the respawn
        deadline = self.tmux.monotonic() + PREDECESSOR_EXIT_SECONDS
        if stop and self.tmux.scope_active(unit):
            if not self._unchanged(lane, snap, f"stopping scope {unit}", pct):
                return None
            stopped = self.tmux.stop_scope(unit)
            self.log(
                f"{lane.name} relaunch ctx_pct={pct}: stop scope {unit} rc={stopped.returncode} "
                f"{(stopped.stderr or '').strip()[-120:]}"
            )
        while True:
            fresh = self.tmux.snapshot(lane.target, AGENT_COMMANDS[lane.kind])
            if fresh.pane != snap.pane or fresh.agent not in (None, snap.agent):
                self.log(
                    f"{lane.name} relaunch ctx_pct={pct}: pane or agent replaced while waiting for the predecessor "
                    f"(pane {snap.pane} -> {fresh.pane}, agent {snap.agent} -> {fresh.agent}); nothing respawned"
                )
                return None
            if unit and self.tmux.scope_active(unit):
                remaining = f"scope {unit} is still active"
            elif (watched is not None and self.tmux.process_exists(watched)) or fresh.agent is not None:
                remaining = f"agent {watched or fresh.agent} is still running"
            elif fresh.busy:
                remaining = "the launcher is still exiting"
            else:
                return fresh, unit
            if self.tmux.monotonic() >= deadline:
                self._predecessor_alert(
                    lane, s, f"{remaining} {PREDECESSOR_EXIT_SECONDS}s after the {'scope stop' if stop else 'agent exit'}"
                )
                return None
            self.tmux.sleep(1)

    def _relaunch(self, lane: Lane, st: dict[str, Any], s: dict[str, Any], pct: int | None, snap: PaneSnapshot) -> None:
        if self._human(lane):
            return
        try:
            plan = launch_plan(lane, repo_root=self.repo_root, local=self.local)
        except LaneConfigError as exc:
            self.log(f"{lane.name} relaunch refused ctx_pct={pct}: {exc}; pane left as is, retry next tick")
            return
        ended = self._end_predecessor(lane, st, s, snap, pct)
        if ended is None:
            return
        settled, unit = ended
        # The wait can be long enough for a person to start typing: ask again before the respawn.
        if settled is not snap and self._human(lane):
            return
        if not self._unchanged(lane, settled, "respawn-pane -k", pct):
            return
        env_args = [arg for key, value in sorted(plan.env.items()) for arg in ("-e", f"{key}={value}")]
        occurrence = uuid.uuid4().hex
        env_args.extend(("-e", f"{RELAUNCH_ID_ENV}={occurrence}"))
        result = self.tmux.tmux("respawn-pane", "-k", "-t", lane.target, "-c", plan.cwd, *env_args, *plan.pane_argv())
        self.log(
            f"{lane.name} relaunch ctx_pct={pct}: respawn-pane rc={result.returncode} "
            f"source={'local-wrapper' if plan.wrapper else 'generic'} {(result.stderr or '').strip()[-200:]}"
        )
        if result.returncode != 0:
            return
        # Drop scrollback; visible predecessor lines may remain in later captures.
        self.tmux.tmux("clear-history", "-t", lane.target)
        stamp = iso(self.now())
        st[lane.session] = {
            "phase": "watch",
            "watch_since": stamp,
            "last_handoff": stamp,
            "last_pct_at_trigger": s.get("pct_at_trigger"),
            "relaunch_watch": stamp,
            "relaunch_id": occurrence,
            # What the single-instance retry needs: the scope this relaunch ended, and whether it already retried.
            "predecessor_scope": unit or s.get("predecessor_scope"),
            "relaunch_retried": bool(s.get("relaunch_retried")),
        }
        if isinstance(s.get("exit_evidence"), dict):  # the single-instance retry needs it too
            st[lane.session]["exit_evidence"] = s["exit_evidence"]

    def run(self, st: dict[str, Any], only: list[str] | None = None) -> None:
        self._exit_poll_remaining = 10.0
        for lane in self.registry.lanes:
            if only and lane.session not in only and lane.name not in only:
                continue
            try:
                self.tick(lane, st)
            except Exception as exc:  # one lane must not block the others
                self.log(f"{lane.name} error {type(exc).__name__}: {exc}")


# ---- state, log, Fleet Comms ------------------------------------------------
def default_state_dir(environ: dict[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    if env.get(STATE_ENV):
        return Path(env[STATE_ENV])
    base = env.get("XDG_STATE_HOME") or str(Path(env.get("HOME", "~")).expanduser() / ".local" / "state")
    return Path(base) / "learn-ukrainian" / "context-guard"


def load_state(path: Path) -> dict[str, Any]:
    try:
        data = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(path: Path, state: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def sessions_in_handoff(state: dict[str, Any]) -> list[str]:
    """Sessions in the handoff phase; keep-alive nudges must skip them."""
    return sorted(name for name, s in state.items() if isinstance(s, dict) and s.get("phase") == "handoff")


def file_logger(path: Path) -> Callable[[str], None]:
    def log(message: str) -> None:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"{iso(utcnow())} {message}\n")

    return log


def comms_reader(db: Path | None, log: Callable[[str], None]) -> Callable[[str, str], set[str] | None]:
    def handoff_posts(sender: str, since: str) -> set[str] | None:
        """Return matching message IDs, distinguishing an empty result from an unavailable read."""
        if db is None:
            return None
        # A lane may post as its codex-* or claude-* name.
        names = (sender, sender.replace("codex-", "claude-", 1), sender.replace("claude-", "codex-", 1))
        try:
            with contextlib.closing(open_readonly(db, timeout=10)) as con:
                rows = con.execute(
                    "select message_id, body_inline from comms_messages where sender in (?, ?, ?) and created_at>=? "
                    "and body_inline like '%HANDOFF-DONE%'",
                    (*names, since),
                ).fetchall()
        except sqlite3.Error as exc:
            log(f"comms read error {exc}")
            return None
        return {mid for mid, body in rows if isinstance(mid, str) and mid and isinstance(body, str) and done_lines(body)}

    return handoff_posts


def unread_reader(plane_root: Path | None, log: Callable[[str], None]) -> Callable[[str], int | None]:
    """Read-only count of open unread Fleet Comms deliveries for ``recipient``, or None when unknown."""

    def unread_count(recipient: str) -> int | None:
        if plane_root is None:
            return None
        try:
            from lu_machinery.fleet_comms.authority import pending_delivery_snapshot

            snap = pending_delivery_snapshot(recipient, root=plane_root, limit=1)
        except Exception as exc:
            log(f"unread count error {type(exc).__name__}: {exc}")
            return None
        if snap.get("probe") != "ok":
            log(f"unread count unknown ({snap.get('reason') or 'unknown'})")
            return None
        count = snap.get("count")
        return count if type(count) is int and count >= 0 else None

    return unread_count


def _unsettled_seat_tasks(tasks_dir: Path, state_path: Path) -> list[dict[str, Any]] | None:
    """Skip only files seat-wait verified as irrelevant or already reported. None requests a strict scan."""
    from lu_machinery.fleet_comms.seat_wait import (
        WorkerWatcherError,
        _is_seat_worker,
        _read_strict_task_file,
        _WorkerWatcher,
    )
    from lu_machinery.orchestration.dispatch_admission import scan_record_candidates
    from lu_machinery.orchestration.task_record_store import task_archive_lock

    try:
        stamp = state_path.stat()
        data = json_depth.loads(state_path.read_text(encoding="utf-8"), max_depth=_WORKER_STATE_MAX_DEPTH)
        if not isinstance(data, dict) or data.get("version") != 2:
            return None
        known = _WorkerWatcher._parse_fingerprints(data.get("settled_fingerprints"))
        if not known:
            return None
        watched = {key[0] for key in _WorkerWatcher._parse_pairs(data.get("watched"), field="watched")}
        _WorkerWatcher._parse_pairs(data.get("reported"), field="reported")
        tasks = []
        with task_archive_lock(tasks_dir):
            for path in scan_record_candidates(tasks_dir):
                info = path.lstat()
                # The watcher stamp lacks ctime. A same-size edit can restore mtime.
                if (stat.S_ISREG(info.st_mode) and info.st_ctime_ns <= stamp.st_mtime_ns
                        and path.stem not in watched
                        and known.get(path.name) == (info.st_ino, info.st_mtime_ns, info.st_size)):
                    continue
                task, existed = _read_strict_task_file(path)
                if not existed:
                    return None
                if task is not None and _is_seat_worker(task):
                    tasks.append(task)
        # If seat-wait replaced its history, the earlier skips may no longer be valid.
        current = state_path.stat()
        return tasks if os.path.samestat(current, stamp) and current.st_ctime_ns == stamp.st_ctime_ns else None
    except (OSError, ValueError, WorkerWatcherError):
        return None


def seat_work_reader(plane_root: Path | None, log: Callable[[str], None]) -> Callable[[], SeatWork]:
    """Count direct CTO tasks in the hot store, read-only.

    ``seat-wait`` records each settled task it has returned to the seat; a settled
    task missing from that record is still waiting for the seat. Without the
    record (``seat-wait`` never ran here) the settled count is unknown.
    """

    def seat_work() -> SeatWork:
        if plane_root is None:
            return SeatWork()
        try:
            from lu_machinery.dispatcher import store
            from lu_machinery.fleet_comms.seat_wait import _is_seat_worker, _worker_state_path, _WorkerWatcher

            tasks_dir = store.tasks_dir()
            state_path = _worker_state_path(plane_root, CTO_INBOX_RECIPIENT, tasks_dir)
            tasks = _unsettled_seat_tasks(tasks_dir, state_path)
            if tasks is None:
                tasks = store.strict_task_inventory(include_archive=False, match_record=_is_seat_worker)
            live = sum(task.get("status") in store.ACTIVE for task in tasks)
            # Read the record after the tasks: a report made in between is then never counted as waiting.
            try:
                raw = state_path.read_text(encoding="utf-8")
            except FileNotFoundError:
                log("seat work: no seat-wait record; settled count unknown")
                return SeatWork(live=live)
            reported = {(task_id, nonce) for task_id, nonce in json_depth.loads(raw, max_depth=_WORKER_STATE_MAX_DEPTH)["reported"]}
            # seat-wait never reports a task without a run nonce, so counting one would wake the seat forever.
            settled = {_WorkerWatcher._task_key(task) for task in tasks if task.get("status") in store.TERMINAL}
            return SeatWork(settled=len(settled - reported - {None}), live=live)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
            # Unknown is never a reason to wake, and never stops the mail wake.
            log(f"seat work unknown ({type(exc).__name__})")
            return SeatWork()

    return seat_work


def cto_lane_paused() -> bool:
    """Whether the operator's ``cto`` lane pause is active. An unreadable pause counts as active."""
    from lu_machinery.host_context import HostContext, HostContextError, load_host_context
    from lu_machinery.orchestration.cto_start_probe import pause_remaining

    try:
        ctx = load_host_context(role="state")
        return isinstance(ctx, HostContext) and pause_remaining(ctx) > 0
    except (HostContextError, OSError, ValueError):
        return True


def owner_email_sender(log: Callable[[str], None]) -> Callable[[str, str, str], str]:
    """Send one plain-word owner email through ``StandaloneEmailNotifier`` (never retries unconfirmed DATA)."""

    def send_owner(subject: str, body: str, key: str) -> str:
        try:
            from lu_machinery.fleet_comms.notify import RenderedExternalAlert, StandaloneEmailNotifier

            notifier = StandaloneEmailNotifier()
            if not notifier.is_configured():
                log("owner email skipped: owner_email_unconfigured")
                return "failed"
            receipt = notifier.send(
                alert=RenderedExternalAlert(subject=subject, body=body),
                case_ref=f"SIG-{secrets.token_hex(6).upper()}",
                idempotency_key=key,
            )
        except (ImportError, OSError, RuntimeError, ValueError) as exc:
            log(f"owner email failed {type(exc).__name__}: {exc}")
            return "failed"
        if receipt.ok:
            log(f"owner email ok {receipt.receipt_id}")
            return "sent"
        if receipt.error == "smtp_unconfirmed":
            log("owner email unconfirmed (smtp_unconfirmed); not retrying to avoid duplicate mail")
            return "unconfirmed"
        log(f"owner email failed ({receipt.error or 'unknown'})")
        return "failed"

    return send_owner


def fleet_sender(identity: str, log: Callable[[str], None]) -> Callable[[str, str, str, str], bool]:
    """Publish one guard message as ``identity``; ``kind`` is ``HANDOFF_REQUEST`` or ``ALERT``. False: not sent."""

    def send(recipient: str, body: str, key: str, kind: str) -> bool:
        try:
            from lu_machinery.fleet_comms.authority import AuthorityService

            service = AuthorityService(root=None)
            if kind != ALERT:
                raise ValueError(f"unknown guard message kind {kind!r}")
            message = service.publish_message(
                sender=identity,
                recipients=(recipient,),
                body=body,
                kind=kind,
                correlation_id=key,
                idempotency_key=key,
            )
            log(f"send {recipient} ok {message.message_id}")
            return True
        except Exception as exc:  # a Fleet outage must not stop the pane-side handoff
            log(f"send {recipient} failed {type(exc).__name__}: {exc}")
            return False

    return send


def comms_db(log: Callable[[str], None]) -> Path | None:
    """The Fleet Comms store of this checkout's plane (anchored at the primary checkout)."""
    try:
        from lu_machinery.fleet_comms.paths import default_plane_root

        return default_plane_root(repo_root=state_root()) / "comms.sqlite3"
    except Exception as exc:  # the pane-side HANDOFF-DONE check still works without Fleet
        log(f"comms plane unresolved {type(exc).__name__}: {exc}")
        return None


@contextlib.contextmanager
def single_run(lock_path: Path) -> Iterator[bool]:
    with lock_path.open("a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Hand tmux driver lanes to a fresh session at the context threshold (one tick per run).\n"
            "Run from learn-ukrainian-context-guard.timer every 5 minutes; run by hand to check one lane."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            f"  .venv/bin/python -m {_MACHINERY}.ops.context_guard tick\n"
            f"  .venv/bin/python -m {_MACHINERY}.ops.context_guard tick --lane infra-muse\n"
            f"  .venv/bin/python -m {_MACHINERY}.ops.context_guard handoff-sessions\n"
            "Outputs: tick types into lane panes, posts to Fleet Comms, respawns exited lanes, and writes\n"
            "  state.json and guard.log under the state directory; handoff-sessions prints a JSON list.\n"
            "Exit codes: 0 done (or another tick holds the lock); 1 invalid lane data; 2 invalid arguments.\n"
            f"Related: {_MACHINERY}/config/driver_lanes.json, packaging/systemd/learn-ukrainian-context-guard.timer,\n"
            "  docs/runbooks/maintenance-window.md, issue #10814."
        ),
    )
    parser.add_argument(
        "command",
        choices=("tick", "handoff-sessions"),
        help="tick: run one guard pass; handoff-sessions: print sessions in the handoff phase as JSON.",
    )
    parser.add_argument(
        "--lane",
        action="append",
        default=[],
        help="Limit tick to this session or lane name (repeatable; default: every lane), e.g. infra-muse.",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help=f"State and log directory (default: ${STATE_ENV} or $XDG_STATE_HOME/learn-ukrainian/context-guard).",
    )
    parser.add_argument(
        "--data",
        type=Path,
        default=None,
        help=f"Lane data file (default: {_MACHINERY}/config/driver_lanes.json).",
    )
    args = parser.parse_args(argv)
    state_dir = args.state_dir or default_state_dir()
    state_path = state_dir / "state.json"
    try:
        registry = load_registry(args.data)
    except LaneConfigError as exc:
        print(f"invalid lane data: {exc}", file=sys.stderr)
        return 1
    if args.command == "handoff-sessions":
        managed = {lane.session for lane in registry.lanes if lane.restart_owner == "lane-tools"}
        print(json.dumps(sorted(managed.intersection(sessions_in_handoff(load_state(state_path))))))
        return 0
    try:
        repo = state_root()
        local = load_local_config(default_local_config_path())
    except (MachineryConfigError, LaneConfigError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    log = file_logger(state_dir / "guard.log")
    with single_run(state_dir / "guard.lock") as acquired:
        if not acquired:
            log("skipped: another tick holds the lock")
            return 0
        state = load_state(state_path)
        db = comms_db(log)
        guard = Guard(
            registry=registry,
            repo_root=repo,
            tmux=Tmux(),
            log=log,
            send=fleet_sender(registry.guard_sender, log),
            handoff_posts=comms_reader(db, log),
            unread_count=unread_reader(db.parent if db is not None else None, log),
            seat_work=seat_work_reader(db.parent if db is not None else None, log),
            wake_paused=cto_lane_paused,
            owner_alert=owner_email_sender(log),
            local=local,
            checkpoint=lambda current: save_state(state_path, current),
        )
        guard.run(state, args.lane)
        save_state(state_path, state)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

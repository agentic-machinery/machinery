"""Dispatches that wait for host capacity instead of being refused and dropped (#2996).

``admission.queue_starts`` in ``admission_limits.json`` turns this off.

A start the admission checks refuse for host capacity becomes a ticket: one JSON file in the task store's
``admission-queue`` directory, named by its brief and request, so a repeated submission joins the first. The ticket
fixes the task id and run nonce the task will have. One detached watcher with a sleeping spare keeps each
command, brief and environment in memory only, and runs that same dispatch again until it is not refused for
capacity. A cheap reading can postpone a try, never admit a start. Placement and every admission check run again
on each try. Of the brief, the ticket keeps the card
when the work is public, so that a page can say what waits.

Order is owner jobs first, then reviews, then ordinary jobs, oldest first within each group for the same capacity. A
start gets its place when it joins the queue, so a new one is behind every ticket of its priority. A ticket held back
by something else too (a subscription, a release hold) keeps its place but holds back nobody. One that waits only for
its turn on a subscription (the launch interval, the cap on its writers, an account ahead of its even line) goes before
later ones on that subscription and holds back no other. A start the line does not hold (a helper, a review, an
override) passes the ones it does hold. The last order check and the publication of the start are one step under the
queue lock.

A try can end at any check, so it replaces only what it learned. ``limits`` is where the last try ended. The order uses
``waits_for``, the limits last seen at the checks a try did reach, and ``unfit``, the commit each peer refused to run.
A start with something there that only the later checks can renew skips the early ones.

One rule decides who speaks for a start. Its run is *answered* once the task record with its nonce has a supervisor
PID or a final status. Until then the ticket stays, whatever else exists: a creation hold can still be discarded.
A cancel before that point only marks the ticket: the try looks for the mark before it starts a supervisor, and the
supervisor before it starts the worker. After that point the task itself is cancelled. Every change of a ticket is
made under the queue lock.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import contextlib
import fcntl
import functools
import io
import json
import logging
import math
import mmap
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO, Any, cast, overload

from lu_machinery import config, config_layer
from lu_machinery.common import json_depth
from lu_machinery.common.task_store_paths import tasks_dir
from lu_machinery.dispatcher import placement, seat_parent, store
from lu_machinery.dispatcher.types import NEVER_STARTED, StartRefusal
from lu_machinery.orchestration.task_record_store import display_status, task_state_lock

TICKET_ENV = "LU_ADMISSION_TICKET"
DIRECTORY = "admission-queue"
OWNER_PRIORITY = "owner"
# Top-level non-orchestrator --priority owner orders that may be live or holding a queued place at once;
# coordinator turns (mode orchestrator) and inherited children do not count, while an unreadable mode counts as an order.
MAX_OWNER_TASKS = 4  # not-a-parameter: fixed four-order fast-lane invariant (#3622 AC-03, #3325, #3170)
_PRIORITY_RANK = {OWNER_PRIORITY: 0, "review": 1, "ordinary": 2}
# Additional non-worker seats permitted to grant ``--priority owner`` (e.g. add ``"family"`` once it uses dispatch).
_EXTRA_OWNER_PRIORITY_SEATS: frozenset[str] = frozenset()
# The limits another job's end can clear. One of them queues a start, unless a hard limit also stops it.
_HOST_LIMITS = frozenset({"load", "host_memory", "memory_pressure", "worker_memory_pool", "write_workers", "test_slots",
                          "queue_order"})
# A start waits for its turn on one subscription too: ``meter`` in its ticket names that subscription. A few seconds,
# another job's end or time alone (the even line catches up) clear these of its limits, and nothing here clears the
# others, or a cap of zero.
_PACE = "subscription_pace"
# The line moves about half a point an hour, so a start that waits for it looks again only this often.
_LINE_PAUSE_S = 300.0  # not-a-parameter: only spares the host repeated checks during a wait of hours
_NOTICE_AFTER = timedelta(hours=1)  # not-a-parameter: the queue promises a notice after 60 minutes with the same reason
_SENDER = "dispatcher"  # not-a-parameter: this component's own name on its messages
# No other job's end clears these. ``host_reading``: the host's state cannot be read, so nobody knows that it is full.
_HARD_LIMITS = frozenset({"disk", "release_pause", "host_reading"})
# Only pre-launch placement refusals. Unknown codes (including a newer peer's) always fail.
# An omitted inventory can return on the next hello. An inventory that lacks a required item needs repair.
PEER_REFUSALS = {
    "wait": frozenset((
        "does_not_fit", "below_memory_floor", "memory_pressure_high", "load_above_aim", "disk_busy", "cpu_busy",
        "pressure_unknown", "load_unknown", "disk_unknown", "snapshot_missing", "snapshot_stale", "hello_mismatch", "quarantined",
        "repositories_unreported", "models_unreported", "accounts_unreported", "queue_order", "server_closed",
        "can_run_unknown", "can_run_timeout", "git_timeout", "commit_fetch_failed", "placement_unreachable",
    )),
    "fail": frozenset((
        "placement_disabled", "placement_hello_refused", "placement_class_unsupported", "placement_requires_main",
        "placement_sources_unavailable", "placement_weight_invalid", "placement_canary_refused", "placement_settings_invalid",
        "placement_request_invalid", "placement_creator_identity_unavailable", "systemd_unavailable",
        "unknown", "manual_only", "class_not_placeable", "sources_unavailable", "disk_full", "repository_missing",
        "model_missing", "account_binding_missing", "placed_site_deps_invalid", "commit_missing", "commit_unreadable",
        "origin_unknown", "origin_fetch_unsupported", "commit_import_failed", "commit_export_failed",
        "interpreter_path_unsafe", "verb_unknown", "review_test_environment_unavailable", "review_test_environment_stale",
        "push_gate_missing", "push_gate_unreadable", "push_gate_not_executable", "push_gate_differs",
    )),
}
_PEER_WAIT = PEER_REFUSALS["wait"]
# One wait: a server can swing between these for an hour, and that must not restart the hour before the notice.
_BUSY = frozenset({"load_above_aim", "disk_busy", "cpu_busy"})
_ORDER_LIMITS = _HOST_LIMITS | _PEER_WAIT
# Allowance pacing, the last check of all: it runs once the full check admitted the start, and names no limit.
_PACING = "allowance"
# A peer that did not answer in time said nothing about the commit it was asked to run.
_NO_ANSWER = frozenset({"can_run_unknown", "can_run_timeout"})
_COMMIT_WAITS = _NO_ANSWER | {"git_timeout", "commit_fetch_failed"}
_OUTAGES = _NO_ANSWER | {"placement_unreachable"}
_NOTICE_WAITS = _PEER_WAIT - _OUTAGES
_HELLO_WAITS = _NOTICE_WAITS - _COMMIT_WAITS - {"quarantined", "queue_order", "server_closed"}
# Cover a short reboot, but never let repeated lost replies renew the same outage.
_PEER_GRACE_S = 600.0  # not-a-parameter: maximum outage tolerated by an existing waiter
# What writers and readers both need on main; a peer has no other room. A writer that waits only for a writer's slot
# on main holds back no reader there.
_SHARED_LIMITS = frozenset({"load", "host_memory", "memory_pressure", "worker_memory_pool", "server_closed"})
# The options that do not say what runs: names, reasons and how to start. A repeat that differs in one of these joins the
# first start; in any other option, also one added later, it is another job. ``bind`` adds account and brief as resolved.
_NOT_THE_JOB = frozenset({"command", "task_id", "prompt", "prompt_file", "initiator", "account_reason", "model_reason",
                          "force_admission", "no_queue", "pace_override", "priority", "priority_reason",
                          "dry_run", "print_advisory_binding", "claude_account", "codex_account", "agy_account",
                          "when", "deadline", "job_kind"})

_GONE = "queue_ticket_gone: this queued start was cancelled or already ran"
_CANCELLED = "cancelled while queued for host capacity"
_ID_SPENT = "task id already exists; choose a new task id"
_ID_TAKEN = "task_id_queued: task id already queued for another job; choose a new task id"

Ticket = dict[str, Any]


class Conflict(ValueError):
    """Another job has this task id, or this job is queued already: the submitter must hear that, and not "no capacity"."""


class Queued(Exception):
    """This start waits. Not a ``ValueError``: no refusal handler may record or reword it."""

    def __init__(self, ticket: Ticket, *, joined: bool = False, again: bool = False) -> None:
        super().__init__(ticket["task_id"])
        self.ticket = ticket
        self.joined = joined
        self.again = again  # a waiting process's try, which must go on waiting

    def report(self) -> int:
        """Tell the submitter; the two stdout lines are the ones a started dispatch prints."""
        if self.again:
            return os.EX_TEMPFAIL
        task_id = self.ticket["task_id"]
        priority_note = ", priority: owner" if _priority(self.ticket) == OWNER_PRIORITY else ""
        shown = view(self.ticket)
        until = f" until {shown['closed_until']}" if "closed_until" in shown else ""
        limit = shown.get("limits_text") or ", ".join(shown["limits"]) or "rechecking"
        since = f" since {shown['limits_since']}" if "limits_since" in shown else ""
        print(f"dispatcher: {'already queued' if self.joined else 'queued'} at position {shown['position']} "
              f"(limit hit: {limit}{until}{priority_note}){since}{_line_text(self.ticket)}; {task_id} starts by itself when "
              f"capacity frees; "
              f"`dispatch cancel {task_id}` drops it", file=sys.stderr)
        print(task_id, self.ticket["run_nonce"], sep="\n")
        return 0


def _held_by_line(ticket: Ticket) -> bool:
    return bool((ticket.get("line") or {}).get("starts_at"))  # a ticket from before the line has none


def _line_text(ticket: Ticket) -> str:
    line = ticket.get("line") or {}
    if _held_by_line(ticket):
        return (f"; {line['meter']} is {line['used_pct']:g}% used, its even line is at {line['line_pct']:g}% and catches up "
                f"at {line['starts_at']}; --pace-override REASON starts now")
    return f"; the even line of {line['meter']} is unknown: {line['unknown']}" if line.get("unknown") else ""


def _public_card(args: argparse.Namespace, repo: str, brief: bytes) -> str | None:
    """The issue that a start names, for a page to call its work by; none for a start that is not surely public."""
    from lu_machinery.dispatcher.cli import _dispatch_ticket
    from lu_machinery.orchestration.fleet_repos import FleetRepoError, resolve_active_fleet_repo
    from lu_machinery.telemetry import emit

    # Private inputs mark a task as private only when it starts, so a start with inputs waits for its record.
    if args.input or getattr(args, "input_from_task", None):  # the second is absent unless given
        return None
    try:
        card = _dispatch_ticket(args.task_card, brief.decode(errors="replace"), resolve_active_fleet_repo(repo).active_github)
    except FleetRepoError:
        return None
    start = {"repo": repo, "data_class": args.data_class, "ticket": card}
    return card if emit.record_visibility(start) == emit.PUBLIC else None


def directory() -> Path:
    return tasks_dir() / DIRECTORY


# Sweeps can run inside nested queue operations. Only the outermost unlock may send their notices.
_AFTER_UNLOCK: ContextVar[contextlib.ExitStack | None] = ContextVar("queue_after_unlock", default=None)


@contextlib.contextmanager
def _locked() -> Iterator[None]:
    if _AFTER_UNLOCK.get() is not None:
        with task_state_lock(directory() / "queue"):
            yield
        return
    with contextlib.ExitStack() as after, _AFTER_UNLOCK.set(after), task_state_lock(directory() / "queue"):
        yield


def passes_owner_priority(record: Mapping[str, Any]) -> bool:
    """A turn's priority stops there, including on children launched under the old rule.

    An explicit order from the CTO seat can itself have a parent_stream. Only an inherited
    label on a stream child is evidence of the old rule.
    """
    return (record.get("priority") == OWNER_PRIORITY
            and "orchestrator" not in record and record.get("mode") != "orchestrator"
            and not (record.get("priority_inherited") and record.get("parent_stream") is not None))


def _queued_owner_child(ticket: Ticket, tasks: Path) -> bool:
    # A turn's own ticket carries its nonce, even if the turn is long over. A legacy
    # child's review has no turn marker: check its writer in this queue's store.
    if ticket.get("turn") or ticket.get("parent_stream") is not None:
        return False
    parent = ticket.get("parent_task_id", ticket.get("submitter"))
    if not isinstance(parent, str):
        return False
    try:
        record = store.read(parent, ticket.get("writer_run"), tasks_root=tasks)
    except (OSError, ValueError, RecursionError):
        return False
    return record is not None and passes_owner_priority(record)


def _load(path: Path, run_nonce: str | None = None) -> Ticket | None:
    try:
        ticket = placement._read_json(path)
    except (FileNotFoundError, ValueError):  # writes are atomic: a damaged file is no ticket and must stop nobody
        return None
    if run_nonce not in (None, ticket["run_nonce"]):
        return None
    # Normalize before sorting, displaying or retrying. Never re-key or requeue the start.
    if (ticket.get("priority") == OWNER_PRIORITY and ticket.get("priority_inherited")
            and not _queued_owner_child(ticket, path.parent.parent)):
        ticket.update(priority=None, priority_reason=None, priority_inherited=False)
        if (ticket.get("turn") or ticket.get("parent_stream") is not None) and not ticket.get("review"):
            ticket["keeps_line"] = True
    return ticket


def _held(ticket: Ticket) -> Ticket | None:
    """This run's ticket as it is now; None once it ended, also when the same job was queued again."""
    return _load(directory() / ticket["file"], ticket["run_nonce"])


def _save(ticket: Ticket) -> None:
    placement._write_json(directory() / ticket["file"], ticket, root=tasks_dir())


def _priority(ticket: Mapping[str, Any]) -> str:
    if ticket.get("priority") == OWNER_PRIORITY:
        return OWNER_PRIORITY
    return "review" if ticket.get("review") else "ordinary"


def _order(ticket: Ticket) -> tuple[bool, int, bool, str]:
    queued_at = ticket["queued_at"]  # None: a start that has not joined, which is behind all of its priority that have
    # Prepared work sorts last behind owner, review and ordinary starts (#3584, #3622).
    return bool(ticket.get("prepared_file")), _PRIORITY_RANK[_priority(ticket)], queued_at is None, queued_at or ""


def owner_priority_allowed(environment: Mapping[str, str], initiator: str | None = None) -> bool:
    """Only the CTO seat (and any seat in ``_EXTRA_OWNER_PRIORITY_SEATS``), outside dispatched workers, may grant ``--priority owner``."""
    from lu_machinery import cto_safe_mode

    if any(marker in environment for marker in cto_safe_mode._WORKER_MARKERS):
        return False
    if cto_safe_mode.is_cto_caller(environment, initiator):
        return True
    if not _EXTRA_OWNER_PRIORITY_SEATS:
        return False
    if (environment.get("SESSION_SEAT") or "").strip() in _EXTRA_OWNER_PRIORITY_SEATS:
        return True
    name = " ".join(str(initiator or "").split())
    return any(name == seat or name.startswith(f"{seat}-") for seat in _EXTRA_OWNER_PRIORITY_SEATS)


def _is_orchestrator_turn(entry: Mapping[str, Any]) -> bool:
    """Whether an active record or queued ticket is a verified coordinator turn (mode orchestrator).

    Coordinator turns run as ``mode="workspace-write"`` with a canonical ``orchestrator={"stream": "epic:<N>"}``
    field, or carry literal ``mode="orchestrator"`` before mode normalization. Any missing, non-string, or
    unreadable ``mode`` or malformed ``orchestrator`` field fails closed and returns False so it counts as an order.
    """
    from lu_machinery.orchestration import dispatch_admission

    mode = entry.get("mode")
    if not isinstance(mode, str) or not mode:
        return False
    if dispatch_admission.ORCHESTRATOR_KEY in entry:
        if mode not in {"workspace-write", "orchestrator"}:
            return False
        try:
            return dispatch_admission.orchestrator_stream(entry) is not None
        except ValueError:
            return False
    return mode == "orchestrator"


def _is_owner_cap_refusal(exc: BaseException) -> bool:
    """Whether ``exc`` is a ``check_owner_cap`` refusal naming the active orders holding the four places."""
    record = getattr(exc, "admission_record", None)
    return isinstance(record, Mapping) and isinstance(record.get("owner_cap_active"), list)


def active_owner_tasks(
    *,
    tasks: Path | None = None,
    exclude_task_id: str | None = None,
    exclude_file: str | None = None,
    before: Ticket | None = None,
) -> list[str]:
    """Top-level non-orchestrator ``--priority owner`` orders that are currently live or holding a queued place.

    Coordinator turns (mode orchestrator), inherited children (``priority_inherited=True``), and queued starts
    waiting on the owner cap itself (``waiting_owner_cap=True``) do not consume one of the four places; an
    unreadable or malformed mode fails closed and counts as an order. When fewer than ``MAX_OWNER_TASKS`` places
    are held, earlier ``waiting_owner_cap`` tickets claim open places in FIFO order ahead of ``before``.
    """
    from lu_machinery.orchestration import dispatch_admission
    from lu_machinery.orchestration.dead_worker_state import worker_liveness
    from lu_machinery.orchestration.task_record_store import iter_task_records, parse_task_record

    root = tasks or tasks_dir()
    found: set[str] = set()
    if root.is_dir():
        active_records: list[dict[str, Any]] = []
        if tasks is None:
            active_records.extend(store.iter_tasks(active_only=True, statuses=frozenset(store.ACTIVE)))
        else:
            for path in iter_task_records(root, include_archive=False):
                with contextlib.suppress(OSError, ValueError):
                    parsed = parse_task_record(path, path.read_bytes())
                    if (isinstance(parsed, dict) and isinstance(status := parsed.get("status"), str)
                            and status in store.ACTIVE):
                        active_records.append(parsed)
        for record in active_records:
            tid = record.get("task_id")
            if (not isinstance(tid, str) or not tid or tid == exclude_task_id
                    or record.get("priority") != OWNER_PRIORITY or record.get("priority_inherited")
                    or _is_orchestrator_turn(record)):
                continue
            if dispatch_admission.is_placed(record):
                found.add(tid)
            elif record.get("pid") is not None:
                if worker_liveness(record) is not False:
                    found.add(tid)
            elif not dispatch_admission.is_orphaned_pidless_record(record):
                found.add(tid)
    waiting: list[Ticket] = []
    for ticket in tickets(root):
        tid = ticket.get("task_id")
        if (not isinstance(tid, str) or not tid or tid == exclude_task_id
                or (exclude_file is not None and ticket.get("file") == exclude_file)
                or _priority(ticket) != OWNER_PRIORITY or ticket.get("priority_inherited")
                or _is_orchestrator_turn(ticket)
                or ticket.get("cancelling")):
            continue
        if _own_record(ticket, root) is None and _alive(ticket):
            if ticket.get("waiting_owner_cap"):
                waiting.append(ticket)
            else:
                found.add(tid)
    if len(found) < MAX_OWNER_TASKS:
        for ticket in waiting:
            if before is None or _precedes(ticket, before):
                found.add(ticket["task_id"])
                if len(found) >= MAX_OWNER_TASKS:
                    break
    return sorted(found)


def check_owner_cap(
    *,
    tasks: Path | None = None,
    exclude_task_id: str | None = None,
    exclude_file: str | None = None,
    before: Ticket | None = None,
) -> None:
    """Refuse a fifth simultaneous top-level non-orchestrator ``--priority owner`` order.

    Raises a retryable capacity refusal (``host_admission.Refused``, exit 3, ``limits_hit=["queue_order"]``) so
    queuing callers join the admission queue once and unqueued callers record ``admission_class="deferred"`` (#3940).
    """
    from lu_machinery.dispatcher import host_admission

    active = active_owner_tasks(
        tasks=tasks, exclude_task_id=exclude_task_id, exclude_file=exclude_file, before=before,
    )
    if len(active) >= MAX_OWNER_TASKS:
        raise host_admission.Refused(
            f"priority_cap_reached: at most {MAX_OWNER_TASKS} --priority owner tasks may be live or queued at once "
            f"(active: {', '.join(active)})",
            3,
            admission_record={"admitted": False, "limits_hit": ["queue_order"], "owner_cap_active": active},
            refusal_reason=store.RefusalReason.HOST_CAPACITY,
        )


def tickets(tasks: Path | None = None) -> list[Ticket]:
    """Every ticket, first in line first; of another task store than this process's own with ``tasks``."""
    found = [_load(path) for path in ((tasks or tasks_dir()) / DIRECTORY).glob("*.json")]
    return sorted((ticket for ticket in found if ticket is not None), key=_order)


def _alive(ticket: Ticket) -> bool:
    return _alive_member(ticket) or ("spare" in ticket and _alive_member(ticket["spare"]))


def _alive_member(ticket: Ticket) -> bool:
    from lu_machinery.orchestration.dead_worker_state import worker_liveness

    # Unknown (a sandbox with its own process view) is not dead: only proof may end someone else's wait.
    # A process that was gone before its start time could be read never waited.
    seen = {"schema_version": 2, "pid": ticket["pid"], "process_start": ticket["process_start"]}
    return ticket["process_start"] is not None and worker_liveness(seen) is not False


def _own_record(ticket: Ticket, tasks: Path | None = None) -> dict[str, Any] | None:
    record = store.read(ticket["task_id"], missing_ok=True, tasks_root=tasks)
    return record if record is not None and record.get("run_nonce") == ticket["run_nonce"] else None


def _answered(record: Mapping[str, Any] | None) -> bool:
    """The record speaks for the start from here on: it names a supervisor, or it is final."""
    return record is not None and (record.get("pid") is not None or record["status"] not in store.ACTIVE)


def _blocks_capacity(other: Ticket, ticket: Ticket, wanted: set[str]) -> bool:
    if not other["holds_back"]:
        return False
    both = wanted.intersection(other["servers"])
    if other["write"] and not ticket["write"] and _SHARED_LIMITS.isdisjoint(other["waits_for"]):
        both.discard(placement.MAIN)
    return bool(both)


def _ahead(ticket: Ticket, servers: Iterable[str], tasks: Path | None = None) -> list[Ticket]:
    """The earlier tickets that wait for capacity this one would take on one of ``servers``."""
    wanted = set(servers)
    return _earlier(ticket, lambda other: _blocks_capacity(other, ticket, wanted), tasks)


def _blocks_meter(other: Ticket, ticket: Ticket, meter: str, closed: Mapping[str, str]) -> bool:
    return (bool(other.get("holds_turn")) and other.get("meter") == meter
            and other.get("server") not in closed
            and (ticket.get("keeps_line", True) or not _held_by_line(other)))


def _ahead_on_meter(ticket: Ticket, meter: str | None, tasks: Path | None = None) -> list[Ticket]:
    """The earlier tickets that wait only for their turn on the subscription this one would use.

    A start that the even line does not hold passes those that wait for the line, and no others.
    """
    if meter is None:
        return []
    closed = placement.closed_servers()
    return _earlier(ticket, lambda other: _blocks_meter(other, ticket, meter, closed), tasks)


def _precedes(other: Ticket, ticket: Ticket) -> bool:
    return other["file"] != ticket["file"] and _order(other) < _order(ticket)


def _earlier(ticket: Ticket, blocks: Callable[[Ticket], bool], tasks: Path | None = None) -> list[Ticket]:
    return [other for other in tickets(tasks)
            if _precedes(other, ticket) and blocks(other)
            and _own_record(other, tasks) is None and _alive(other)]  # with a record it has its capacity, or is over


def _needs_later_checks(ticket: Ticket) -> bool:
    """Whether only the later checks can renew what it remembers: a subscription, or a refused commit that may have moved."""
    return not _ORDER_LIMITS.issuperset(ticket["waits_for"]) or (bool(ticket["unfit"]) and ticket["pinned_head"] is None)


def taken(task_id: str) -> bool:
    """Whether an open queued or prepared start holds this id. A dry run asks, so nothing is settled or written."""
    from lu_machinery.dispatcher import prepared_work

    ticket = _find(task_id, None)
    if ticket is not None and not _answered(_own_record(ticket)) and _alive(ticket):
        return True
    prep = prepared_work.find_prepared(task_id)
    return prep is not None and not prepared_work.has_answered_record(prep)


def view(ticket: Ticket, tasks: Path | None = None) -> dict[str, Any]:
    """The ticket as ``status`` and ``wait`` show it."""
    alive = _alive(ticket)
    position = len(_ahead(ticket, ticket["servers"], tasks)) + len(_ahead_on_meter(ticket, ticket.get("meter"), tasks)) + 1
    return _view(ticket, alive, position, placement.closed_servers())


def _view(ticket: Ticket, alive: bool, position: int, closed: Mapping[str, str]) -> dict[str, Any]:
    priority = _priority(ticket)
    shown: dict[str, Any] = {
        **{name: ticket[name] for name in ("task_id", "run_nonce", "agent", "model", "mode", "repo", "server", "submitter",
                                           "brief_sha256", "queued_at", "limits", "tries", "cancelling")},
        "status": "queued", "waiter_alive": alive, "priority": priority, "position": position,
        "writer_run": ticket.get("writer_run"), "line": ticket.get("line"),
    }
    # Even a waiter sleeping behind an older ticket must show the current closure.
    server = ticket["server"] or placement.MAIN
    if server in closed and (ticket["server"] or "server_closed" in ticket["limits"]):
        shown.update(limits=["server_closed"], closed_server=server, closed_until=closed[server])
    elif "server_closed" in ticket["limits"]:
        shown["limits"] = []
    if shown["limits"] == ticket["limits"] and _PEER_WAIT.intersection(shown["limits"]):
        shown["limits_since"] = ticket.get("limits_since", ticket["queued_at"])
        # ``limits`` stays a list of codes: other readers drop what is not one. An older ticket has no reading.
        if reading := ticket.get("limit_reading"):
            shown["limits_text"] = f"{shown['limits'][0]} ({reading})"
    if priority == OWNER_PRIORITY:
        shown["priority_reason"] = ticket.get("priority_reason")
        if ticket.get("priority_inherited"):
            shown["priority_inherited"] = True
    return shown


def owner_place_waits(visible: Iterable[Ticket], tasks: Path) -> dict[str, dict[str, Any]]:
    """Owner-place details for local Monitor lists, read from one holder inventory per list."""
    waiting = [ticket for ticket in visible if ticket.get("waiting_owner_cap") is True
               and ticket.get("limits") == ["queue_order"] and not ticket.get("cancelling")
               and isinstance(ticket.get("queued_at"), str)]
    if not waiting:
        return {}
    # A waiter whose turn is next is still a waiter. Count the orders ahead of the first owner-place wait.
    try:
        holders = active_owner_tasks(tasks=tasks, before=min(waiting, key=_order))
    except (OSError, ValueError, KeyError, TypeError):
        holders = []  # an unreadable holder inventory must not hide the rest of the queue
    return {ticket["run_nonce"]: {"holders": holders[:MAX_OWNER_TASKS],
                                  "since": ticket.get("limits_since") or ticket["queued_at"]}
            for ticket in waiting}


def rows(tasks: Path, *, include_owner_places: bool = False) -> list[dict[str, Any]]:
    """The starts that still wait, first in line first. Reads only; a dead one has ``waiter_alive`` false."""
    from lu_machinery.dispatcher import prepared_work

    # Share observations only within this listing. Admission and single-ticket views still read fresh state.
    ordered = tickets(tasks)
    closed = placement.closed_servers()
    visible = []
    contenders = []
    for ticket in ordered:
        record = _own_record(ticket, tasks)
        if _answered(record):
            contenders.append((ticket, False))
            continue
        alive = _alive(ticket)
        visible.append((ticket, alive))
        contenders.append((ticket, record is None and alive))  # even an unanswered creation hold has its capacity

    owner_waits = owner_place_waits((ticket for ticket, alive in visible if alive), tasks) if include_owner_places else {}
    live = []
    for ticket, alive in visible:
        wanted, meter = set(ticket["servers"]), ticket.get("meter")
        position = 1
        for other, waiting in contenders:
            # Test the same fields as _earlier before consulting liveness, even on a damaged ticket.
            if _precedes(other, ticket):
                if _blocks_capacity(other, ticket, wanted) and waiting:
                    position += 1
                if meter is not None and _blocks_meter(other, ticket, meter, closed) and waiting:
                    position += 1
        shown = _view(ticket, alive, position, closed)
        if shown["limits"] == ["queue_order"] and (wait := owner_waits.get(ticket["run_nonce"])) is not None:
            shown["owner_place"] = wait
        live.append(shown)
    active_prepared = {ticket["prepared_file"] for ticket in ordered if ticket.get("prepared_file")}
    prepared = [prepared_work.view(item) for item in prepared_work.list_prepared(tasks)
                if item["file"] not in active_prepared and not prepared_work.has_answered_record(item, tasks=tasks)]
    return [*live, *prepared]


def start_failure(record: Mapping[str, Any]) -> str | None:
    """A closed cause for mail. Launch diagnostics can contain paths, arguments or other private text."""
    if record.get("status") not in ("failed", "crashed", "rate_limited", "timeout"):
        return None
    if record.get("provider_started_at") and display_status(record) != NEVER_STARTED:
        return None
    if record.get("pid") is not None and not record.get("never_started_reason") and not record.get("queued_at"):
        return None
    if str(record.get("error")).startswith("worker_memory_cap_unverified:"):
        return "worker_memory_cap_unverified"
    if record.get("returncode_reason") in (
        "spawn_process_missing", "dispatch_died_after_admission", "spawn_setup_failed", "dispatch_fallback_refused",
        "dispatch_isolation_failed", "worker_spawn_failed", "supervisor_launch_failed",
    ):
        return str(record["returncode_reason"])
    if isinstance(reason := record.get("refusal_reason"), str) and reason in store.REFUSAL_REASONS_BY_CODE:
        return reason
    bucket = record.get("never_started_reason")
    return str(bucket) if bucket in StartRefusal else str(StartRefusal.SETUP)


def _settle(ticket: Ticket, error: str, *, notice: str | None = None) -> bool:
    """End a ticket whose waiting process is done or gone; False while its last try may still start or drop the run.

    Under the queue lock. Any failure to read or write a record raises and keeps the ticket, so the submitter still
    finds it and the next look at the queue tries again.
    """
    from lu_machinery.dispatcher import worker
    from lu_machinery.orchestration.dead_worker_state import worker_liveness

    record = _own_record(ticket)
    if record is None:
        if notice is not None and not ticket.get("failed_notice"):
            ticket["failed_notice"] = notice if re.fullmatch(r"[a-z][a-z0-9_]{0,63}", notice) else ticket["never_started_reason"]
            _save(ticket)
        _record_unstarted(ticket, "cancelled" if ticket["cancelling"] else "failed",
                          _CANCELLED if ticket["cancelling"] else error)
    else:
        if not _answered(record):
            record = worker._observe(record)  # ends a hold whose dispatcher died
        if not _answered(record):
            return False
        # A cancelled start keeps its mark until its supervisor has ended the run, or is gone.
        if ticket["cancelling"] and record["status"] in store.ACTIVE and worker_liveness(record) is not False:
            return False
        # A failed launch may have published its own terminal record. The first handover
        # normally told the owner already. A failed hold or an interrupted handover may not have.
        if (not ticket.get("failed_notice") and not ticket["cancelling"] and not ticket.get("prepared_file")
                and not (record.get("owner_handover") or {}).get("message_id") and (cause := start_failure(record))):
            ticket["failed_notice"] = cause
            _save(ticket)
    if notice is not None and ticket.get("failed_notice"):
        return False  # the waiter publishes outside the lock and comes back to remove this ticket
    (directory() / ticket["file"]).unlink(missing_ok=True)
    return True


def _record_unstarted(ticket: Ticket, status: str, error: str) -> None:
    from lu_machinery.dispatcher import worker
    from lu_machinery.telemetry import emit

    if (previous := store.read(ticket["task_id"], missing_ok=True)) is not None:
        worker.retire_unspawned_run(previous)
    when = store.now()
    record = {
        **{name: ticket[name] for name in ("task_id", "run_nonce", "agent", "model", "mode", "repo", "pr", "pinned_head")},
        **emit.mint_trace(), "schema_version": 2, "requested_task_id": ticket["task_id"], "status": status,
        "requested_at": ticket["queued_at"], "started_at": when, "finished_at": when, "duration_s": 0, "pid": None,
        "provider_pgid": None, "usage": None, "error": error,
        "admission_queue": {name: ticket.get(name) for name in ("queued_at", "limits", "tries", "writer_run", "turn")},
    }
    if (ticket.get("writer_run") or ticket.get("turn")) and ticket.get("submitter") is not None:
        record["admission_queue"]["submitter"] = ticket["submitter"]
    if _priority(ticket) == OWNER_PRIORITY:
        record["priority"] = OWNER_PRIORITY
        record["priority_reason"] = ticket.get("priority_reason")
        if ticket.get("priority_inherited"):
            record["priority_inherited"] = True
    if status == "failed":
        bucket = StartRefusal(ticket["never_started_reason"])
        record.update(never_started_reason=bucket, error=store._format_refusal_error(bucket, error))
        if (reason := store.REFUSAL_REASONS_BY_CODE.get(ticket["refusal_reason"])) is not None and reason.bucket == bucket:
            record["refusal_reason"] = str(reason)
    store._write(store.record_path(ticket["task_id"]), record, exclusive=True)


def _sweep(*, retiring: str | None = None) -> list[Ticket]:
    """Every ticket that is still open, after settling the answered ones and those whose process is gone. Under the lock."""
    if (after := _AFTER_UNLOCK.get()) is None:
        with _locked():
            return _sweep(retiring=retiring)
    still_open = []
    for ticket in tickets():
        try:
            if _answered(_own_record(ticket)) or not _alive(ticket):
                sending = bool(ticket.get("failed_notice"))
                notice = None if ticket["cancelling"] or ticket.get("prepared_file") else "queue_waiter_lost"
                if _settle(ticket, "queue_waiter_lost: the process that held this queued start is gone; dispatch it again",
                           notice=notice):
                    continue
                if ticket.get("failed_notice"):
                    # A live waiter normally sends it. On retirement the ticket must go now,
                    # even if the waiter hasn't yet seen the terminal record.
                    if ticket["run_nonce"] == retiring:
                        (directory() / ticket["file"]).unlink(missing_ok=True)
                    if not sending or not _alive(ticket):
                        after.callback(_deliver_failure, ticket)
                    continue
        except (OSError, ValueError) as exc:
            logging.getLogger(__name__).warning("queued start %s not settled: %s", ticket["task_id"], type(exc).__name__)
        still_open.append(ticket)
    return still_open


def _find(task_id: str, run_nonce: str | None) -> Ticket | None:
    if not directory().is_dir():
        return None
    return next((ticket for ticket in tickets()
                 if ticket["task_id"] == task_id and run_nonce in (None, ticket["run_nonce"])), None)


def find(task_id: str, run_nonce: str | None = None) -> dict[str, Any] | None:
    """The queued or prepared task's view, or None when its record (or no record at all) speaks for this id."""
    from lu_machinery.dispatcher import prepared_work

    ticket = waiting(task_id, run_nonce)
    return view(ticket) if ticket is not None else prepared_work.find_view(task_id, run_nonce)


def waiting(task_id: str, run_nonce: str | None = None, seen: Ticket | None = None) -> Ticket | None:
    """The start's ticket while no record speaks for it, after settling one whose process is gone.

    ``seen`` is what the last look returned: while that run still waits, only its own ticket, record and process are
    read, never the whole line.
    """
    ticket = _held(seen) if seen is not None else None
    if ticket is not None and not _answered(_own_record(ticket)) and _alive(ticket):
        return ticket
    ticket = _find(task_id, run_nonce)
    if (ticket is not None and (not _answered(record := _own_record(ticket)) or start_failure(record or {}))
            and not _alive(ticket)):
        with contextlib.suppress(OSError), _locked():  # a worker's sandbox may only read the store
            _sweep()
        ticket = _find(task_id, run_nonce)
    return ticket if ticket is not None and not _answered(_own_record(ticket)) else None


def cancel(task_id: str, run_nonce: str | None = None) -> dict[str, Any] | None:
    """Drop a queued or prepared start. None when it is not queued, or its run is answered and is a task to cancel."""
    from lu_machinery.dispatcher import prepared_work

    if prepared_work.find_prepared(task_id, run_nonce) is not None:
        return prepared_work.cancel_prepared(task_id, run_nonce)
    if _find(task_id, run_nonce) is None:
        return None
    with _locked():
        ticket = _find(task_id, run_nonce)
        if ticket is None or _answered(record := _own_record(ticket)):
            return None
        ticket["cancelling"] = True
        _save(ticket)
        if record is None:  # nothing runs for it, and no try can publish a run any more
            _settle(ticket, _CANCELLED)
            return store.read(task_id, ticket["run_nonce"])
    return view(ticket)


def cancelled(task_id: str, run_nonce: str) -> bool:
    """For the run's supervisor, once its PID is recorded: whether a cancel came before that and could only mark the ticket.

    Under the queue lock: a cancel that read the record before the PID was in it has written its mark by now.
    """
    if _find(task_id, run_nonce) is None:
        return False
    with _locked():
        ticket = _find(task_id, run_nonce)
        return ticket is not None and ticket["cancelling"]


def retire(previous: dict[str, Any]) -> None:
    """Free the id of a run that never started. The queue settles first: that record is what tells it the run ended."""
    from lu_machinery.dispatcher import worker

    if directory().is_dir():
        with _locked():
            nonce = previous.get("run_nonce")
            if any(ticket["run_nonce"] == nonce for ticket in _sweep(retiring=nonce)):
                raise ValueError(_ID_TAKEN)
    worker.retire_unspawned_run(previous)


def unclaimed(task_id: str, *, owner_cap: bool = False) -> contextlib.AbstractContextManager[None] | None:
    """Around the publication of a start that never waits: its id may not be a queued one's. None when nothing can wait."""
    return _unclaimed(task_id, owner_cap=owner_cap) if owner_cap or enabled() or directory().is_dir() else None


@contextlib.contextmanager
def _unclaimed(task_id: str, *, owner_cap: bool = False) -> Iterator[None]:
    from lu_machinery.dispatcher import prepared_work

    with _locked():
        if any(ticket["task_id"] == task_id for ticket in _sweep()):
            raise ValueError(_ID_TAKEN)
        if prepared_work.find_prepared(task_id) is not None:
            raise ValueError(_ID_TAKEN)
        if owner_cap:
            check_owner_cap(exclude_task_id=task_id)
        yield


def _limits(exc: BaseException) -> list[str]:
    """The limits a refusal names: the admission decision's, or a placement refusal's own code."""
    if isinstance(exc, placement.PlacementError):  # only this one ends in a code; another's detail may be a path
        if exc.code == "placement_server_ineligible":
            # "code: server: reason[: detail]". A diagnostic must never become the reason to retry.
            fields = str(exc).split(": ", 2)
            if len(fields) == 3:
                return [fields[2].partition(":")[0]]
        return [exc.code]
    record = getattr(exc, "admission_record", None) or {}
    # The line opens by itself. The other two concern writers, for whom a cap of zero never opens.
    paced = record.get("meter_defer") == "ahead_of_line" or (
        record.get("meter_defer") in ("cap", "cadence") and record.get("meter_effective_cap") != 0)
    return [_PACE if paced and name == "subscription" else name for name in record.get("limits_hit") or ()]


def _same_wait(limits: list[str], before: list[str]) -> bool:
    return limits == before or (bool(limits and before) and _BUSY.issuperset([*limits, *before]))


def _can_wait(exc: BaseException) -> bool:
    if isinstance(exc, placement.GitHubNetworksPending):
        return True  # Even a new order may wait for GitHub.
    limits = _limits(exc)
    if isinstance(exc, placement.PlacementError):
        return exc.code in {"placement_server_ineligible", "server_closed"} and limits[0] in _NOTICE_WAITS
    # Its turn on a subscription queues a start only by itself: a release hold beside it still refuses at once.
    return limits == [_PACE] or (bool(_HOST_LIMITS.intersection(limits)) and not _HARD_LIMITS.intersection(limits))


def _bad_settings(exc: BaseException | None) -> bool:
    """Whether a settings file that no last good copy stands in for ended a try. That stops every start and tells nothing about this one."""
    while exc is not None and not isinstance(exc, config_layer.ConfigLayerError):
        exc = exc.__cause__ or exc.__context__  # a check that names its own refusal drops the cause, not the context
    return exc is not None


def enabled() -> bool:
    from lu_machinery.orchestration.dispatch_admission import limits_section

    return bool(limits_section(None)["queue_starts"])


def _setting() -> bool | None:
    """``enabled``, or None while the limits file is unusable and no last good copy stands in for it."""
    try:
        return enabled()
    except (OSError, ValueError):
        return None


def submission(argv: Sequence[str], writer_run: str | None = None) -> Submission | None:
    """Keep the request for queuing, or for a relayed review's one immediate fallback."""
    from lu_machinery.dispatcher import prepared_work

    # A relayed review also needs its writer binding for the immediate retry when queuing is off.
    if (writer_run is not None or TICKET_ENV in os.environ or enabled()
            or (directory().is_dir() and (tickets() or prepared_work.has_prepared()))):
        return Submission(argv, writer_run)
    return None


def job_key(
    args: argparse.Namespace,
    agent: str,
    repo: str,
    brief_sha256: str,
    account: str | None = None,
    writer_run: str | None = None,
    turn_run: str | None = None,
) -> str:
    """Canonical SHA-256 identity of a dispatch job, shared by queued starts and prepared work."""
    from lu_machinery.dispatcher.providers.claude import model_id

    route = {"agent": agent, "model": args.model, "mode": args.mode, "repo": repo, "pr": args.pr, "branch": args.branch,
             "pinned_head": (args.pinned_head or "").lower() or None}
    asked = {name: value for name, value in vars(args).items() if name not in _NOT_THE_JOB}
    # One spelling for each job: an alias is the model it runs, and a path does not depend on the caller's directory.
    named = {**asked, **route, "model": model_id(args.model) or args.model, "account": account,
             "hard_timeout": float(args.hard_timeout), "input": [os.path.abspath(path) for path in args.input],
             **{name: path and os.path.abspath(path) for name, path in (("cwd", args.cwd), ("worktree", args.worktree))}}
    # A relayed writer or coordinator turn can follow only the child its own run asked for, so it never joins another one.
    owner_run = writer_run or turn_run
    job = [brief_sha256, named] if owner_run is None else [brief_sha256, named, owner_run]
    return store.digest(json.dumps(job, sort_keys=True).encode())


class Submission:
    """One dispatch command as the queue sees it: a new start, or a waiting process's next try (``ticket`` set)."""

    def __init__(self, argv: Sequence[str], writer_run: str | None = None) -> None:
        self.argv = list(argv)
        self.writer_run = writer_run  # the run of the writer requesting the relayed start
        self.request: Ticket | None = None  # None: this dispatch never waits
        self.prepared_key: str | None = None  # unscoped job key for prepared-work duplicate detection
        self.brief = b""
        self.at_once = False  # refused instead of queued
        self.ticket: Ticket | None = None
        self.pending_nonce: str | None = None  # first full check, until a hold is published or the start queues
        self.passes_line = False  # forced, or the queue is off
        self.overrides_pace = False
        self.account_pinned = False
        self.asked = placement.MAIN  # the server the first placement of this try chose
        self.decides = False  # past the early checks, which read no subscription
        # Removed here, so no worker or nested dispatch inherits it.
        if own := os.environ.pop(TICKET_ENV, None):
            name, _, run_nonce = own.partition(":")
            # A name only: no path may lead to a file outside the queue.
            self.ticket = _load(directory() / name, run_nonce) if Path(name).name == name else None
            if self.ticket is None:
                raise ValueError(_GONE)

    @property
    def turn(self) -> str | None:
        """The run of the orchestrator turn that queued this start while it was live. The start outlives the turn."""
        return None if self.ticket is None else self.ticket.get("turn")

    def ordered_by(self, linkage: Mapping[str, Any]) -> None:
        """Keep the live turn or seat that dispatches this start, for the tries that come after it has ended."""
        if self.ticket is None and self.request is not None and linkage.get("parent_stream") is not None:
            if seat_parent.KEY in linkage:
                self.request[seat_parent.KEY] = linkage[seat_parent.KEY]
            else:
                self.request["turn"] = linkage["parent_run_nonce"]
            self.request["parent_stream"] = linkage["parent_stream"]

    @property
    def run_nonce(self) -> str | None:
        return None if self.ticket is None else self.ticket["run_nonce"]

    @contextlib.contextmanager
    def trying(self) -> Iterator[None]:
        """Around the whole dispatch: a waiting process's try that malformed settings ended goes on waiting."""
        try:
            yield
        except (OSError, ValueError) as exc:
            if self.ticket is not None and _bad_settings(exc):
                raise Queued(self.ticket, again=True) from None
            raise

    def bind(self, args: argparse.Namespace, agent: str, repo: str, task_id: str, brief: bytes,
             account: str | None = None, *, priority: str | None = None, priority_reason: str | None = None,
             priority_inherited: bool = False) -> None:
        """Name the job by what it resolves to. A repeat of a queued one joins it; one id cannot name two jobs.

        ``account``: the one the caller pinned, None for one that dispatch chose, which may choose another next time.
        """
        from lu_machinery.dispatcher.ownership import TASK_ID_ENV
        from lu_machinery.orchestration import dispatch_admission

        self.brief = brief
        self.account_pinned = account is not None
        # ``no_queue`` is absent unless given.
        self.overrides_pace = getattr(args, "pace_override", None) is not None  # absent unless given
        self.at_once = args.force_admission is not None or getattr(args, "no_queue", False) or not enabled()
        brief_sha256 = store.digest(brief)
        route = {"agent": agent, "model": args.model, "mode": args.mode, "repo": repo, "pr": args.pr, "branch": args.branch,
                 "pinned_head": (args.pinned_head or "").lower() or None}
        turn_run = None
        if self.writer_run is None:
            from lu_machinery.fleet_comms import peer_relay

            turn_run = peer_relay.extract_coordinator_worker_nonce(
                os.environ.get(TASK_ID_ENV, ""), os.environ.get("LU_INBOX_WORKER", ""),
            )
        key = job_key(args, agent, repo, brief_sha256, account=account, writer_run=self.writer_run, turn_run=turn_run)
        self.prepared_key = (
            key if turn_run is None
            else job_key(args, agent, repo, brief_sha256, account=account, writer_run=self.writer_run)
        )
        server = getattr(args, "server", None)  # absent unless given
        self.request = self.ticket or {
            **route, "file": f"{key}.json", "task_id": task_id, "brief_sha256": brief_sha256,
            "server": server, "servers": [server or placement.MAIN],
            "write": args.mode in dispatch_admission.WRITE_CAPABLE_MODES,
            "review": dispatch_admission.is_read_only_review(vars(args)),
            "priority": OWNER_PRIORITY if priority == OWNER_PRIORITY else None,
            "priority_reason": priority_reason if priority == OWNER_PRIORITY else None,
            "priority_inherited": bool(priority_inherited) if priority == OWNER_PRIORITY else False,
            "submitter": args.initiator or os.environ.get(TASK_ID_ENV), "writer_run": self.writer_run,
            "parent_task_id": os.environ.get(TASK_ID_ENV),
            **({"turn": turn_run} if turn_run is not None else {}),
            "queued_at": None, "tries": 0, "ticket": _public_card(args, repo, brief),
            "cancelling": False, "waits_for": [], "unfit": {}, "meter": None,
            "refusal_reason": None, "never_started_reason": str(StartRefusal.CAPACITY),
        }
        self.passes_line = args.force_admission is not None or not enabled()
        if self.ticket is not None:
            self._own()  # before this try could retire the record of its own ended run
        elif directory().is_dir():
            with _locked():
                self._join(self.request)

    def _join(self, request: Ticket) -> None:
        from lu_machinery.dispatcher import prepared_work

        for ticket in _sweep():
            if ticket["file"] == request["file"]:
                if ticket["cancelling"]:
                    raise Conflict(f"start_already_queued: {ticket['task_id']} is being cancelled; dispatch again once it ended")
                if self.at_once or (self.overrides_pace and _held_by_line(ticket)):
                    raise Conflict(f"start_already_queued: cancel {ticket['task_id']} before starting the same job at once")
                if _priority(request) == OWNER_PRIORITY and _priority(ticket) != OWNER_PRIORITY:
                    raise Conflict(
                        f"start_already_queued: cancel {ticket['task_id']} before starting the same job with --priority owner"
                    )
                raise Queued(ticket, joined=True)
            if ticket["task_id"] == request["task_id"]:
                raise Conflict(_ID_TAKEN)
        key = self.prepared_key or str(request["file"]).removesuffix(".json")
        for prep in prepared_work.list_prepared():
            if prep["key"] == key:
                raise Conflict(f"start_already_prepared: cancel {prep['task_id']} before starting the same job at once")
            if request["task_id"] in {prep["task_id"], prep.get("current_task_id")}:
                raise Conflict(_ID_TAKEN)

    def _own(self) -> None:
        """Refuse a try whose run already has a record, or whose ticket ended or is cancelled."""
        held = _held(cast("Ticket", self.ticket))
        if held is None or held["cancelling"] or _own_record(held) is not None:
            raise ValueError(_GONE)

    def review_on_main(self, account: str | None) -> None:
        """A relayed review lost its slot before launch. Keep its original job key for joins."""
        if self.request is None or not self.request.get("writer_run"):
            raise ValueError("queued_review_writer_missing")
        self.request.update(server=placement.MAIN, servers=[placement.MAIN], review_main_account=account)

    def awaited(self) -> frozenset[str]:
        """The peers an earlier start waits for: automatic placement passes them over."""
        if self.request is None or self.passes_line:
            return frozenset()
        servers = {server for ticket in tickets() for server in ticket["servers"]}
        return frozenset(server for server in servers if _ahead(self.request, [server]))

    def arrive(self, args: argparse.Namespace, agent: str, decision: placement.Decision | None) -> None:
        """Once the server is known: refuse a start that would pass earlier ones before its costly checks."""
        from lu_machinery.dispatcher import host_admission

        if self.request is None:
            return
        self._can_use(decision)
        self.asked = target = placement.MAIN if decision is None else decision.server
        if self.skips_early_checks:
            return
        self._in_order(target)
        # The early check that follows looks at the host for writers only; a waiting reader comes back every pause.
        if self.ticket is not None and target == placement.MAIN and not self.request["write"]:
            now = host_admission.evaluate(args.mode, sweep=False, disk_guard=False, agent=agent, model=args.model,
                                          record_shadow=False, trial_phase="queue",
                                          run_hash=host_admission.observation_hash(self.ticket.get("task_id"), self.ticket.get("run_nonce")))
            if not now.admitted:
                host_admission.report(now)

    @contextlib.contextmanager
    def writer_held(self) -> Iterator[None]:
        """Around a start: a review that waited starts only while the writer that asked for it still may ask.

        The relay holds the writer's record lock around the first try. So does this, first of all locks as there: the
        writer cannot begin to settle between the check and the start.
        """
        # Unlike a review, a helper reserves its cap and releases the parent lock before dispatch.
        start = self.ticket or self.request
        if not start or not start.get("writer_run") or (self.ticket is None and start.get("review")):
            yield
            return
        from lu_machinery.fleet_comms import peer_relay

        with store.task_state_lock(store.record_path(start["submitter"])):
            peer_relay.check_queued_writer(start)
            yield

    @property
    def skips_early_checks(self) -> bool:
        return self.ticket is not None and _needs_later_checks(self.ticket)

    def confirmed(self, decision: placement.Decision | None, head: str | None, *, keeps_line: bool = True) -> None:
        """Before the first check that reads the subscription; by now the chosen peer has checked the exact commit."""
        if self.request is None:
            return
        self.request["keeps_line"] = keeps_line
        unfit = {name: refused for name, refused in self.request["unfit"].items() if refused == head}
        if decision is not None and self.asked != placement.MAIN and (
                code := decision.refused.get(self.asked)) not in _COMMIT_WAITS:
            unfit.pop(self.asked, None)
            if code is not None:
                unfit[self.asked] = head
        self.request["unfit"] = unfit
        self._can_use(decision)
        self.decides = True

    def _can_use(self, decision: placement.Decision | None) -> None:
        """Name the servers this start can wait for. A peer that refused the job itself is none of them."""
        request = cast("Ticket", self.request)
        if request["server"] is None:
            names = set() if decision is None else {*decision.scores, *(
                name for name, code in decision.refused.items() if code in _PEER_WAIT and code not in _COMMIT_WAITS)}
            request["servers"] = sorted({placement.MAIN, *names.difference(request["unfit"])})

    def _in_order(self, target: str) -> None:
        from lu_machinery.dispatcher import host_admission

        if not self.passes_line and (ahead := _ahead(cast("Ticket", self.request), [target])):
            raise host_admission.Refused(
                f"❌ dispatch admission deferred: limit hit: queue_order; {len(ahead)} earlier start(s) wait for the same "
                "capacity", 3, admission_record={"admitted": False, "limits_hit": ["queue_order"]},
                refusal_reason=store.RefusalReason.HOST_CAPACITY)

    def _in_turn(self, meter: str | None) -> None:
        from lu_machinery.dispatcher import host_admission

        if not self.passes_line and (ahead := _ahead_on_meter(cast("Ticket", self.request), meter)):
            raise host_admission.Refused(
                f"❌ dispatch admission deferred: limit hit: {_PACE}; {len(ahead)} earlier start(s) wait for {meter}",
                3, admission_record={"admitted": False, "limits_hit": [_PACE], "meter": meter},
                refusal_reason=store.RefusalReason.SUBSCRIPTION_CAPACITY)

    @contextlib.contextmanager
    def publishing(self, target: str, meter: str | None = None, line: Mapping[str, Any] | None = None) -> Iterator[None]:
        """Around the publication of the start: no job may queue, join or be cancelled between check and start.

        ``meter``: the subscription whose pace the full check applied to it. None for a start that has no such limit.
        ``line``: that check's reading of the even line, which let it through; what an earlier try read is over.
        """
        request = cast("Ticket", self.request)
        request["line"] = line
        if request["waits_for"] != [_PACE]:  # which is a start's place on its subscription until it has started
            request["waits_for"] = sorted((_ORDER_LIMITS | {_PACING}).intersection(request["waits_for"]))  # the rest was admitted
        with _locked():
            if self.ticket is None:
                self._join(request)
            else:
                self._own()
            if (_priority(request) == OWNER_PRIORITY and not request.get("priority_inherited")
                    and not _is_orchestrator_turn(request)):
                check_owner_cap(exclude_task_id=request["task_id"], exclude_file=request["file"], before=request)
            self._in_order(target)
            self._in_turn(meter)
            yield

    def launching(self) -> None:
        """The last look before a supervisor starts, which looks once more itself (``cancelled``)."""
        if self.ticket is not None and (held := _held(self.ticket)) is not None and held["cancelling"]:
            raise ValueError(_CANCELLED)
        if self.ticket is not None and self.ticket.get("writer_run") is not None:
            from lu_machinery.fleet_comms import peer_relay

            peer_relay.queued_writer(self.ticket)  # its supervisor may have died since ``writer_held``

    def refused(self, exc: BaseException, bucket: StartRefusal, reason: store.RefusalReason | None,
                hold: Mapping[str, Any] | None = None) -> bool:
        """Turn a capacity refusal into a wait (raises ``Queued``). True: the ticket keeps this final refusal."""
        if self.ticket is not None and hold is not None and store.worktree_may_exist(
                (_own_record(self.ticket) or {}).get("worktree_path")):
            return False  # it left a tree: the ordinary refusal ends that record, which then answers for the start
        full = _can_wait(exc)
        if self.ticket is None and (self.request is None or self.at_once or not full):
            return False
        if isinstance(exc, placement.MainClosed):
            if exc.head is None:
                self._can_use(exc.decision)
            else:
                self.confirmed(exc.decision, exc.head)
        limits = _limits(exc) or [str(reason or bucket)]
        reading = getattr(exc, "reading", None)
        before = cast("Ticket", self.ticket or self.request)
        reset_at = exc.reset_at if isinstance(exc, placement.GitHubNetworksPending) else None
        unreachable = isinstance(exc, placement.GitHubNetworksPending) or (
            isinstance(exc, placement.PlacementError) and limits[0] in _OUTAGES)
        deadline = before.get("peer_retry_until")
        known = set(before["waits_for"])
        if unreachable:
            now = time.monotonic()
            if deadline is None:
                deadline = now + _PEER_GRACE_S
            full = now < deadline
        elif self.decides or self.asked != placement.MAIN or (_PEER_WAIT.intersection(limits) and "queue_order" not in limits):
            # A peer selected by arrive() already answered, even if an earlier order takes the slot.
            deadline = None
            known.discard("placement_github_networks_unavailable")  # A busy peer can hold its place again.
        # Only its turn put it in the queue, and now the subscription is closed or used up: refused, as a new start is.
        turn_lost = bool(before.get("for_turn")) and "subscription" in limits and not full
        if hold is not None:
            known.discard(_PACING)  # the reservation is made, so pacing admitted it
        seen = set(_limits(exc)) - {"queue_order", "release_pause"}
        if not _limits(exc) and reason is store.RefusalReason.SUBSCRIPTION_CAPACITY:
            seen = {_PACING}
        if seen and (full or self.decides):
            known = seen | (known & {_PACING} if self.decides else known)
        waits_for = sorted(known)
        meter = before.get("meter")
        record = getattr(exc, "admission_record", None) or {}
        if _PACE in limits:
            meter = record.get("meter")
        line = before.get("line")
        if "meter_line" in record:  # the full check looked
            line = None if record["meter_line"] is None else {"meter": record["meter"], **record["meter_line"]}
        # With another limit beside the host's, freed capacity would not start it, so it must not hold others back.
        # A release pause, a busy admission lock or malformed settings end a try before it learns anything.
        learned_nothing = (reason in (store.RefusalReason.RELEASE_PAUSED, store.RefusalReason.ADMISSION_LOCK)
                           or _bad_settings(exc))
        is_prepared = bool(before.get("prepared_file"))
        owner_cap_wait = _is_owner_cap_refusal(exc)
        waiting_owner_cap = owner_cap_wait or (learned_nothing and bool(before.get("waiting_owner_cap")))
        holds_back = (
            (not is_prepared) and (not waiting_owner_cap)
            and (full or (learned_nothing and bool(waits_for)))
            and _ORDER_LIMITS.issuperset(waits_for)
            and _COMMIT_WAITS.isdisjoint(waits_for)  # a missing answer for this commit reserves no peer capacity
        )
        # The same for the subscription: a try that ended anywhere else, as at its turn's child cap, could not use it.
        holds_turn = (
            (not is_prepared) and (not waiting_owner_cap) and waits_for == [_PACE]
            and (limits == [_PACE] or (learned_nothing and bool(before.get("holds_turn"))))
        )
        if self.ticket is None:
            try:
                ticket = self._enqueue({**cast("Ticket", self.request), "limits": limits, "limit_reading": reading,
                                         "waits_for": waits_for,
                                         **({"peer_retry_until": deadline, "github_reset_at": reset_at,
                                             "never_started_reason": str(bucket)} if unreachable else {}),
                                         "holds_back": holds_back, "holds_turn": holds_turn,
                                         "waiting_owner_cap": waiting_owner_cap, "meter": meter,
                                         "for_turn": limits == [_PACE], "line": line})
            except Conflict:
                raise
            except (OSError, RuntimeError, ValueError) as failure:
                print(f"dispatcher: could not queue this start: {type(failure).__name__}", file=sys.stderr)
                return False
            raise Queued(ticket) from None
        with _locked():
            if (held := _held(self.ticket)) is not None:
                fallback = ({"server": placement.MAIN, "review_main_account": self.ticket["review_main_account"]}
                            if "review_main_account" in self.ticket else {})
                if not _same_wait(limits, held["limits"]) or waiting_owner_cap != bool(held.get("waiting_owner_cap")):
                    held.update(limits_since=store.now(), wait_notified=False)
                _save({**held, **fallback,
                       "peer_retry_until": deadline, "github_reset_at": reset_at,
                       "limits": limits, "limit_reading": reading, "waits_for": waits_for, "holds_back": holds_back,
                       "holds_turn": holds_turn, "waiting_owner_cap": waiting_owner_cap,
                       "meter": meter, "line": line,
                       "keeps_line": before.get("keeps_line", True), "servers": self.ticket["servers"], "unfit": self.ticket["unfit"],
                       "tries": held["tries"] + 1, "never_started_reason": str(bucket),
                       "refusal_reason": None if reason is None else str(reason)})
        # Host state that could be read when the wait began may not be readable now. That is no wait for capacity.
        if full or (not isinstance(exc, placement.PlacementError) and reason is not None
                    and reason.retryable and "host_reading" not in limits and not turn_lost):
            raise Queued(self.ticket, again=True) from None
        return True

    def _enqueue(self, ticket: Ticket) -> Ticket:
        from lu_machinery.dispatcher.worker import _identity
        from lu_machinery.orchestration import dispatch_admission

        argv = _retry_argv(self.argv)
        if "--task-id" not in {word.partition("=")[0] for word in argv}:
            argv = [*argv, f"--task-id={ticket['task_id']}"]
        payload = json.dumps({"argv": argv, "cwd": str(tasks_dir()), "brief": base64.b64encode(self.brief).decode(),
                              "account_pinned": self.account_pinned}).encode()
        ticket["run_nonce"] = self.pending_nonce or uuid.uuid4().hex
        # The id must be free now, as it must be for a start: a run whose id stays spent could neither start nor end.
        if (previous := store.read(ticket["task_id"], missing_ok=True)) is not None:
            if not dispatch_admission.is_unspawned_terminal_record(previous):
                raise Conflict(_ID_SPENT)
            try:
                retire(previous)
            except ValueError as exc:
                raise Conflict(str(exc)) from None
        with _locked():
            self._join(ticket)
            if (_priority(ticket) == OWNER_PRIORITY and not ticket.get("priority_inherited")
                    and not _is_orchestrator_turn(ticket) and not ticket.get("waiting_owner_cap")):
                try:
                    check_owner_cap(exclude_task_id=ticket["task_id"], exclude_file=ticket["file"], before=ticket)
                except ValueError as exc:
                    if _is_owner_cap_refusal(exc):
                        ticket.update(waiting_owner_cap=True, holds_back=False, holds_turn=False,
                                      for_turn=False, waits_for=[], limits=["queue_order"], limit_reading=None)
                    else:
                        raise
            ticket["queued_at"] = store.now()  # its place in line, given under the lock
            if store.read(ticket["task_id"], missing_ok=True) is not None:
                raise Conflict(_ID_SPENT)
            ticket.update(account_pinned=self.account_pinned, first_check=time.monotonic() + _delay(ticket))
            process = _spawn(ticket)
            ticket.update(pid=process.pid, process_start=_identity(process.pid))
            _save(ticket)
            try:
                with cast("IO[bytes]", process.stdin) as pipe:  # PIPE above
                    pipe.write(payload)
            except OSError:  # it cannot wait without its brief: this start is refused, not queued
                (directory() / ticket["file"]).unlink()
                raise
        return ticket


def _retry_argv(argv: Sequence[str]) -> list[str]:
    """Keep the original paths for admission checks, including the origin of the submitted prompt bytes."""
    from lu_machinery.dispatcher.checks import _ISSUE_REF

    paths = ("--input", "--cwd", "--worktree", "--review-attempt", "--task-card", "--prompt-file")
    words = list(argv)
    for position, word in enumerate(words):
        option, equals, value = word.partition("=")
        # argparse accepted unambiguous abbreviations. --pr and --prompt are separate, exact options.
        if not option.startswith("--") or option in ("--pr", "--prompt"):
            continue
        flag = next((name for name in paths if name.startswith(option)), None)
        if flag is None:
            continue
        index = position if equals else position + 1
        if not equals:
            if index == len(words) or words[index].startswith("--"):  # bare --worktree
                continue
            value = words[index]
        if not value or (flag == "--prompt-file" and value == "-") or (
            flag == "--task-card" and _ISSUE_REF.fullmatch(value.strip())
        ):
            continue
        path = Path(value).expanduser() if flag == "--input" else Path(value)
        # Consume only leading parents. Normalizing link/../card could select a different card.
        base = Path.cwd()
        while path.parts[:1] == ("..",):
            base, path = base.parent, Path(*path.parts[1:])
        words[index] = (option + equals if equals else "") + str(base / path)
    return words


def _detach(args: list[str], stream: IO[bytes], env: Mapping[str, str]) -> subprocess.Popen[bytes]:
    """Keep the watcher, its spare and each try in independent dispatcher scopes."""
    from lu_machinery.dispatcher import admission
    from lu_machinery.orchestration import dispatch_isolation

    process, _ = dispatch_isolation.spawn_detached_worker(
        [sys.executable, "-I", "-m", "lu_machinery.dispatcher.queue", *args],
        task_id=f"queue-{args[0]}", run_nonce=uuid.uuid4().hex,
        popen=functools.partial(subprocess.Popen, cwd=tasks_dir()), env=dict(env),
        stdin=stream, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, allow_fallback=not admission.is_managed_host(),
    )
    return process


def _member(pid: int) -> Ticket:
    from lu_machinery.dispatcher.worker import _identity

    start = _identity(pid)
    if start is None:
        raise OSError("queue waiter did not start")
    return {"pid": pid, "process_start": start}


class _Inbox(contextlib.AbstractContextManager["_Inbox"]):
    """The same write-once pipe interface for ordinary and prepared starts, under the queue lock."""

    def __init__(self, fd: int, ticket: Ticket, env: Mapping[str, str]) -> None:
        self.fd, self.ticket, self.env = fd, ticket, env
        self.pid = ticket["pid"]
        self.stdin = self

    def write(self, payload: bytes) -> None:
        # Only the two watchers retain this anonymous file. No environment or command enters the task store.
        data = json.dumps([self.ticket["run_nonce"], dict(self.env)]).encode() + b"\n" + payload
        offset = os.fstat(self.fd).st_size
        if os.pwrite(self.fd, data, offset) != len(data):
            raise OSError("incomplete queue submission")
        os.ftruncate(self.fd, _page_end(offset + len(data)))
        self.ticket.update(offset=offset, length=len(data))
        _save(self.ticket)

    def __exit__(self, *exc: object) -> None:
        os.close(self.fd)


def _page_end(size: int) -> int:
    return (size + mmap.PAGESIZE - 1) // mmap.PAGESIZE * mmap.PAGESIZE


def _watchers(ticket: Ticket, env: Mapping[str, str]) -> _Inbox | subprocess.Popen[bytes]:
    """Join only this release's watcher. A new release drains beside the old, in the same order."""
    # Do not let a different placement or admission setup postpone this caller's full checks.
    settings = {k: v for k, v in env.items() if k.startswith("DISPATCH_") or k in
                ("LU_CONFIG_DIR", "LU_PLACEMENT_SETTINGS", "LU_DISPATCH_CLOSED_SERVER_FILE", "LU_STATE_ROOT")}
    release = store.digest(json.dumps([str(Path(__file__).resolve()), settings], sort_keys=True).encode())
    for other in tickets():
        if other.get("release") != release:
            continue
        for member in (other, other["spare"]):
            if not _alive_member(member):
                continue
            with (contextlib.suppress(FileNotFoundError, ProcessLookupError),
                  open(f"/proc/{member['pid']}/fd/0", "r+b") as shared):
                info = os.fstat(shared.fileno())
                if [info.st_dev, info.st_ino] != other["inbox"] or not _alive_member(member):
                    continue
                ticket.update({k: other[k] for k in ("release", "inbox", "group", "pid", "process_start", "spare")})
                return _Inbox(os.dup(shared.fileno()), ticket, env)

    group = uuid.uuid4().hex
    with os.fdopen(os.memfd_create("queue"), "r+b") as box:
        os.fchmod(box.fileno(), 0o600)
        info = os.fstat(box.fileno())
        fcntl.flock(box, fcntl.LOCK_EX)

        leader = _detach(["watch", group], box, env)
        if leader.stdin is not None:  # an isolation backend supplying its own input pipe
            return leader
        with open(f"/proc/self/fd/{box.fileno()}", "r+b") as independent:
            spare = _detach(["watch", group], independent, env)
        ticket.update(**_member(leader.pid), spare=_member(spare.pid), group=group, release=release,
                      inbox=[info.st_dev, info.st_ino])
        return _Inbox(os.dup(box.fileno()), ticket, env)


@overload
def _spawn(ticket: None = None, *, env: Mapping[str, str] | None = None) -> subprocess.Popen[bytes]: ...


@overload
def _spawn(ticket: Ticket, *, env: Mapping[str, str] | None = None) -> _Inbox | subprocess.Popen[bytes]: ...


def _spawn(ticket: Ticket | None = None, *, env: Mapping[str, str] | None = None) -> _Inbox | subprocess.Popen[bytes]:
    from lu_machinery.dispatcher import admission
    from lu_machinery.orchestration import dispatch_isolation

    if ticket is not None:
        from lu_machinery.agent_runtime.env_sanitize import without_parent_claude_login
        from lu_machinery.common.git_context import GIT_REDIRECT_ENV_KEYS

        # Drop leases before the waiter interpreter can cache a temp directory. Keep the parent
        # identity for linkage, authorization and the live-writer check on relayed reviews.
        environment = without_parent_claude_login(os.environ if env is None else env)
        for key in ("TMPDIR", "TMP", "TEMP", "LU_TASK_SCRATCH", "LU_SCRATCH_ROOT", "PWD", "OLDPWD",
                    "BASH_ENV", "LU_COMMAND_SHELL", "PYTHONPATH", "SSH_AUTH_SOCK", "SSH_AGENT_PID",
                    "LU_CODEX_HOOK_CONTEXT", "LU_CODEX_HOOK_CONTEXT_SHA256", "LU_WORKER_HOOK_ORIGINAL_CONTEXT",
                    "LU_TEST_SLOTS_HOLDER", "LU_TEST_SLOTS_SESSION", "LU_TEST_SLOTS_PRIORITY",
                    "NOTIFY_SOCKET", "LISTEN_PID", "LISTEN_FDS", "LISTEN_FDNAMES", "INVOCATION_ID",
                    *GIT_REDIRECT_ENV_KEYS):
            environment.pop(key, None)
        return _watchers(ticket, environment)
    process, _ = dispatch_isolation.spawn_detached_worker(
        [sys.executable, "-I", "-m", "lu_machinery.dispatcher.queue", "first"],
        task_id="queue-first", run_nonce=uuid.uuid4().hex, popen=subprocess.Popen, env=dict(os.environ),
        stdin=subprocess.PIPE, allow_fallback=not admission.is_managed_host(),
    )
    return process


def first_attempt(argv: Sequence[str], *, read_stdin: bool) -> int:
    """Run the initial CLI attempt in the same isolation as a waiter, before it can own a hold.

    The caller only waits. The child inherits both output streams (including the early run identity)
    and receives the whole request privately, so a partial send cannot launch a truncated brief.
    """
    from lu_machinery.orchestration import dispatch_isolation

    brief = sys.stdin.buffer.read() if read_stdin else b""
    payload = json.dumps({"argv": argv, "brief": base64.b64encode(brief).decode()}).encode()
    try:
        # The supervisor launch reports any fallback itself. Don't duplicate that warning on the CLI.
        with contextlib.redirect_stderr(None):
            process = _spawn()
    except dispatch_isolation.DispatchIsolationError as exc:
        raise ValueError(f"could not start dispatcher: {exc}") from exc
    process.communicate(payload)
    if process.returncode < 0:
        # Preserve signal termination for callers that distinguish it from a refusal.
        signal.raise_signal(-process.returncode)
    return process.returncode


def _attempt(payload: Mapping[str, Any], brief: bytes, own: str) -> subprocess.CompletedProcess[bytes]:
    # No shell: this interpreter runs dispatch with the submitter's own arguments, as they ran it themselves.
    return subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        [sys.executable, "-I", "-m", "lu_machinery.dispatch", *payload["argv"]], input=brief, capture_output=True,
        cwd=tasks_dir(), env={**os.environ, TICKET_ENV: own}, check=False,
    )


def _blocked(ticket: Ticket, server: str, ordered: list[Ticket] | None = None) -> bool:
    """A waiter needs one live predecessor, not a sorted list or a count of the whole queue."""
    for other in ordered if ordered is not None else (_load(p) for p in directory().glob("*.json")):
        if (other is not None and _precedes(other, ticket) and _blocks_capacity(other, ticket, {server})
                and _own_record(other) is None and _alive(other)):
            return True
    return False


def _peer_full(ticket: Ticket, server: str) -> bool:
    """Only the first pinned start probes its peer. Let dispatch handle any change or failed hello."""
    from lu_machinery.orchestration import dispatch_admission as admission

    # Only full placement can reconcile quarantine or ask about the exact commit.
    if not _HELLO_WAITS.intersection(ticket["limits"]):
        return False
    fleet = placement.PlacementConfiguration.load()
    job = fleet.classes.get(f"{ticket['agent']}:{ticket['mode']}")
    if not fleet.settings.enabled or server not in fleet.servers or job is None:
        return False
    try:
        snapshot = fleet.snapshot(fleet.hands(server))
    except (placement.HandsUnreachable, placement.HandsReplyLost, placement.HandsRefused):
        return False
    limits = admission.load_thresholds()
    # Peer hello carries load and pressure. Disk is local to main.
    try:
        placement.place(
            fleet.settings, server=server, task_class=job, snapshots=lambda: {server: snapshot}, now=time.monotonic(),
            quarantined=placement.ChargeIndex(placement.state_directory(tasks_dir())).quarantined,
            memory_psi_max_avg10=limits.memory_psi_max_avg10, memory_psi_max_avg60=limits.memory_psi_max_avg60,
            memory_psi_max_age_s=limits.memory_psi_max_age_s, min_mem_available_bytes=int(limits.min_mem_available_gib * 1024**3),
            max_load_per_cpu=limits.max_load_per_cpu, max_disk_used_pct=limits.disk_refuse_used_percent,
            server_full_limits=limits.server_full, trial_phase="queue",
        )
    except placement.PlacementError as exc:
        return bool(_limits(exc) == ticket["limits"])
    # The probe checks only whether the missing inventory has arrived.
    # An empty list is a real answer: let dispatch decide whether the required item exists.
    return any(ticket["limits"] == [f"{field}_unreported"] and getattr(snapshot, field) is None
               for field in ("repositories", "models", "accounts"))


def _known_host(decision: Any, *, write: bool) -> bool:
    """A missing load or memory reading need not appear in a writer's list of failures."""
    probe = decision.probe
    load = probe.load_per_cpu if probe is not None else None
    return (load is not None and math.isfinite(load) and load >= 0
            and probe is not None and probe.mem_available_bytes is not None
            and (not write or (decision.disk is not None and decision.disk.probe.used_percent is not None)))


def _main_full(ticket: Ticket) -> bool:
    """Only renewable limits can save a try. A hard refusal must still reach dispatch and end the wait."""
    from lu_machinery.orchestration import dispatch_admission as admission

    limits = admission.load_thresholds()
    # Take the first writer's pressure sample under the same lock as dispatch, without rebuilding the job.
    if ticket["write"] and limits.write_scaler is not None:
        from lu_machinery.dispatcher import host_admission

        if ticket["server"] is None and _blocked(ticket, placement.MAIN):
            return True
        if not ticket["holds_back"] or not ticket["waits_for"]:
            return False  # the first refusal must establish which readers can pass
        decision = host_admission.evaluate(
            ticket["mode"], sweep=False, thresholds=limits, agent=ticket["agent"], model=ticket["model"],
            update_write_limit=True, trial_phase="queue",
            run_hash=host_admission.observation_hash(ticket.get("task_id"), ticket.get("run_nonce")),
        )
        return _known_host(decision, write=True) and set(decision.limits_hit) == set(ticket["waits_for"])
    started = time.monotonic()
    probe = admission.probe_host()
    load = probe.load_per_cpu
    if load is None or not math.isfinite(load) or load < 0 or probe.mem_available_bytes is None:
        return False
    memory = admission.probe_memory_pressure()
    pressure, _ = admission.check_memory_pressure(memory, limits)
    if pressure == admission.MEMORY_PRESSURE_UNKNOWN:
        return False
    if ticket["write"]:
        disk, _ = admission.check_disk(limits)
        if disk.refused or disk.probe.used_percent is None:
            return False
    failures = admission.host_failures(probe, limits)
    if pressure is not None:
        failures.append(admission.LimitFailure("memory_pressure", pressure))
    gate = admission.AdmissionDecision(mode=ticket["mode"], probe=probe, admitted=not failures,
                                       memory_psi=memory, failures=tuple(failures), memory_pressure_refused=bool(pressure))
    if not admission.server_check(gate, limits, admission._pressure_with_memory_sample(memory), started,
                                  phase="queue", record=True).admitted:
        # A first writer must record a newly shared limit before it can hold back later readers.
        if not ticket["holds_back"] or (ticket["write"] and _SHARED_LIMITS.isdisjoint(ticket["waits_for"])):
            return _blocked(ticket, placement.MAIN)
        return True
    # Renew a shared limit before waiting on a writer-only one: readers may now pass this writer.
    if ticket["waits_for"] == ["write_workers"]:
        from lu_machinery.orchestration.dead_worker_state import worker_liveness

        if _blocked(ticket, placement.MAIN):
            return True
        now = datetime.now(UTC)
        workers = admission.scan_task_records(tasks_dir(), record_liveness=worker_liveness, now=now)
        if len(workers.live_task_ids) < limits.max_live_write_workers:
            return False
        # If the shared pool no longer fits this writer, dispatch must record that readers also wait.
        pool_limits, basis = admission.measured_class_reserves(limits, tasks_dir(), now=now)
        outcome = admission._pool_check(
            pool_limits, workers.live_workers, mode=ticket["mode"], agent=ticket["agent"], now=now,
            tasks_dir=tasks_dir(), record_hwm=False, slots=admission.probe_test_slots, reserve_basis=basis,
        )
        return outcome.summary is not None and outcome.failure is None
    return False


def _waiting_for_turn(ticket: Ticket, meter: str, ordered: list[Ticket] | None = None) -> bool:
    """Only for a pinned account. An automatic choice may change on the next try."""
    from lu_machinery.dispatcher import host_admission, pool_selector
    from lu_machinery.orchestration import dispatch_admission as admission
    from lu_machinery.orchestration.dead_worker_state import worker_liveness

    limits = admission.load_thresholds()
    local = ticket["server"] in (None, placement.MAIN)
    scaled = local and ticket["write"] and limits.write_scaler is not None
    # Scaled writers must each release their turn on the first overloaded tick, even in reverse wake order.
    if not scaled and ticket.get("holds_turn"):
        closed = placement.closed_servers()
        if any(_precedes(other, ticket) and _blocks_meter(other, ticket, meter, closed)
               and _own_record(other) is None and _alive(other)
               for other in (tickets() if ordered is None else ordered)):
            return True
    budget, error = host_admission._monitor_json(pool_selector.read_budget)
    if budget is None:
        return False
    now = datetime.now(UTC)
    keeps_line = ticket.get("keeps_line", True)
    if local and (scaled or not ticket.get("holds_turn")):
        decision = host_admission.evaluate(
            ticket["mode"], sweep=False, thresholds=limits, agent=ticket["agent"], model=ticket["model"],
            meter=meter, budget=budget, keeps_line=keeps_line, record_shadow=scaled, update_write_limit=scaled,
            trial_phase="queue", run_hash=host_admission.observation_hash(ticket.get("task_id"), ticket.get("run_nonce")),
        )
        # Dispatch must release or reclaim a turn whenever a second limit appears or clears.
        if (not _known_host(decision, write=ticket["write"])
                or not (_HOST_LIMITS | {"subscription"}).issuperset(decision.limits_hit)
                or bool(ticket.get("holds_turn")) != (decision.limits_hit == ("subscription",))):
            return False
        check = decision.meter
    elif ticket["write"] or not local:
        if not ticket.get("holds_turn") and not (_blocked(ticket, ticket["server"]) or _peer_full(ticket, ticket["server"])):
            return False
        scan = admission.scan_task_records(tasks_dir(), record_liveness=worker_liveness, now=now, meter=meter,
                                           min_interval_s=limits.min_meter_launch_interval_s)
        check = admission._worker_meter_check(meter, budget, error, now, limits, scan, False,
                                              agent=ticket["agent"], model=ticket["model"], keeps_line=keeps_line)
    else:
        # Local readers need the line and plan only. Neither depends on the active worker inventory.
        check = admission._read_only_meter_check(meter, budget, error, now, limits, admission.WorkerScan((), ()),
                                                 agent=ticket["agent"], keeps_line=keeps_line)
    if check is None:
        return False
    # Spending moves the opening time even when the same line still holds. Renew only that forecast.
    if _held_by_line(ticket):
        if check.defer != admission.MeterDefer.AHEAD_OF_LINE or check.line is None:
            return False
        if check.line["starts_at"] != ticket["line"]["starts_at"]:
            with _locked():
                held = _held(ticket)
                if held != ticket:
                    return False
                _save({**held, "line": {"meter": meter, **check.line}})
        return True
    return (check.telemetry == "fresh" and check.cap > 0
            and check.defer in (admission.MeterDefer.CAP, admission.MeterDefer.CADENCE))


def _still_waiting(ticket: Ticket, *, account_pinned: bool, closed: Mapping[str, str] | None = None,
                   ordered: list[Ticket] | None = None) -> bool:
    """A hint to skip this tick only. Never grant capacity or rely on yesterday's peer list."""
    if ticket.get("writer_run") or ticket.get("prepared_file") or _own_record(ticket) is not None:
        return False
    if closed is None:
        closed = placement.closed_servers()
    if ticket["server"] in closed:
        # A full try clears any unplanned outage deadline when a planned closure takes over.
        return ticket.get("peer_retry_until") is None
    if "server_closed" in ticket.get("limits", ()) and (ticket["server"] or placement.MAIN) not in closed:
        return False  # refresh the reason once on reopening, even for a start behind another waiter
    if ticket.get("peer_retry_until") is not None:
        return False  # only a full try can see a reply or enforce the outage deadline
    if ticket.get("waiting_owner_cap"):
        return len(active_owner_tasks(
            exclude_task_id=ticket["task_id"], exclude_file=ticket["file"], before=ticket,
        )) >= MAX_OWNER_TASKS
    seat = {key: ticket[key] for key in ("parent_stream", seat_parent.KEY)} if seat_parent.KEY in ticket else None
    if (ticket.get("turn") or seat) and ticket.get("refusal_reason") in (
            store.RefusalReason.TURN_CHILD_CAP, store.RefusalReason.TURN_REVIEW_CHILD_CAP):
        from lu_machinery.dispatcher import cli, host_admission

        linkage = seat or cli._parent_linkage(ticket["task_id"], ticket["turn"])
        if seat or linkage.get("parent_run_nonce") == ticket["turn"]:
            try:
                host_admission.check_turn_child_cap(linkage, mode=ticket["mode"], review=ticket["review"])
            except host_admission.Refused as exc:
                return exc.refusal_reason is store.REFUSAL_REASONS_BY_CODE.get(ticket["refusal_reason"])
        return False
    if _needs_later_checks(ticket):
        mixed = (_held_by_line(ticket) and _PACE in ticket["waits_for"]
                 and (_ORDER_LIMITS | {_PACE}).issuperset(ticket["waits_for"]))
        if account_pinned and ticket.get("meter") and not ticket["unfit"] and (ticket.get("holds_turn") or mixed):
            return _waiting_for_turn(ticket, ticket["meter"], ordered)
        return False
    server = ticket["server"]
    if server is not None:
        if _blocked(ticket, server, ordered):
            return True
        return _main_full(ticket) if server == placement.MAIN else _peer_full(ticket, server)

    # A peer may have returned or been added. An unblocked peer needs full placement, even on a busy main.
    fleet = placement.PlacementConfiguration.load()
    if fleet.settings.enabled:
        job_class = f"{ticket['agent']}:{ticket['mode']}"
        for name, entry in fleet.servers.items():
            if entry.weight != "manual_only" and job_class in entry.classes and not _blocked(ticket, name, ordered):
                return False
    if ((ordered is not None or fleet.settings.enabled or fleet.settings_file is not None)
            and _blocked(ticket, placement.MAIN, ordered)):
        return True
    # Without a placement file, keep automatic re-placement when the host has room.
    return _main_full(ticket)


def _notify(ticket: Ticket, event: str, reason: str) -> bool:
    """Publish outside the queue lock. Fleet deduplicates a replay after publication but before the ticket write."""
    from lu_machinery.dispatcher import item_owner

    recipient = item_owner.seat_for({
        "task_id": ticket["task_id"], "parent_task_id": ticket.get("parent_task_id") or ticket.get("submitter"),
        "parent_stream": ticket.get("parent_stream"), "initiator": ticket.get("submitter"),
    })
    return publish_notice(ticket, recipient, event, reason) is not None


def publish_notice(ticket: Mapping[str, Any], recipient: str, event: str, reason: str) -> str | None:
    """Same event for waiter and supervisor. Return the message ID or, on a proven replay, its key."""
    from lu_machinery.fleet_comms.authority import AuthorityServiceError, open_authority_service

    key = store.digest(f"{ticket['run_nonce']}:{event}".encode())
    task = ticket["task_id"]
    # A refusal before admission has its own storage id. Name the requested
    # task only when it passes the same check as an admitted task.
    if isinstance(requested := ticket.get("requested_task_id"), str):
        with contextlib.suppress(ValueError):
            store._validate_task_id(requested)
            task = requested
    action = "never started" if event == "failed" else "has waited 60 minutes and remains queued"
    if event == "failed" and reason == "placement_github_networks_unavailable":
        action = "never started because GitHub could not supply its address ranges in time"
    else:
        action = f"{action} ({reason})"
    if event == "failed":
        action += ". It will not start automatically"
    try:
        with open_authority_service() as service:
            receipt = service.publish_message(
                sender=_SENDER, recipients=[recipient], idempotency_key=f"queue-{key}",
                body=f"Task {task} {action}.",
                provenance={"Source": _SENDER, "Agent": _SENDER, "Via": "fleet-comms"},
            )
        return receipt.message_id
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        # A successor may now own the item. Fleet already committed this run's event to the old seat.
        if isinstance(exc, AuthorityServiceError) and str(exc) == "idempotency_key_reused_with_different_payload":
            return f"queue-{key}"
        logging.getLogger(__name__).warning("queue notice for %s failed: %s", ticket["task_id"], type(exc).__name__)
        return None


def _deliver_failure(ticket: Ticket) -> bool:
    if _notify(ticket, "failed", ticket["failed_notice"]):
        with contextlib.suppress(OSError), _locked():
            if _held(ticket) is not None:  # a fresh submission may already own the file
                (directory() / ticket["file"]).unlink(missing_ok=True)
            return True
    return False


def _warn_if_due(ticket: Ticket, closed: Mapping[str, str]) -> None:
    # A pinned waiter sleeps through a planned closure without a dispatch to record the new reason.
    limits = ticket.get("limits", ())
    if ticket.get("server") in closed and limits != ["server_closed"]:
        with _locked():
            if _held(ticket) == ticket:
                _save({**ticket, "limits": ["server_closed"], "limit_reading": None, "limits_since": store.now(),
                       "wait_notified": False})
        return
    if "server_closed" in limits and (ticket.get("server") or placement.MAIN) not in closed:
        return
    if ticket.get("wait_notified") or not _NOTICE_WAITS.intersection(limits):
        return
    since = store.parse_utc_timestamp(ticket.get("limits_since", ticket["queued_at"]))
    if since is None or datetime.fromisoformat(store.now()) - since < _NOTICE_AFTER:
        return
    if _notify(ticket, since.isoformat(), ", ".join(limits)):
        with _locked():
            if _held(ticket) == ticket:
                _save({**ticket, "wait_notified": True})


def _delay(ticket: Ticket | None = None) -> float:
    # No start may follow another sooner, and no try can learn more than a new pressure sample tells.
    pause = max(config.DISPATCH_MIN_METER_LAUNCH_INTERVAL_S, config.DISPATCH_MEMORY_PSI_MAX_AGE_S)
    if ticket is not None and _held_by_line(ticket):
        with contextlib.suppress(TypeError, ValueError):
            remaining = (datetime.fromisoformat(ticket["line"]["starts_at"]) - datetime.now(UTC)).total_seconds()
            pause = max(pause, min(_LINE_PAUSE_S, remaining))
    return pause


def _pause(ticket: Ticket | None = None) -> None:
    time.sleep(_delay(ticket))


def _reclaim(line: list[Ticket]) -> None:
    """Discard pages of retired requests without moving a surviving request during a takeover."""
    ranges = sorted((t["offset"], _page_end(t["offset"] + t["length"])) for t in line if "offset" in t)
    end = ranges[-1][1] if ranges else 0
    os.ftruncate(0, end)
    if end:
        with mmap.mmap(0, end) as pages:
            cursor = 0
            for start, stop in ranges:
                if start > cursor:
                    pages.madvise(mmap.MADV_REMOVE, cursor, start - cursor)
                cursor = stop


def _launch_try(ticket: Ticket) -> subprocess.Popen[bytes]:
    """The child owns one full try through settlement, even if its parent dies."""
    raw = os.pread(0, ticket["length"], ticket["offset"])
    header, payload = raw.split(b"\n", 1)
    nonce, env = json_depth.loads(header, max_depth=placement._JSON_MAX_DEPTH)
    if nonce != ticket["run_nonce"] or len(raw) != ticket["length"]:
        raise ValueError("wrong queue request")
    with os.fdopen(os.memfd_create("queue-try"), "w+b") as pipe:
        pipe.write(payload)
        pipe.seek(0)
        return _detach(["once", ticket["file"], nonce, str(ticket["tries"])], pipe, env)


def _refresh(group: str, leader: Ticket) -> tuple[list[Ticket], list[Ticket]]:
    with _locked():
        ordered = tickets()
        line = [t for t in ordered if t.get("group") == group]
        if not line:
            return ordered, line
        spare = next((t["spare"] for t in line if t["spare"] != leader and _alive_member(t["spare"])), None)
        if spare is None:
            with open("/proc/self/fd/0", "r+b") as independent:
                spare = _member(_detach(["watch", group], independent, os.environ).pid)
        for t in line:
            if t["pid"] != leader["pid"] or t["spare"] != spare:
                t.update(**leader, spare=spare)
                _save(t)
        _reclaim(line)
        return ordered, line


def _github_hold(ticket: Ticket) -> str | None:
    """A wall-clock reset forbids a probe even when the monotonic outage window ends."""
    reset = ticket.get("github_reset_at")
    if type(reset) is not int or time.time() >= reset:
        return None
    deadline = ticket.get("peer_retry_until")
    if deadline is not None and placement._number(deadline) and time.monotonic() < deadline:
        return "wait"
    return "expired"


def _ready(ticket: Ticket, ordered: list[Ticket], queues: bool | None, closed: Mapping[str, str]) -> bool:
    if "offset" not in ticket:
        with _locked():
            if _held(ticket) != ticket:
                return False
            notice = None if ticket["cancelling"] or ticket.get("prepared_file") else "queue_waiter_lost"
            if _settle(ticket, "queue_waiter_lost: interrupted submission", notice=notice):
                return False
        if ticket.get("failed_notice"):
            _deliver_failure(ticket)
        return False
    if ticket["cancelling"] or ticket.get("failed_notice"):
        return True
    if (hold := _github_hold(ticket)) is not None:
        return hold == "expired" or bool(ticket.get("prepared_file"))  # check prepared validity in the child
    with contextlib.suppress(OSError, ValueError):
        _warn_if_due(ticket, closed)
    if queues is None:
        return False
    with contextlib.suppress(OSError, ValueError):
        if queues and _still_waiting(ticket, account_pinned=ticket.get("account_pinned", False),
                                      closed=closed, ordered=ordered):
            return False
    return True


def _watch(group: str) -> int:
    # Each watcher has its own open file description. The spare sleeps until the kernel drops the lock.
    fcntl.flock(0, fcntl.LOCK_EX)
    leader = _member(os.getpid())
    due: dict[str, float] = {}
    running: dict[str, subprocess.Popen[bytes]] = {}
    # A slow hello from a pinned peer must not delay the first local start.
    checking: dict[str, concurrent.futures.Future[bool]] = {}
    sampled = threading.Event()
    last_scan: tuple[int, int] | None = None
    peers: set[str] = set()
    with contextlib.suppress(placement.PlacementError, OSError):
        peers = placement.PlacementConfiguration.load().servers.keys() - {placement.MAIN}
    # Keep one probe available if a peer is added after startup.
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(peers) or 1) as probes:
        while True:
            try:
                # Atomic ticket replacement changes the directory. Staggered deadlines within one
                # second can otherwise cause a full scan for every ticket. Only claims admit a try.
                stamp = (directory().stat().st_mtime_ns, int(time.monotonic()))
                if stamp != last_scan:
                    ordered, line = _refresh(group, leader)
                    if not line:
                        return 0
                    last_scan = stamp
                running = {key: p for key, p in running.items() if p.poll() is None}
                now = time.monotonic()
                due = {t["run_nonce"]: due.get(t["run_nonce"], float(t.get("first_check", 0.0))) for t in line}
                checking = {k: f for k, f in checking.items() if k in due}
                queues, closed = _setting(), placement.closed_servers()
                for ticket in line:
                    key = ticket["run_nonce"]
                    try:
                        if key in checking:
                            if not checking[key].done():
                                continue
                            ready = checking.pop(key).result()
                        else:
                            if due[key] > now or key in running:
                                continue
                            if ticket.get("trying") and _alive_member(ticket["trying"]):
                                continue
                            due[key] = now + _delay(ticket)
                            if ticket.get("server") not in (None, placement.MAIN):
                                checking[key] = probes.submit(_ready, ticket, ordered, queues, closed)
                                checking[key].add_done_callback(lambda _: sampled.set())
                                continue
                            ready = _ready(ticket, ordered, queues, closed)
                        if ready:
                            running[key] = _launch_try(ticket)
                    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
                        logging.getLogger(__name__).warning("queue tick for %s failed: %s", key, type(exc).__name__)
                # Reap tries and notice new prepared starts between samples. Never spin on an in-flight try.
                wake = min((when for when in due.values() if when > now), default=now + 1)
                sampled.wait(max(0, min(1.0, wake - time.monotonic())))
                sampled.clear()
            except (OSError, ValueError, RuntimeError):
                _pause()  # a temporarily unreadable task store must not cost the line its only copy


def main(argv: Sequence[str]) -> int:
    """Initial dispatch, shared watcher, one claimed try or a legacy single-ticket waiter."""
    if argv[:1] == ["watch"]:
        return _watch(argv[1])
    once = argv[:1] == ["once"]
    if once:
        # A takeover can fork a second child between Popen and this claim. The first live
        # claimant, a changed retry count or an expired nonce disqualifies the other.
        _, name, run_nonce, tries_at_launch = argv
        with _locked():
            claimed = _load(directory() / name, run_nonce)
            if (claimed is None or claimed["tries"] != int(tries_at_launch)
                    or (claimed.get("trying") and _alive_member(claimed["trying"]))):
                return 0
            _save({**claimed, "trying": _member(os.getpid())})
        argv = [name, run_nonce]
    payload = json_depth.loads(sys.stdin.read(), max_depth=placement._JSON_MAX_DEPTH)
    brief = base64.b64decode(payload["brief"])
    if argv == ["first"]:
        from lu_machinery.dispatcher import cli

        if payload["argv"][:1] != ["dispatch"]:
            raise ValueError("expected a dispatch command")
        sys.stdin = io.TextIOWrapper(io.BytesIO(brief))
        return cli.main(payload["argv"], initialize_process=True, detached=True)
    [name, run_nonce] = argv
    error = "queued dispatch ended without an answer"
    first_try = True
    expired = False
    while True:
        current = _load(directory() / name, run_nonce)
        # A freshly released prepared ticket has not tried yet; attempt immediately before pausing on retries.
        if not once and not (first_try and current is not None and current.get("prepared_file") and current.get("tries", 0) == 0):
            _pause(current)
        first_try = False
        if (ticket := _load(directory() / name, run_nonce)) is None:
            return 0
        if ticket["cancelling"] or ticket.get("failed_notice"):
            break
        if ticket.get("prepared_file"):
            from lu_machinery.dispatcher import prepared_work

            if not prepared_work.waiter_should_continue(ticket):
                with contextlib.suppress(OSError, ValueError), _locked():
                    if (held := _load(directory() / name, run_nonce)) is not None and _own_record(held) is None:
                        (directory() / name).unlink(missing_ok=True)
                        prepared_work.clear_active_waiter_locked(held)
                return 0
        hold = _github_hold(ticket)
        if hold == "wait":
            if once:
                return 0
            continue
        if hold == "expired":
            expired = True
            error = str(placement.GitHubNetworksPending())
            break
        closed = placement.closed_servers() if ticket.get("server") or "server_closed" in ticket.get("limits", ()) else {}
        with contextlib.suppress(OSError, ValueError):
            _warn_if_due(ticket, closed)
        if (queues := _setting()) is None:
            if once:
                return 0
            continue
        # Unknown readings leave the full try in charge.
        with contextlib.suppress(OSError, ValueError):
            if not once and queues and _still_waiting(ticket, account_pinned=payload.get("account_pinned", False), closed=closed):
                continue
        try:
            tried = _attempt(payload, brief, f"{name}:{run_nonce}")
        except OSError as exc:
            error = f"queue_retry_failed: {type(exc).__name__}"
            break
        if tried.returncode != os.EX_TEMPFAIL:
            error = (tried.stderr.decode(errors="replace").strip().splitlines() or [error])[-1]
            break
        if once:
            return 0
    tries = ticket["tries"]
    pending: Ticket | None = None
    while True:
        if pending is not None:
            if _deliver_failure(pending):
                return 0
            _pause()
            continue
        settled_prepared: Ticket | None = None
        with contextlib.suppress(OSError, ValueError), _locked():  # else keep the answer until a record can be written
            if (ticket := _load(directory() / name, run_nonce)) is None:
                return 0
            if not expired and ticket["tries"] == tries and not ticket.get("failed_notice"):
                # Outside record_refusal, the previous limit does not explain the failure. Never send stderr.
                ticket.update(never_started_reason=str(StartRefusal.SETUP), refusal_reason=None)
            notice = None
            if not (ticket["cancelling"] or ticket.get("prepared_file")):
                notice = ticket["limits"][0] if expired or ticket["tries"] != tries else ticket["never_started_reason"]
                if error.startswith("queue_retry_failed:"):
                    notice = "queue_retry_failed"
            if _settle(ticket, error, notice=notice):
                if not ticket.get("prepared_file"):
                    return 0
                settled_prepared = ticket
            elif notice is not None and ticket.get("failed_notice"):
                pending = ticket
                continue
        if settled_prepared is not None:
            from lu_machinery.dispatcher import prepared_work

            with contextlib.suppress(OSError, ValueError):
                prepared_work.after_waiter_exit(settled_prepared)
            return 0
        _pause()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

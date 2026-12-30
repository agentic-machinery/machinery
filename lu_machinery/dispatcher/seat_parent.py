"""Prove that a T3 Code seat is the caller. The holder of a stream is the parent of that stream's workers.

A seat has no task record. Two things prove it together: its environment carries the exact current lease of its
stream, and the kernel says that the caller stands in that seat's service. A name or an environment alone proves
nothing. A process in a seat's service is always that seat, whatever else its environment or ``--initiator`` says.

One lease admits one holder, so a run belongs to whoever holds its stream now. ``owns`` lets a seat act for the
workers of earlier holders, and ``taken_over`` lists for a turn what a seat before it left.

Run it with a stream to print the mailbox of that stream's seat::

    python -I -m lu_machinery.dispatcher.seat_parent epic:491
"""

from __future__ import annotations

import os
import re
import sqlite3
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lu_machinery import cto_safe_mode
from lu_machinery.dispatcher import store
from lu_machinery.session_streams.db import SessionStreamDatabase, default_database_path
from lu_machinery.session_streams.hooks import ENV_PREFIX, lease_from_environment
from lu_machinery.session_streams.model import SessionState, utc_now
from lu_machinery.session_streams.store import T3_HOLDER_HARNESS, SessionStreamStore

KEY = "parent_seat"  # in a task record and a queue ticket: which claim of the stream ordered the run
_SERVICE = re.compile(r"/lu-t3-seat-([1-9][0-9]*)\.service(?:/|$)", re.MULTILINE)
_MAILBOX = re.compile(r"seat-([1-9][0-9]*)")
_FAILURES = (OSError, ValueError, LookupError, TypeError, RuntimeError, sqlite3.Error)


class SeatRefused(ValueError):
    """The caller is or claims to be a seat, and that is not proved."""


@dataclass(frozen=True, slots=True)
class Seat:
    stream: str
    mailbox: str
    session_id: str
    generation: int

    def linkage(self) -> dict[str, object]:
        """The parent fields of a run that this seat orders."""
        return {"parent_stream": self.stream, KEY: {"session_id": self.session_id, "generation": self.generation}}


def mailbox(stream: str) -> str:
    """The Fleet name of the seat of ``stream``: its own, except that the CTO keeps the CTO's in any place."""
    from lu_machinery.orchestration.issue_stream_audit import load_registry

    number = stream.removeprefix("epic:")
    if not re.fullmatch(r"[1-9][0-9]*", number):
        raise ValueError(f"no seat for {stream}")
    return cto_safe_mode.CTO_SEAT if int(number) in load_registry().get("epics", []) else f"seat-{number}"


def stream_of(name: str) -> str | None:
    """The stream whose seat reads the mailbox ``name``, or None for any other name."""
    match = _MAILBOX.fullmatch(name)
    return f"epic:{match[1]}" if match else None


def exists(name: str) -> bool:
    """Whether the seat that reads ``name`` was ever started on this host. Its launcher made the folder and it stays."""
    match = _MAILBOX.fullmatch(name)
    return match is not None and (default_database_path().parent / f"t3-seat-{match[1]}").is_dir()


def _service(pid: int | None = None, proc: Path = Path("/proc")) -> str | None:
    """The number of the seat's service around this process.

    The dispatcher runs each start in a scope of its own, as a child of the command that the seat called. That
    command waits for it in the service, so the parents are asked as well.
    """
    pid = os.getpid() if pid is None else pid
    while pid > 1:
        try:
            if match := _SERVICE.search((proc / str(pid) / "cgroup").read_text()):
                return match[1]
            pid = int((proc / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()[1])
        except OSError, IndexError, ValueError:
            return None
    return None


def _tried_by_the_queue(ticket: Mapping[str, Any]) -> bool:
    """Whether the process that claimed this start in the queue is the parent of this one. Unknown is no."""
    from lu_machinery.orchestration.dead_worker_state import worker_liveness

    # A waiter of one start claims nothing: the ticket itself names it.
    claimed = ticket.get("trying") or ticket
    if not isinstance(claimed, Mapping) or claimed.get("pid") != os.getppid():
        return False
    started = claimed.get("process_start")
    seen = {"schema_version": 2, "pid": os.getppid(), "process_start": started}
    return isinstance(started, str) and started != "" and worker_liveness(seen) is True


def caller(env: Mapping[str, str], ticket: Mapping[str, Any] | None = None) -> Seat | None:
    """The seat that calls, None for any other caller. ``SeatRefused`` when a seat is claimed or entered but not proved.

    A start that waited runs again outside the service, perhaps after the seat has ended. The queue's own
    ``ticket`` then says who ordered it, as it does for a turn, but only to the process that the queue made for it.
    """
    number = _service()
    if ticket is not None:
        kept = ticket.get(KEY)
        if number is None and _tried_by_the_queue(ticket):
            try:
                return Seat(ticket["parent_stream"], ticket["submitter"], **kept) if kept else None
            except (LookupError, TypeError) as exc:
                raise SeatRefused(
                    f"seat_not_proved: the waiting start names no whole seat ({type(exc).__name__})"
                ) from None
        if number is not None or kept:
            raise SeatRefused("seat_not_proved: only the queue can use a waiting start")
    if cto_safe_mode.is_worker(env):
        # The seat's service is no parent of a worker: the start that made the worker has ended.
        if number is not None:
            raise SeatRefused("seat_not_proved: a process of a T3 Code seat claims to be a dispatched task")
        return None
    if number is None and env.get(f"{ENV_PREFIX}HARNESS") != T3_HOLDER_HARNESS:
        return None
    if number is None:
        raise SeatRefused("seat_not_proved: the caller claims a T3 Code seat but does not run in its service")
    try:
        lease = lease_from_environment({key: value for key, value in env.items() if key.startswith(ENV_PREFIX)})
        if lease.stream_id != f"epic:{number}" or lease.holder.harness != T3_HOLDER_HARNESS:
            raise ValueError("another stream or holder")
        streams = SessionStreamStore(SessionStreamDatabase(default_database_path()))
        with streams._read_snapshot() as connection:
            row = streams._require_current_lease(connection, lease, require_valid_at=utc_now())
        if row["session_state"] != SessionState.OPEN:
            raise ValueError("not open")
        return Seat(lease.stream_id, mailbox(lease.stream_id), lease.session_id, lease.generation)
    except _FAILURES as exc:
        # The text of the cause can name paths or lease values.
        raise SeatRefused(
            f"seat_not_proved: this process does not hold the current claim of epic:{number} ({type(exc).__name__})"
        ) from None


def _started_in(run: Mapping[str, Any], stream: str) -> int | None:
    """The generation of the holder of ``stream`` that ordered ``run``. None if unproved, or if a turn still runs it."""
    from lu_machinery.dispatcher.host_admission import TURN_LEASE_KEY, _turn_lease
    from lu_machinery.orchestration.dispatch_admission import orchestrator_stream

    if run.get("parent_stream") != stream:
        return None
    kept = run.get(KEY)
    if isinstance(kept, dict):
        return kept["generation"] if type(kept.get("generation")) is int else None
    parent, nonce = run.get("parent_task_id"), run.get("parent_run_nonce", run.get("turn"))  # a ticket says "turn"
    if not isinstance(parent, str) or not isinstance(nonce, str):
        return None
    try:
        turn = store.read(parent, nonce, missing_ok=True)
        status = None if turn is None else turn.get("status")
        if turn is None or not isinstance(status, str) or status not in store.TERMINAL:
            return None
        if orchestrator_stream(turn) != stream:
            return None
        _, lease = _turn_lease(turn.get(TURN_LEASE_KEY), stream=stream, task_id=parent, run_nonce=nonce)
    except OSError, ValueError:
        return None
    return int(lease.generation)


def _kept_by_turns(stream: str) -> set[tuple[object, object]]:
    """The runs that turns on ``stream`` took over and keep, because they still run."""
    from lu_machinery.dispatcher.lineage import ADOPTED_CHILDREN_KEY
    from lu_machinery.orchestration.dispatch_admission import orchestrator_stream

    turns = store.list_tasks(active_only=True, match_record=lambda run: orchestrator_stream(run) == stream)
    return {(run["task_id"], run["run_nonce"]) for turn in turns for run in turn.get(ADOPTED_CHILDREN_KEY) or ()}


def owns(seat: Seat, run: Mapping[str, Any]) -> bool:
    """Whether ``seat`` is the parent of ``run``: this claim or an earlier holder of the same stream ordered it."""
    started = _started_in(run, seat.stream)
    if started is None or started > seat.generation:
        return False
    return (run.get("task_id"), run.get("run_nonce")) not in _kept_by_turns(seat.stream)


def taken_over(stream: str, run_nonce: str) -> list[dict[str, str]]:
    """The live and waiting runs that the turn ``run_nonce`` gets because a seat held ``stream`` right before it.

    A turn right after another turn needs the proof in ``lineage``, as ever.
    """
    from lu_machinery.dispatcher import queue

    path = default_database_path()
    if not path.is_file():
        return []
    streams = SessionStreamStore(SessionStreamDatabase(path))
    with streams._read_snapshot() as connection:
        before = connection.execute(
            "SELECT holder_harness FROM lease_events"
            " WHERE stream_id = ? AND holder_instance_id != ? ORDER BY generation DESC LIMIT 1",
            (stream, run_nonce),
        ).fetchone()
    if before is None or before["holder_harness"] != T3_HOLDER_HARNESS:
        return []
    kept = _kept_by_turns(stream)

    def left(run: Mapping[str, Any]) -> bool:
        return _started_in(run, stream) is not None and (run.get("task_id"), run.get("run_nonce")) not in kept

    waiting = [ticket for ticket in queue.tickets() if not ticket.get("cancelling") and queue._alive(ticket)]
    runs = [*store.list_tasks(active_only=True, match_record=left), *(ticket for ticket in waiting if left(ticket))]
    found = {(run["task_id"], run["run_nonce"]) for run in runs}
    return [{"task_id": task_id, "run_nonce": run_nonce} for task_id, run_nonce in sorted(found)]


def main(argv: list[str]) -> int:
    try:
        [stream] = argv
        print(mailbox(stream))
    except (OSError, ValueError) as exc:
        print(f"Give one stream, for example epic:491. ({type(exc).__name__})", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

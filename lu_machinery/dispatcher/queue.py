"""Dispatches that wait for host capacity instead of being refused and dropped (#2996).

A start the admission checks refuse for host capacity becomes a ticket: one JSON file in the task store's
``admission-queue`` directory, named by its brief and route, so a repeated submission joins the first. The ticket
fixes the task id and run nonce the task will have. One small detached process per ticket keeps the submitted
command, brief and environment in memory only, and runs that same dispatch again when the ticket is next in order.
Placement and every admission check run again on each try, so the job starts on whichever server can take it.

Order is reviews first, then oldest first, among tickets of one kind (write or read-only) that can run on the same
server. The last order check and the publication of the start are one step under the queue lock. A ticket held back by something other than host capacity (a subscription, a release pause) keeps its place
but does not hold back the others. The ticket ends when its task record exists: started, refused for a reason
waiting cannot fix, cancelled, or lost with its process. A later submission of the same job reuses the file name, so
a process acts only on the ticket that still has its own run nonce.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import functools
import json
import logging
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import IO, Any, cast

from lu_machinery import config
from lu_machinery.common import json_depth
from lu_machinery.common.task_store_paths import tasks_dir
from lu_machinery.dispatcher import placement, store
from lu_machinery.dispatcher.types import StartRefusal
from lu_machinery.orchestration.task_record_store import task_state_lock

TICKET_ENV = "LU_ADMISSION_TICKET"
DIRECTORY = "admission-queue"
_PEER_FULL = frozenset({"does_not_fit", "below_memory_floor", "memory_pressure_high", "pressure_unknown"})
# The peer's own state, not a mismatch with the job: the job can run there once this clears.
_PEER_FOR_NOW = _PEER_FULL | {"snapshot_missing", "snapshot_stale", "hello_mismatch", "quarantined", "queue_order"}
# The limits another job's end can clear. One of them queues a start, unless a hard limit also stops it.
_HOST_LIMITS = frozenset({"load", "host_memory", "memory_pressure", "worker_memory_pool", "write_workers", "test_slots",
                          "queue_order"})
_HARD_LIMITS = frozenset({"disk", "release_pause"})

_GONE = "queue_ticket_gone: this queued start was cancelled"
_CANCELLED = "cancelled while queued for host capacity"

Ticket = dict[str, Any]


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
        row = view(self.ticket)
        verb = "already queued" if self.joined else "queued"
        print(f"dispatcher: {verb} at position {row['position']} (limit hit: {', '.join(row['limits'])}); "
              f"{row['task_id']} starts by itself when capacity frees; `dispatch cancel {row['task_id']}` drops it",
              file=sys.stderr)
        print(row["task_id"], row["run_nonce"], sep="\n")
        return 0


def directory() -> Path:
    return tasks_dir() / DIRECTORY


@contextlib.contextmanager
def _locked() -> Iterator[None]:
    with task_state_lock(directory() / "queue"):
        yield


def _load(path: Path, run_nonce: str | None = None) -> Ticket | None:
    try:
        ticket = placement._read_json(path)
    except (FileNotFoundError, ValueError):  # writes are atomic: a damaged file is no ticket and must stop nobody
        return None
    return ticket if run_nonce in (None, ticket["run_nonce"]) else None


def _held(ticket: Ticket) -> Ticket | None:
    """This run's ticket as it is now; None once it ended, also when the same job was queued again."""
    return _load(directory() / ticket["file"], ticket["run_nonce"])


def _save(ticket: Ticket) -> None:
    placement._write_json(directory() / ticket["file"], ticket, root=tasks_dir())


def _alive(ticket: Ticket) -> bool:
    from lu_machinery.orchestration.dead_worker_state import worker_liveness

    # Unknown (a sandbox with its own process view) is not dead: only proof may end someone else's wait.
    # A process that was gone before its start time could be read never waited.
    seen = {"schema_version": 2, "pid": ticket["pid"], "process_start": ticket["process_start"]}
    return ticket["process_start"] is not None and worker_liveness(seen) is not False


def _order(ticket: Ticket) -> tuple[bool, int]:
    return not ticket["review"], ticket["order"]


def tickets(root: Path | None = None) -> list[Ticket]:
    """Every ticket, first in line first."""
    found = [_load(path) for path in (root or directory()).glob("*.json")]
    return sorted((ticket for ticket in found if ticket is not None), key=_order)


def _ahead(ticket: Ticket, servers: Iterable[str] | None = None, line: list[Ticket] | None = None) -> list[Ticket]:
    """The waiting tickets that take capacity on one of ``servers`` (None: on any server) before this one."""
    wanted = None if servers is None else set(servers)
    return [other for other in (tickets() if line is None else line)
            if other["file"] != ticket["file"] and _order(other) < _order(ticket) and other["write"] == ticket["write"]
            and other["host_full"] and (wanted is None or wanted.intersection(other["servers"])) and _alive(other)]


def view(ticket: Ticket, line: list[Ticket] | None = None) -> dict[str, Any]:
    """The ticket as ``status``, ``wait`` and the Monitor show it."""
    return {
        **{name: ticket[name] for name in ("task_id", "run_nonce", "agent", "model", "mode", "repo", "server", "submitter",
                                           "brief_sha256", "queued_at", "limits", "tries")},
        "status": "queued", "priority": "review" if ticket["review"] else "ordinary",
        "position": len(_ahead(ticket, ticket["servers"], line)) + 1,
        "age_s": max(0, int(time.time() - ticket["order"] / 1e9)), "waiter_alive": _alive(ticket),
        "cancelling": ticket.get("cancelling", False),
    }


def rows(tasks: Path) -> list[dict[str, Any]]:
    """The whole queue in order, for the Monitor. Reads only; a dead entry shows ``waiter_alive: false``."""
    line = tickets(tasks / DIRECTORY)
    return [view(ticket, line) for ticket in line]


def _started(ticket: Ticket) -> bool:
    record = store.read(ticket["task_id"], missing_ok=True)
    return record is not None and record.get("run_nonce") == ticket["run_nonce"]


def _settle(ticket: Ticket, status: str, error: str) -> None:
    """End a ticket: its own record exists, or this writes the one its submitter waits for. Under the queue lock.

    Any failure to read, move or write a record keeps the ticket, so the submitter still finds it and the next look at
    the queue tries again.
    """
    if not _started(ticket):  # else it started, or its launch failed: that record is the answer
        _record_unstarted(ticket, status, error)
    (directory() / ticket["file"]).unlink(missing_ok=True)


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
        "admission_queue": {name: ticket[name] for name in ("queued_at", "limits", "tries")},
    }
    if status == "failed":
        bucket = StartRefusal(ticket["never_started_reason"])
        record.update(never_started_reason=bucket, error=store._format_refusal_error(bucket, error))
        if (reason := store.REFUSAL_REASONS_BY_CODE.get(ticket["refusal_reason"])) is not None and reason.bucket == bucket:
            record["refusal_reason"] = str(reason)
    store._write(store.record_path(ticket["task_id"]), record, exclusive=True)


def _sweep() -> list[Ticket]:
    """The live tickets, after settling those whose process is gone (a reboot, a kill). Under the queue lock."""
    live = []
    for ticket in tickets():
        if _alive(ticket):
            live.append(ticket)
            continue
        try:
            _settle(ticket, "failed", "queue_waiter_lost: the process that held this queued start is gone; dispatch it again")
        except (OSError, ValueError) as exc:
            logging.getLogger(__name__).warning("queued start %s not settled: %s", ticket["task_id"], type(exc).__name__)
    return live


def _find(task_id: str, run_nonce: str | None) -> Ticket | None:
    if not directory().is_dir():
        return None
    return next((ticket for ticket in tickets()
                 if ticket["task_id"] == task_id and run_nonce in (None, ticket["run_nonce"])), None)


def find(task_id: str, run_nonce: str | None = None) -> dict[str, Any] | None:
    """The queued task's view, or None when no ticket has this id (its record then tells what happened)."""
    ticket = _find(task_id, run_nonce)
    if ticket is not None and not _alive(ticket):
        with contextlib.suppress(OSError), _locked():  # a worker's sandbox may only read the store
            _sweep()
        ticket = _find(task_id, run_nonce)
    return None if ticket is None else view(ticket)


def cancel(task_id: str, run_nonce: str | None = None) -> dict[str, Any] | None:
    """Drop a queued start. None when it is not queued, or when it started first and is a task to cancel."""
    if _find(task_id, run_nonce) is None:
        return None
    with _locked():
        ticket = _find(task_id, run_nonce)
        if ticket is None or ticket.get("launching"):  # from here on it is a task with a worker to stop
            return None
        if starting := _started(ticket):  # its tree is being made: that try looks before it starts a worker
            _save({**ticket, "cancelling": True})
        else:
            _settle(ticket, "cancelled", _CANCELLED)
    if starting:
        from lu_machinery.dispatcher import worker

        return worker.wait(task_id, ticket["run_nonce"], timeout=10, poll_interval=0.05)[0]
    record = store.read(task_id, ticket["run_nonce"])
    return record if record is not None and record["status"] == "cancelled" else None


def _limits(exc: BaseException) -> list[str]:
    """The limits a refusal names: the admission decision's, or a placement refusal's own code."""
    if isinstance(exc, placement.PlacementError):
        return [str(exc).rpartition(": ")[2]]
    return list((getattr(exc, "admission_record", None) or {}).get("limits_hit") or ())


def _host_full(exc: BaseException) -> bool:
    limits = _limits(exc)
    if isinstance(exc, placement.PlacementError):
        return exc.code == "placement_server_ineligible" and _PEER_FULL.issuperset(limits)
    return bool(_HOST_LIMITS.intersection(limits)) and not _HARD_LIMITS.intersection(limits)


class Submission:
    """One dispatch command as the queue sees it: a new start, or a waiting process's next try (``ticket`` set)."""

    def __init__(self, argv: Sequence[str]) -> None:
        self.argv = list(argv)
        self.request: Ticket | None = None  # None: this dispatch never waits
        self.brief = b""
        self.forced = False  # passes the line
        self.at_once = False  # forced, or --no-queue: refused instead of queued
        self.ticket: Ticket | None = None
        # Removed here, so no worker or nested dispatch inherits it.
        if own := os.environ.pop(TICKET_ENV, None):
            name, _, run_nonce = own.partition(":")
            self.ticket = _load(directory() / name, run_nonce)
            if self.ticket is None:
                raise ValueError(_GONE)

    @property
    def run_nonce(self) -> str | None:
        return None if self.ticket is None else self.ticket["run_nonce"]

    def bind(self, args: argparse.Namespace, agent: str, repo: str, task_id: str, brief: bytes) -> None:
        """Name the job by what it resolves to. A repeat of a queued one joins it; one id cannot name two jobs."""
        from lu_machinery.dispatcher.ownership import TASK_ID_ENV
        from lu_machinery.dispatcher.providers.claude import model_id
        from lu_machinery.orchestration import dispatch_admission

        self.brief = brief
        self.forced = args.force_admission is not None
        self.at_once = self.forced or getattr(args, "no_queue", False)  # absent unless given
        brief_sha256 = store.digest(brief)
        route = {"agent": agent, "model": args.model, "mode": args.mode, "repo": repo, "pr": args.pr, "branch": args.branch,
                 "pinned_head": (args.pinned_head or "").lower() or None}
        named = {**route, "model": model_id(args.model) or args.model}  # an alias is the model it runs
        key = store.digest(json.dumps([brief_sha256, named], sort_keys=True).encode())
        server = getattr(args, "server", None)  # absent unless given
        self.request = self.ticket or {
            **route, "file": f"{key}.json", "task_id": task_id, "brief_sha256": brief_sha256,
            "server": server, "servers": [server or placement.MAIN],
            "write": args.mode in dispatch_admission.WRITE_CAPABLE_MODES,
            "review": dispatch_admission.is_read_only_review(vars(args)),
            "submitter": args.initiator or os.environ.get(TASK_ID_ENV), "order": time.time_ns(), "tries": 0,
            "queued_at": store.now(), "refusal_reason": None, "never_started_reason": str(StartRefusal.CAPACITY),
        }
        if self.ticket is None and directory().is_dir():
            with _locked():
                self._join(self.request)

    def _join(self, request: Ticket) -> None:
        for ticket in _sweep():
            if ticket["file"] == request["file"]:
                if self.at_once:
                    raise ValueError(f"start_already_queued: cancel {ticket['task_id']} before starting the same job at once")
                raise Queued(ticket, joined=True)
            if ticket["task_id"] == request["task_id"]:
                raise ValueError("task id already queued for another job; choose a new task id")

    def awaited(self) -> frozenset[str]:
        """The servers an earlier start waits for: automatic placement passes them over."""
        if self.request is None or self.forced:
            return frozenset()
        return frozenset(server for other in _ahead(self.request) for server in other["servers"])

    def _own(self) -> None:
        """Refuse a try whose run already ended, also when its record has been moved aside since."""
        if self.ticket is not None and (_started(self.ticket) or _held(self.ticket) is None):
            raise ValueError(_GONE)

    def _amend(self, **changes: Any) -> Ticket:
        """Change this run's ticket, keeping what others wrote to it. Under the queue lock; nothing once it ended."""
        ticket = _held(cast("Ticket", self.ticket))
        if ticket is not None:
            ticket.update(changes)
            _save(ticket)
        return ticket or {}

    def _in_order(self, args: argparse.Namespace, target: str) -> None:
        from lu_machinery.dispatcher import host_admission

        if not self.forced and (ahead := _ahead(cast("Ticket", self.request), [target])):
            raise host_admission.Refused(
                f"❌ dispatch admission deferred for a {args.mode} worker: limit hit: queue_order; "
                f"{len(ahead)} earlier start(s) wait for the same capacity", 3,
                admission_record={"admitted": False, "limits_hit": ["queue_order"]},
                refusal_reason=store.RefusalReason.HOST_CAPACITY)

    def arrive(self, args: argparse.Namespace, agent: str, decision: placement.Decision | None) -> None:
        """Refuse a start that would pass earlier ones, and a retry the host still cannot take, before costly checks."""
        from lu_machinery.dispatcher import host_admission
        from lu_machinery.orchestration.dispatch_admission import load_thresholds

        if self.request is None:
            return
        self._own()  # before this try could retire the record of its own ended run
        target = placement.MAIN if decision is None else decision.server
        if decision is not None and self.request["server"] is None:
            self.request["servers"] = sorted({placement.MAIN, target, *decision.scores, *(
                name for name, code in decision.refused.items() if code in _PEER_FOR_NOW)})
        self._in_order(args, target)
        # With the write scaler on, only the full check samples the host, and that sample is what raises the limit.
        if (self.ticket is not None and target == placement.MAIN
                and not (self.request["write"] and load_thresholds().write_scaler is not None)):
            now = host_admission.evaluate(args.mode, sweep=False, disk_guard=False, agent=agent, model=args.model,
                                          record_shadow=False)
            if not now.admitted:
                host_admission.report(now)

    @contextlib.contextmanager
    def publishing(self, args: argparse.Namespace, target: str) -> Iterator[None]:
        """Around the publication of the start: no job may queue, join or be cancelled between check and start."""
        if self.request is None:
            yield
            return
        with _locked():
            if self.ticket is None:
                self._join(self.request)
            self._own()
            self._in_order(args, target)
            yield
            if self.ticket is not None and _started(self.ticket):  # it has its capacity: hold nobody back
                self._amend(host_full=False)

    def launching(self) -> None:
        """The last look before a worker starts: a cancel seen here still stops it, and a later one finds a worker."""
        if self.ticket is None:
            return
        with _locked():
            if self._amend(launching=True).get("cancelling"):
                self._amend(launching=False)
                raise ValueError(_CANCELLED)

    def refused(self, exc: BaseException, bucket: StartRefusal, reason: store.RefusalReason | None,
                hold: Mapping[str, Any] | None = None) -> bool:
        """Turn a capacity refusal into a wait (raises ``Queued``). True: the ticket keeps this final refusal."""
        if (self.ticket is not None and hold is not None and _started(self.ticket)
                and store.worktree_may_exist((store.read(self.ticket["task_id"], missing_ok=True) or {}).get("worktree_path"))):
            return False  # it left a tree: the ordinary refusal ends that record, which then answers for the start
        full = _host_full(exc)
        if self.ticket is None and (self.request is None or self.at_once or not full):
            return False
        limits = _limits(exc) or [str(reason or bucket)]
        if self.ticket is None:
            try:
                ticket = self._enqueue({**cast("Ticket", self.request), "limits": limits, "host_full": True})
            except (OSError, RuntimeError, ValueError) as failure:
                print(f"dispatcher: could not queue this start: {type(failure).__name__}", file=sys.stderr)
                return False
            raise Queued(ticket) from None
        with _locked():
            self._amend(limits=limits, host_full=full, tries=self.ticket["tries"] + 1, servers=self.ticket["servers"],
                        never_started_reason=str(bucket), refusal_reason=None if reason is None else str(reason))
        if full or (reason is not None and reason.retryable):
            raise Queued(self.ticket, again=True) from None
        return True

    def _enqueue(self, ticket: Ticket) -> Ticket:
        from lu_machinery.dispatcher import admission
        from lu_machinery.dispatcher.worker import _identity
        from lu_machinery.orchestration import dispatch_isolation

        argv = self.argv
        if "--task-id" not in {word.partition("=")[0] for word in argv}:
            argv = [*argv, f"--task-id={ticket['task_id']}"]
        payload = json.dumps({"argv": argv, "cwd": os.getcwd(), "brief": base64.b64encode(self.brief).decode()}).encode()
        ticket["run_nonce"] = uuid.uuid4().hex
        with _locked():
            self._join(ticket)
            process, _launch = dispatch_isolation.spawn_detached_worker(
                [sys.executable, "-I", "-m", "lu_machinery.dispatcher.queue", ticket["file"], ticket["run_nonce"]],
                task_id=f"queue-{ticket['task_id']}", run_nonce=ticket["run_nonce"],
                popen=functools.partial(subprocess.Popen, cwd=tasks_dir()), env=dict(os.environ),
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                allow_fallback=not admission.is_managed_host(),
            )
            ticket.update(pid=process.pid, process_start=_identity(process.pid))
            _save(ticket)
        with cast("IO[bytes]", process.stdin) as pipe:  # PIPE above
            pipe.write(payload)
        return ticket


def _attempt(payload: Mapping[str, Any], brief: bytes, own: str) -> subprocess.CompletedProcess[bytes]:
    # No shell: this interpreter runs dispatch with the submitter's own arguments, as they ran it themselves.
    return subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        [sys.executable, "-I", "-m", "lu_machinery.dispatch", *payload["argv"]], input=brief, capture_output=True,
        cwd=payload["cwd"] if os.path.isdir(payload["cwd"]) else None, env={**os.environ, TICKET_ENV: own}, check=False,
    )


def _pause() -> None:
    # No start may follow another sooner, and no try can learn more than a new pressure sample tells.
    time.sleep(max(config.DISPATCH_MIN_METER_LAUNCH_INTERVAL_S, config.DISPATCH_MEMORY_PSI_MAX_AGE_S))


def main(argv: Sequence[str]) -> int:
    """The process behind one ticket. A ticket that is gone was cancelled."""
    [name, run_nonce] = argv
    payload = json_depth.loads(sys.stdin.read(), max_depth=placement._JSON_MAX_DEPTH)
    brief = base64.b64decode(payload["brief"])
    while True:
        _pause()
        if (ticket := _load(directory() / name, run_nonce)) is None:
            return 0
        if ticket.get("cancelling"):  # its last try ended without a worker
            tried = None
            break
        if all(_ahead(ticket, [server]) for server in ticket["servers"]):
            continue
        tried = _attempt(payload, brief, f"{name}:{run_nonce}")
        if tried.returncode != os.EX_TEMPFAIL:
            break
    lines = [] if tried is None else tried.stderr.decode(errors="replace").strip().splitlines()
    tries = ticket["tries"]
    while (ticket := _load(directory() / name, run_nonce)) is not None:
        if ticket["tries"] == tries:  # ended outside the recorded refusals: not the capacity it waited for
            ticket.update(never_started_reason=str(StartRefusal.SETUP), refusal_reason=None)
        try:
            with _locked():
                if _held(ticket) is not None:
                    if ticket.get("cancelling"):
                        _settle(ticket, "cancelled", _CANCELLED)
                    else:
                        _settle(ticket, "failed", lines[-1] if lines else "queued dispatch ended without an answer")
        except (OSError, ValueError):  # no record can be written now: keep the answer until one can, in nobody's way
            with contextlib.suppress(OSError), _locked():
                if _held(ticket) is not None:
                    _save({**ticket, "host_full": False})
            _pause()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

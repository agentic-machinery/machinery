"""Keep one owner and one deputy on every dispatched task, and so on the ticket its record names (#3195).

The owner is the seat that keeps the item until its result is seen working: at dispatch, the task itself.
The deputy is the first live seat of ``_seats``: the task or coordinator turn that dispatched it, its lane's
current coordinator (a turn or a T3 Code seat), the initiator's registered seat, else the CTO. When an owner task has ended,
``hand_over`` records the next live seat as the owner and tells it through Fleet Comms. An item the CTO owns
has no deputy (None): the CTO is always the last seat.

A merged write task is still handed over: nothing in a task record shows its item working on the servers.
Only a ``done`` read-only task and a coordinator turn that finished or handed off delivered their item, a
sealed reply or a verified handoff note.
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime
from typing import Any

from lu_machinery.dispatcher import store
from lu_machinery.dispatcher.types import NEVER_STARTED
from lu_machinery.orchestration.task_record_store import display_status

HANDOVER_KEY = "owner_handover"  # {"from": <old owner>, "at": <ISO-8601 UTC>, "message_id": <id, None until told>}
_SENDER = "dispatcher"  # not-a-parameter: this component's own name on its messages
# An unreadable record or registry, or a Fleet plane that refuses: none of them may stop a dispatch or a settlement.
_FAILURES = (OSError, ValueError, LookupError, TypeError, RuntimeError, sqlite3.Error)
_LOG = logging.getLogger(__name__)


def at_dispatch(task_id: str, linkage: dict[str, Any], initiator: str | None) -> dict[str, str | None]:
    """The ``owner`` and ``deputy`` fields of a task about to start."""
    seats = _seats({**linkage, "task_id": task_id, "initiator": initiator}, functools.cache(_live))
    return {"owner": task_id, "deputy": next(seats, None)}


def seat_for(record: dict[str, Any]) -> str:
    """The live seat to tell about ``record``: whoever ordered it, else the next in line, at last the CTO."""
    return next(_seats(record, functools.cache(_live)))


def hand_over(records: Iterable[dict[str, Any]]) -> None:
    """Give each finished task's item to its next live seat and tell that seat; never raises.

    A new owner gets one message for all the items it takes in this call. Settlement calls this for its own
    task. The hourly cleanup calls it for every finished task, which retries an untold owner and moves the
    items of an owner that ended since. Each passed record is updated with what was written.
    """
    live = functools.cache(_live)
    moves: dict[str, list[tuple[dict[str, Any], dict[str, Any], str | None]]] = {}
    for record in records:
        try:
            if not _needs_owner(record, live):
                continue
            # The caller's copy may be old: a settlement still under this lock hands its own item over first.
            with store.task_state_lock(store.record_path(record["task_id"])):
                current = store.read(record["task_id"], record["run_nonce"])
            if current is not None and _needs_owner(current, live):
                seats = _seats(current, live)
                owner, deputy = next(seats), next(seats, None)
                if ((current.get("queued_at") or display_status(current) == NEVER_STARTED)
                        and _previous(current, owner) == current["task_id"]):
                    from lu_machinery.dispatcher import queue

                    # The launch failure is itself the first handover. Use the same event
                    # as the waiter, including on cleanup after a lost Fleet receipt.
                    if reason := queue.start_failure(current):
                        message_id = queue.publish_notice(current, owner, "failed", reason)
                        record.update(_record(current, owner, deputy, message_id))
                        continue
                moves.setdefault(owner, []).append((record, current, deputy))
        except _FAILURES as exc:
            _LOG.warning("item owner not resolved for %s: %s", record.get("task_id"), type(exc).__name__)
    for owner, items in moves.items():
        message_id = _tell(owner, [(current, deputy) for _, current, deputy in items])
        for record, current, deputy in items:
            try:
                record.update(_record(current, owner, deputy, message_id))
            except _FAILURES as exc:
                _LOG.warning("item owner not recorded for %s: %s", record.get("task_id"), type(exc).__name__)


def _needs_owner(record: dict[str, Any], live: Callable[[str], bool]) -> bool:
    status, owner = record.get("status"), record.get("owner")
    if not isinstance(status, str) or status not in store.TERMINAL or not isinstance(owner, str):
        return False  # still running, or dispatched before tasks had owners
    if status == "done" and (record.get("mode") == "read-only" or "orchestrator" in record):
        return False
    if "orchestrator" in record and str(record.get("no_deliverable_reason")).startswith("orchestrator_handoff:"):
        return False  # a verified handoff settles no_deliverable (worker._enforce_orchestrator)
    handover = record.get(HANDOVER_KEY)
    return not live(owner) or (isinstance(handover, dict) and handover.get("message_id") is None)


def _task(name: str) -> dict[str, Any] | None:
    try:
        store.record_path(name)
    except ValueError:
        return None  # not a task id
    return store.read(name, missing_ok=True)


def _live(name: str) -> bool:
    """Whether ``name`` can own an item: a seat whose Fleet inbox is drained, or a task still at work."""
    from lu_machinery.dispatcher import seat_parent
    from lu_machinery.fleet_comms.authority import _load_roster

    if (stream := seat_parent.stream_of(name)) is not None:
        return _lane_coordinator(stream) == name  # nobody reads the mailbox of a seat that has ended
    if name in _load_roster()[0]:
        return True
    record = _task(name)
    return record is not None and record.get("status") in store.ACTIVE and not record.get("settling_at")


def _seats(record: dict[str, Any], live: Callable[[str], bool]) -> Iterator[str]:
    """The distinct live seats that may take ``record``'s item, best first; the CTO is always the last."""
    from lu_machinery.fleet_comms.authority import DURABLE_CTO_RECIPIENT

    if record.get("owner") != DURABLE_CTO_RECIPIENT:
        seen = {record["task_id"], DURABLE_CTO_RECIPIENT}
        for name in _candidates(record):
            if not isinstance(name, str) or name in seen:
                continue
            seen.add(name)
            try:
                if live(name):
                    yield name
            except _FAILURES as exc:
                _LOG.warning("item seat %s skipped: %s", name, type(exc).__name__)
    yield DURABLE_CTO_RECIPIENT


def _candidates(record: dict[str, Any]) -> Iterator[object]:
    stream, parent = record.get("parent_stream"), record.get("parent_task_id")
    # An owner that is still live keeps the item: only its message is due.
    yield from _with_successor(record.get("owner"), record)
    yield from _with_successor(parent, record)
    seat = (_attempt(functools.partial(_task, parent)) if isinstance(parent, str) else None) or {}
    if isinstance(stream := stream or seat.get("parent_stream"), str):
        yield _attempt(functools.partial(_lane_coordinator, stream))
    # Seats recorded earlier rank after the lane's coordinator of today.
    yield seat.get("owner")
    yield from _with_successor(record.get("deputy"), record)
    yield record.get("initiator")


def _with_successor(name: object, record: dict[str, Any]) -> Iterator[object]:
    """``name`` and, when it is another coordinator turn, the turn that took over from it."""
    if not isinstance(name, str) or name == record["task_id"]:
        return
    yield name
    if "orchestrator" in (_attempt(functools.partial(_task, name)) or {}):
        from lu_machinery.dispatcher import lineage

        yield (_attempt(functools.partial(lineage.adopter, name)) or {}).get("task_id")


def _attempt[T](lookup: Callable[[], T]) -> T | None:
    """A lookup's answer, or None: an unreadable source falls through to the next seat, at worst the CTO."""
    try:
        return lookup()
    except _FAILURES as exc:
        _LOG.warning("item seat lookup failed: %s", type(exc).__name__)
        return None


def _lane_coordinator(stream: str) -> str | None:
    """The turn, or the mailbox of the T3 Code seat, that holds the live lease of ``stream``.

    A turn on another root of the same registered stream counts too. A seat has only its own root.
    """
    from lu_machinery.dispatcher import seat_parent
    from lu_machinery.fleet_comms.coordinator_watch import load_registered_streams
    from lu_machinery.session_streams.db import SessionStreamDatabase, default_database_path
    from lu_machinery.session_streams.store import T3_HOLDER_HARNESS, TURN_HOLDER_HARNESS, SessionStreamStore

    path = default_database_path()
    if not path.is_file():
        return None
    streams, _, _ = load_registered_streams()
    roots = next((spec.stream_ids for spec in streams.values() if stream in spec.stream_ids), (stream,))
    now = datetime.now(UTC)
    for lease in SessionStreamStore(SessionStreamDatabase(path)).list_remote_projections():
        expires = store.parse_utc_timestamp(lease.get("expires_at"))
        if lease["stream_id"] in roots and lease.get("state") == "active" and expires is not None and expires > now:
            if lease.get("holder_harness") == TURN_HOLDER_HARNESS:
                return lease.get("holder_task_id")
            if lease["stream_id"] == stream and lease.get("holder_harness") == T3_HOLDER_HARNESS:
                return seat_parent.mailbox(stream)
    return None


def _tell(owner: str, items: list[tuple[dict[str, Any], str | None]]) -> str | None:
    """Send ``owner`` one message naming its new items; its message id, or None when it was not sent."""
    lines = [f"You now own {len(items)} item(s) whose owner ended before the item was shown working.",
             "Merged is not done: keep each item until its result is seen working, then close it."]
    for record, deputy in items:
        ticket = record.get("ticket") or "none"
        lines.append(f"- task {record['task_id']} ({record['status']}), ticket {ticket}, "
                     f"PR {record.get('delivery_pr') or 'none'}, was {_previous(record, owner)}, deputy {deputy or 'none'}")
    body = "\n".join(lines)
    # The text is part of the key: Fleet Comms refuses a key sent again with other text, and a retry may have it.
    key = json.dumps([owner, body, [record.get("run_nonce") for record, _ in items]])
    try:
        from lu_machinery.fleet_comms.authority import open_authority_service

        with open_authority_service() as service:
            # A digest entry, not a message: nothing about an ended task is due within the hour.
            return service.publish_notice(
                sender=_SENDER, recipient=owner, body=body,
                idempotency_key="item-owner-" + hashlib.sha256(key.encode()).hexdigest(),
            ).message_id
    except _FAILURES as exc:  # the new owner is still recorded, and the hourly cleanup tells it
        _LOG.warning("item owner %s not told: %s", owner, type(exc).__name__)
        return None


def _previous(record: dict[str, Any], owner: str) -> str:
    """Who held the item before ``owner``, also when ``owner`` is recorded already and only its message is due."""
    before = record.get(HANDOVER_KEY)
    return str(before["from"] if isinstance(before, dict) and owner == record["owner"] else record["owner"])


def _record(record: dict[str, Any], owner: str, deputy: str | None, message_id: str | None) -> dict[str, Any]:
    """Write the new owner; the fields written, or none when another pass moved the item first."""
    path = store.record_path(record["task_id"])
    with store.task_state_lock(path):
        current = store.read(record["task_id"], record["run_nonce"])
        if current is None or current.get("status") not in store.TERMINAL or current.get("owner") != record["owner"]:
            return {}
        fields = {"owner": owner, "deputy": deputy,
                  HANDOVER_KEY: {"from": _previous(current, owner), "at": store.now(), "message_id": message_id}}
        store.replace({**current, **fields}, path, require_existing=True, settlement_retry=True)
    return fields

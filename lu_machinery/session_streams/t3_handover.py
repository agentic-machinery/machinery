"""A coordinator in T3 Code hands over to a fresh session of its own conversation.

The seat's waker calls ``Handover.step`` under the holder lock, before it looks
for mail. It counts the compactions of the running session, asks the seat once
to hand over, and after ``ready`` and the end of that turn sends the first
message with a fresh context. While it returns a word, no mail wakes the seat.

One private record beside the seat's locks says how far it is. Each step is
written down before it is taken and can be repeated: Fleet keeps one message
for each key, and T3 Code gives one turn for each request ID.

The seat itself runs only ``ready`` with the path of its note.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shlex
import sqlite3
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from lu_machinery.agent_runtime.attempt_boundary import (
    CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS,
    DEFAULT_CLAUDE_ACCOUNT,
    ClaudeAccountRefused,
    load_claude_account_binding,
)
from lu_machinery.common import json_depth
from lu_machinery.config_layer import load_config_data
from lu_machinery.fleet_comms.authority import DURABLE_CTO_RECIPIENT, AuthorityService, AuthorityServiceError
from lu_machinery.lib.context_profiles import get_profile
from lu_machinery.lib.session_record import parse_claude_compactions
from lu_machinery.orchestration.coordinator_handoff import (
    NOTIFICATION_SENDER,
    REQUEST_SCHEMA,
    _handoff_compaction_limit,
)
from lu_machinery.orchestration.task_family.storage import atomic_write_json

from .db import SessionStreamDatabase, default_database_path
from .model import HolderKind, Lease
from .store import T3_HOLDER_HARNESS, SessionStreamStore
from .t3_code import timing
from .t3_unit import SeatBusy, SeatUnit, UnitError, _lock

PROFILE = "native_claude"  # not-a-parameter: a T3 seat is always Claude, and this profile holds the supervisor's limit
SENDING = "sending"
DONE = "done"
_OUR_WAKE = re.compile(r"You have mail authority-delivery_[0-9a-f]{32}")
ENDED = {"completed", "failed", "interrupted", "cancelled", "rolled_back"}


class Refused(ValueError):
    """One sentence for the seat. The hand-over does not begin."""


class Damaged(UnitError):
    """Whether a first message is on its way is unknown, so nothing may be sent."""


class Waker(Protocol):
    """What the hand-over uses of ``t3_waker.Waker``."""

    @property
    def root(self) -> Path: ...

    @property
    def recipient(self) -> str: ...

    @property
    def t3(self) -> Any: ...

    def read(self) -> dict[str, Any]: ...

    def idle(self, page: dict[str, Any]) -> bool: ...

    def stopped(self, page: dict[str, Any]) -> bool: ...


@dataclass(frozen=True)
class Record:
    """How far the hand-over of one Claude session is."""

    session: str
    count: int
    asked: float
    # Requests that are out: 0 none yet, 1, 2, and 3 when claude-cto was told that nobody answers.
    told: int = 0
    last: float = 0
    note: str = ""
    ready: float = 0
    # Empty, SENDING before the first message goes out, then its run, then DONE.
    sent: str = ""
    reported: bool = False


def note_fault(path: Path, asked: float) -> str | None:
    """Why this note cannot carry a hand-over, or None."""
    try:
        written = path.stat().st_mtime
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "is missing"
    except (OSError, ValueError):
        return "cannot be read as a text file"
    if not text.strip():
        return "is empty"
    if written < asked:
        return "is older than the request"
    return None


def _publish(waker: Waker, **message: Any) -> None:
    with AuthorityService(root=waker.root) as service:
        try:
            service.publish_message(sender=NOTIFICATION_SENDER, **message)
        except AuthorityServiceError as exc:
            # It went out before a stop of this program. Only words such as the reason have changed since.
            if str(exc) != "idempotency_key_reused_with_different_payload":
                raise


@contextlib.contextmanager
def _open(folder: Path) -> Iterator[Record | None]:
    """The record, held against the other writer. The waker and ``ready`` both write it."""
    with _lock(folder / "handover.lock", timing()["command_seconds"]):
        try:
            data = json_depth.loads((folder / "handover.json").read_text(), max_depth=1)
        except FileNotFoundError:
            yield None
            return
        except (OSError, ValueError) as exc:
            raise Damaged("The record of the hand-over cannot be read, so tell claude-cto.") from exc
        kinds: dict[type, tuple[type, ...]] = {str: (str,), bool: (bool,), int: (int, float), float: (int, float)}
        sample = asdict(Record("", 0, 0.0))
        if (
            not isinstance(data, dict)
            or data.keys() != sample.keys()
            or any(type(data[name]) not in kinds[type(value)] for name, value in sample.items())
        ):
            raise Damaged("The record of the hand-over cannot be read, so tell claude-cto.")
        yield Record(**data)


def _write(folder: Path, record: Record) -> Record:
    atomic_write_json(folder / "handover.json", asdict(record))
    return record


def _folder(stream: str, database: Path) -> Path:
    policy = timing()
    return SeatUnit.of(stream, database, policy["command_seconds"], policy["stop_seconds"]).folder


def transcript(session: str) -> Path | None:
    """Claude's own record of this session, in the folder of whichever sign-in the seat uses."""
    folders = [Path.home() / ".claude"]
    for label in CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS:
        if label != DEFAULT_CLAUDE_ACCOUNT:
            with contextlib.suppress(ClaudeAccountRefused):
                folders.append(load_claude_account_binding(label).config_dir)
    found = [path for folder in folders for path in folder.glob(f"projects/*/{session}.jsonl")]
    return found[0] if len(found) == 1 else None


def compactions(session: str) -> int | None:
    """The events that the dispatcher's supervisor counts. None, never 0, when nobody can tell."""
    path = transcript(session)
    summary = parse_claude_compactions(path, session_id=session) if path else None
    return None if summary is None else summary.compaction_count


def _limit() -> int:
    limit = _handoff_compaction_limit(get_profile(PROFILE))
    if limit is None:
        raise ValueError("no compaction limit for coordinators")
    return limit


@dataclass
class Handover:
    database: Path
    count: Callable[[str], int | None] = compactions
    now: Callable[[], float] = time.time
    _looked: tuple[str, float] = ("", 0)
    _blind: float | None = field(default=None)

    def lease(self, thread: str) -> Lease | None:
        """The claim that this conversation holds now."""
        store = SessionStreamStore(SessionStreamDatabase(self.database))
        with store._read_snapshot() as connection:
            row = connection.execute(
                "SELECT * FROM stream_leases WHERE state = 'active' AND holder_kind = ? AND holder_harness = ? "
                "AND holder_task_id = ?",
                (HolderKind.APP_THREAD.value, T3_HOLDER_HARNESS, thread.removeprefix("mcp:")),
            ).fetchone()
            return store._lease_from_row(row) if row else None

    def step(self, waker: Waker) -> str | None:
        """One look. A word holds the mail back, None lets the waker go on."""
        try:
            return self._step(waker)
        except Damaged:
            day = datetime.fromtimestamp(self.now(), UTC).date().isoformat()
            text = "has a damaged hand-over record, handover.json in its folder. Its mail waits until that is repaired."
            self._tell_cto(waker, f"damaged-{waker.t3.thread}-{day}", text)
            return "handover"

    def _step(self, waker: Waker) -> str | None:
        lease = self.lease(waker.t3.thread) if self.database.is_file() else None
        if lease is None:
            self._cannot_count(waker, waker.t3.thread, "the store shows no claim of its conversation")
            return None
        session, folder = lease.holder.instance_id, _folder(lease.stream_id, self.database)
        with _open(folder) as record:
            if record and record.sent and record.sent != DONE:
                return self._follow(waker, lease, folder, record)
            if record and record.session == session and record.note:
                return self._pass_on(waker, lease, folder, record)
            try:
                if record and record.session == session:
                    self._ask(waker, lease, folder, record)
                else:
                    self._look(waker, lease, folder)
            except (OSError, sqlite3.Error, AuthorityServiceError, ValueError, UnitError) as exc:
                # A fault in asking must not cost the seat its mail. The next look tries again.
                print(f"The hand-over request waits: {type(exc).__name__}.", file=sys.stderr)
        return None

    def _look(self, waker: Waker, lease: Lease, folder: Path) -> None:
        session = lease.holder.instance_id
        if self._looked[0] == session and self.now() - self._looked[1] < timing()["renew_seconds"]:
            return  # a long session takes a second to read
        self._looked = (session, self.now())
        count = self.count(session)
        if count is None:
            self._cannot_count(waker, session, "the record of its Claude session cannot be read")
            return
        self._blind = None
        if count >= _limit():
            # Written first, so that no note can be newer than the request and still unasked.
            self._ask(waker, lease, folder, _write(folder, Record(session, count, self.now())))

    def _cannot_count(self, waker: Waker, key: str, reason: str) -> None:
        """A seat that nobody counts would run until it is full, so claude-cto hears of it once a day."""
        now = self.now()
        self._blind = now if self._blind is None else self._blind
        if now - self._blind >= load_config_data("coordinator_reporting.yaml")["context_unknown_alert_seconds"]:
            with contextlib.suppress(OSError, sqlite3.Error, AuthorityServiceError, ValueError):
                day = datetime.fromtimestamp(now, UTC).date().isoformat()
                self._tell_cto(waker, f"uncounted-{key}-{day}", f"will not be asked to hand over: {reason}.")

    def _ask(self, waker: Waker, lease: Lease, folder: Path, record: Record) -> None:
        now, wait = self.now(), timing()["quiet_seconds"]
        if record.told == 3 or (record.told and now - record.last < wait):
            return
        if record.told == 2:
            text = (
                f"was asked twice to hand over after {record.count} compactions and has not answered. Its context may "
                "soon be full. Nothing was stopped, and its mail goes on."
            )
            self._tell_cto(waker, f"unanswered-{record.session}", text)
        else:
            self._request(waker, lease, record)
        _write(folder, replace(record, told=record.told + 1, last=now))

    def _request(self, waker: Waker, lease: Lease, record: Record) -> None:
        """The supervisor's request, with the one command that a seat has in place of a turn's receipt."""
        command = shlex.join(
            [sys.executable, "-I", "-m", __spec__.name, "ready", "--database", str(self.database), "NOTE"]
        )
        body = {
            "schema": REQUEST_SCHEMA,
            "action": "handoff",
            "urgent": True,
            "stream": lease.stream_id,
            "session": record.session,
            "trigger": "compactions",
            "boundary_compactions": _limit(),
            "compaction_count": record.count,
            "requested_at": datetime.fromtimestamp(record.asked, UTC).isoformat(),
            "reminder": record.told > 0,
            "instruction": (
                # A coordinator that was refused once will not try again unless it is told to.
                ("Second request: no note was accepted yet. Run the command also if it refused before. " * record.told)
                + "Compaction handoff limit reached. Settle this request, it is for you and not for the next session. "
                "Finish the active decision and start no new workers. Write your "
                "handoff note now: the open work, each running worker with its run nonce, what you promised, and the "
                f"next actions. Then run: {command} with the note's absolute path in place of NOTE, and end your "
                "turn. A fresh session of this same conversation then begins with your note. Your workers go on, and "
                "mail waits for the new session."
            ),
        }
        key = f"coordinator-handoff:{waker.t3.thread}:{record.session}:{record.told + 1}"
        _publish(
            waker,
            recipients=[waker.recipient],
            kind="request",
            body=json.dumps(body, sort_keys=True),
            correlation_id=f"coordinator-handoff:{lease.stream_id}",
            idempotency_key=key,
        )

    def _tell_cto(self, waker: Waker, key: str, text: str) -> None:
        _publish(
            waker,
            recipients=[DURABLE_CTO_RECIPIENT],
            kind="message",
            body=f"The T3 Code seat {waker.recipient} {text}",
            idempotency_key=f"seat-handover-{key}",
        )

    def _report(self, waker: Waker, folder: Path, record: Record, text: str) -> Record:
        if record.reported:
            return record
        self._tell_cto(waker, f"stuck-{record.session}", text)
        return _write(folder, replace(record, reported=True))

    def _overdue(self, waker: Waker, folder: Path, record: Record, state: str) -> str:
        if self.now() - record.ready >= timing()["quiet_seconds"]:
            text = (
                f"is ready to hand over, but its fresh session has not begun: {state}. Its mail waits. The note is "
                f"{record.note}. To go on by hand, send it to the conversation with t3 thread send --fresh."
            )
            self._report(waker, folder, record, text)
        return "handover"

    def _pass_on(self, waker: Waker, lease: Lease, folder: Path, record: Record) -> str:
        """The note is there. Wait for the end of the turn, then send the first message."""
        page = waker.read()
        if page["thread"]["archived"]:
            return self._overdue(waker, folder, record, "the conversation is archived")
        if not waker.idle(page):
            return self._overdue(waker, folder, record, "its turn or a question is still open")
        if waker.stopped(page):
            return "stopped"
        for run in page["recentRuns"]:
            if run["status"] == "queued":
                waiting = waker.t3.call("t3_queue", action="read", queuedRunId=run["runId"])
                if not _OUR_WAKE.fullmatch(waiting["text"]):
                    return self._overdue(waker, folder, record, "another message waits in the conversation")
                # Our own wake would give the mail to the old session. Fleet still has it.
                waker.t3.call("t3_queue", action="cancel", queuedRunId=run["runId"])
                return "recheck"
        if fault := note_fault(Path(record.note), record.asked):
            return self._overdue(waker, folder, record, f"the note {fault}")
        return self._send(waker, lease, folder, _write(folder, replace(record, sent=SENDING)))

    def _send(self, waker: Waker, lease: Lease, folder: Path, record: Record) -> str:
        """Safe to repeat: T3 Code answers the same request ID with the run that it already has."""
        text = (
            f"You are the coordinator of {lease.stream_id}, in a fresh session of the same conversation. The session "
            f"before you has handed over. First read its note, all of it: {record.note}\n"
            "Then name the open work from the note and go on with it. Your workers went on running and report to you. "
            "Mail that arrived meanwhile waited for you."
        )
        sent = waker.t3.call(
            "t3_thread_send", message=text, mode="queue", freshContext=True, clientRequestId=self._key(waker, record)
        )
        if sent["threadId"] != waker.t3.thread or not sent["messageId"].endswith(
            ":thread-send:" + self._key(waker, record)
        ):
            raise RuntimeError("wrong send receipt")
        _write(folder, replace(record, sent=sent["runId"]))
        return "handover"

    @staticmethod
    def _key(waker: Waker, record: Record) -> str:
        return "handover-" + hashlib.sha256(f"{waker.t3.thread} {record.session}".encode()).hexdigest()

    def _follow(self, waker: Waker, lease: Lease, folder: Path, record: Record) -> str | None:
        """The first message is on its way. Mail waits until the turn that it began has ended."""
        page = waker.read()
        # Read the claim after T3 Code: a turn that has ended took the claim before that.
        current = self.lease(waker.t3.thread)
        fresh = current is not None and current.holder.instance_id != record.session
        if record.sent == SENDING:
            ours = [
                item["runId"]
                for item in page["items"]
                if (item.get("messageId") or "").endswith(":thread-send:" + self._key(waker, record))
            ]
            if ours:
                record = _write(folder, replace(record, sent=ours[0]))
            elif not fresh:
                return self._send(waker, lease, folder, record)
            else:
                # Somebody else began this session. A second fresh one would throw its work away.
                text = f"got a fresh session that may not know the note {record.note}. Send it the path if so."
                _write(folder, replace(self._report(waker, folder, record, text), sent=DONE))
                return None
        status = {run["runId"]: run["status"] for run in page["recentRuns"]}.get(record.sent)
        if not fresh:
            if status in ENDED and not record.reported:
                text = (
                    f"did not get its fresh session: the first message ended as {status}. Its mail waits. The note is "
                    f"{record.note}. Look why Claude did not start, then send the note with t3 thread send --fresh."
                )
                record = self._report(waker, folder, record, text)
            return self._overdue(waker, folder, record, "the first message has not started a new session")
        if status is not None and status not in ENDED:
            return "handover"
        if status in ("failed", "cancelled"):
            text = f"has its fresh session, but the first turn {status}. Check that it knows the note {record.note}."
            record = self._report(waker, folder, record, text)
        _write(folder, replace(record, sent=DONE))
        return None


def ready(stream: str, session: str, database: Path, note: Path, now: float) -> None:
    """The seat's answer. Raises one sentence when the hand-over cannot begin."""
    folder = _folder(stream, database)
    with _open(folder) as record:
        if record is None or record.session != session:
            raise Refused("Nobody has asked this session to hand over, so go on with your work.")
        if record.sent:
            raise Refused("The hand-over is already under way, so end your turn now.")
        if not note.is_absolute():
            raise Refused("Give the absolute path of the note.")
        if fault := note_fault(note, record.asked):
            raise Refused(f"The note {fault}, so write it now and run this command again.")
        _write(folder, replace(record, note=str(note), ready=now))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    command = parser.add_subparsers(dest="command", required=True).add_parser(
        "ready", help="For the seat: the note is written and the fresh session may begin"
    )
    command.add_argument("--database", type=Path, help="Default: the store of this host")
    command.add_argument("note", type=Path)
    options = parser.parse_args(argv)
    try:
        stream, session = os.environ["SESSION_STREAM_ID"], os.environ["SESSION_STREAM_INSTANCE_ID"]
    except KeyError:
        print("Only a coordinator in T3 Code can run this command.", file=sys.stderr)
        return 2
    try:
        ready(stream, session, options.database or default_database_path(), options.note, time.time())
    except SeatBusy:
        print("The hand-over is being looked at right now, so run this command again.", file=sys.stderr)
        return 2
    except (Refused, UnitError) as exc:
        print(exc, file=sys.stderr)
        return 2
    print("Your note is accepted. End your turn now. A fresh session of this conversation begins with it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

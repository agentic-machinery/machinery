"""Opt-in Fleet waiter for a coordinator in a local T3 Code v0.1.18 thread."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import signal
import sqlite3
import sys
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from threading import Event
from typing import Any, Protocol

from lu_machinery.common import json_depth
from lu_machinery.dispatcher import seat_parent
from lu_machinery.fleet_comms import peer_relay, seat_wait
from lu_machinery.fleet_comms.authority import DURABLE_CTO_RECIPIENT, AuthorityDelivery, AuthorityService
from lu_machinery.orchestration import pr_wait
from lu_machinery.orchestration.issue_stream_audit import load_registry
from lu_machinery.orchestration.task_family.storage import atomic_write_json
from lu_machinery.session_streams.db import SessionStreamDatabase, default_database_path
from lu_machinery.session_streams.model import Lease, parse_timestamp
from lu_machinery.session_streams.store import T3_HOLDER_HARNESS, SessionStreamStore
from lu_machinery.session_streams.t3_code import timing
from lu_machinery.session_streams.t3_handover import ENDED, Handover

_PROTOCOL = "2026-07-28"
_LOOPBACK = "127.0.0.1"  # not-a-parameter: bearer credentials must never leave IPv4 loopback
_SENDER = "t3-waker"  # not-a-parameter: stable producer identity for Fleet idempotency


class Thread(Protocol):
    @property
    def thread(self) -> str: ...

    def call(self, name: str, **args: Any) -> dict[str, Any]: ...


@dataclass(frozen=True)
class T3:
    """Stateless MCP requests. Only the server's send operation can start a turn."""

    port: int
    token_file: Path
    thread: str
    timeout: float

    def call(self, name: str, **args: Any) -> dict[str, Any]:
        meta = {
            "io.modelcontextprotocol/protocolVersion": _PROTOCOL,
            "io.modelcontextprotocol/clientCapabilities": {},
            "io.modelcontextprotocol/clientInfo": {"name": "fleet-waker", "version": "1"},
        }
        request = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": {"threadId": self.thread, **args}, "_meta": meta},
        }
        headers = {
            "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
            "Mcp-Protocol-Version": _PROTOCOL, "Mcp-Method": "tools/call", "Mcp-Name": name,
            "Authorization": "Bearer " + self.token_file.read_text().strip(),
        }
        # No proxy, redirects, provider environment, or response text in diagnostics.
        with closing(HTTPConnection(_LOOPBACK, self.port, timeout=self.timeout)) as conn:
            conn.request("POST", "/mcp", json.dumps(request), headers)
            response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError("T3 unavailable")
            envelope = json_depth.loads(response.read(), max_depth=64)  # not-a-parameter: parser bound for nested MCP envelopes
        result = envelope["result"]
        if envelope["id"] != 1 or result.get("isError") or not isinstance(result.get("structuredContent"), dict):
            raise RuntimeError("T3 refused request")
        return dict(result["structuredContent"])


def _digest(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def mail_owner(subject: str, body: str, key: str) -> str:
    """The way that also reports a CTO seat that is down. Its settings come from this program's environment."""
    from lu_machinery.ops.context_guard import owner_email_sender

    return owner_email_sender(lambda line: print(line, file=sys.stderr))(subject, body, key)


@dataclass(frozen=True)
class Waker:
    root: Path
    recipient: str
    holder: Path
    t3: Thread
    handover: Handover | None = None
    mail: Callable[[str, str, str], str] = mail_owner
    now: Callable[[], float] = time.time

    def forward(self, fact: dict[str, Any]) -> None:
        """Give a watcher fact a Fleet delivery before its watcher can forget it."""
        body = json.dumps(fact, sort_keys=True)
        with AuthorityService(root=self.root) as service:
            service.publish_message(
                sender=_SENDER, recipients=[self.recipient], kind="seat-event", body=body,
                idempotency_key="seat-event-" + _digest(self.recipient, body),
            )

    def tick(self, **options: Any) -> str:
        # Whoever changes the binding by hand takes this same lock exclusively.
        # The hand-over to a fresh session runs here, under the lock, and keeps the binding.
        with self.holder.open() as gate:
            try:
                fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "held"
            if gate.read().strip() != f"{self.recipient} {self.t3.thread}":
                return "off"
            if claim := self.terminal():
                self.overdue(claim)
                return "held"
            if self.handover and (state := self.handover.step(self)):
                return state
            event, ok = seat_wait.run_seat_wait(
                recipient=self.recipient, root=self.root, before_report=self.forward, **options,
            )
            if not ok:
                raise RuntimeError("Fleet wait unavailable")
            if event["event"] != "mail":
                return str(event["event"])
            return self.wake(event["mail"]["delivery_id"])

    def terminal(self) -> Lease | None:
        """The terminal's claim on this very seat. Its coordinator reads the mail, and a turn here would be refused.

        The launcher refuses beside such a claim until it is released, also when it has run out.
        """
        stream = seat_parent.stream_of(self.recipient)
        if self.recipient == DURABLE_CTO_RECIPIENT:
            # Several streams share the CTO's mailbox. Its own is the first.
            stream = f"epic:{load_registry()['epics'][0]}"
        if stream is None or self.handover is None or not self.handover.database.is_file():
            return None
        claim = SessionStreamStore(SessionStreamDatabase(self.handover.database)).lease_projection(stream)
        return claim[0] if claim and claim[1] == "active" and claim[0].holder.harness != T3_HOLDER_HARNESS else None

    def overdue(self, claim: Lease) -> None:
        """A terminal that died without a release would hold the mail for ever, and nobody would hear of it."""
        if parse_timestamp(claim.expires_at).timestamp() <= self.now():
            self.alarm(
                "terminal-gone-" + _digest(self.t3.thread, claim.lease_id),
                f"The terminal's claim on the seat of {self.recipient} has run out and was not released. Its mail waits "
                "until the terminal goes on or the claim is released.",
                "The CTO's seat is blocked",
                "The CTO's old place in the terminal went silent without giving the seat back. The CTO in T3 Code cannot "
                "work until that is released. Tell the guard who oversees T3 Code.",
            )

    def read(self) -> dict[str, Any]:
        page = self.t3.call(
            "t3_thread_read", view="messages",
            limit=100, runLimit=50,  # not-a-parameter: full history window allowed by the v0.1.18 MCP schema
        )
        if page["thread"]["threadId"] != self.t3.thread:
            raise RuntimeError("wrong thread")
        return page

    def idle(self, page: dict[str, Any]) -> bool:
        thread = page["thread"]
        # "waiting" without an active run or a request: the turn is over, only a background command still works.
        return (thread["pendingRequestCount"] == 0 and not thread.get("pendingQuestionRequestIds")
                and thread["activeRunId"] is None and thread["status"] in ENDED | {"idle", "queued", "waiting"})

    def wake(self, did: str) -> str:
        if not re.fullmatch(r"authority-delivery_[0-9a-f]{32}", did):
            raise ValueError("unexpected delivery id")
        with AuthorityService(root=self.root) as service:
            delivery = service.get_delivery(did)
        if delivery.recipient != self.recipient or delivery.state not in {"queued", "running"}:
            return "handled"
        if delivery.state == "running" and (
            not delivery.lease_expires_at or delivery.lease_expires_at > seat_wait._iso_utc(seat_wait._utc_now())
        ):
            return "held"
        line = f"You have mail {did}"
        # A fresh fence means the previous turn took the mail but its lease
        # expired. The coordinator must recover its effect by delivery ID.
        key = _digest(self.t3.thread, did, str(delivery.fence_token))
        page = self.read()
        if page["thread"]["archived"]:
            return self.fault(delivery, "archived-" + key, "The coordinator thread is archived.")
        if not self.idle(page):
            return "busy"
        # The seat can have answered "ready" while we waited for mail. It does so inside its turn, so with
        # the turn over the answer is there. This mail then belongs to the fresh session.
        if self.handover and (state := self.handover.step(self)):
            return state

        runs = {run["runId"]: run["status"] for run in page["recentRuns"]}
        if self.stopped(page):
            return "stopped"
        # Queue entries have no visible user_message until started. Keep only
        # their run receipts so cancellation survives a lost response/restart.
        for attempt in range(2):
            base = f"fleet-{key}-{attempt}"
            receipt = self.root / "seat_wait_state" / f"t3-{base}.json"
            request = base
            try:
                paused = json_depth.loads(receipt.read_text(), max_depth=1)  # not-a-parameter: flat receipt object
            except FileNotFoundError:
                paused = None
            if paused is not None:
                run = paused["run"]
                request = paused["request"]
                if runs.get(run) == "queued":
                    queue = self.t3.call("t3_queue", action="read", queuedRunId=run)
                    if queue["queuedRunId"] != run or queue["text"] != line or queue["truncated"]:
                        return "held"
                    # T3 rejects cancellation if the run has since started.
                    self.t3.call("t3_queue", action="cancel", queuedRunId=run)
                    return "recheck"
                if runs.get(run) == "cancelled":
                    request = base + "-" + _digest(run)
                elif run not in runs:
                    raise RuntimeError("unknown queued run")
            marker = next((
                item for item in page["items"]
                if item["type"] == "user_message" and item["visibility"] == "local"
                and item["sourceThreadId"] == self.t3.thread and item["createdBy"] == "agent"
                and item["creationSource"] == "mcp" and not item.get("senderThreadId") and item["text"] == line
                and (item["messageId"] or "").endswith(":thread-send:" + request)
            ), None)
            if marker is not None and marker["runId"] in runs:
                if runs[marker["runId"]] not in ENDED:
                    return "busy"
                continue
            with AuthorityService(root=self.root) as service:
                if service.get_delivery(did) != delivery:
                    return "handled"
            if self.terminal():
                return "held"
            # Unlike the CLI, this tool has no answer branch even when a
            # question opens during the send. Replay uses the same server key.
            sent = self.t3.call("t3_thread_send", message=line, mode="queue", clientRequestId=request)
            if sent["threadId"] != self.t3.thread or not sent["messageId"].endswith(":thread-send:" + request):
                raise RuntimeError("wrong send receipt")
            # A replay can find an old run outside the recent history window.
            if sent["status"] in ENDED:
                continue
            if sent["status"] == "queued":
                atomic_write_json(receipt, {"request": request, "run": sent["runId"]})
            return "sent"
        return self.fault(delivery, key, "Two T3 turns ended without taking mail. Check the seat gate.")

    def _released(self, run: str) -> Path:
        return self.root / "seat_wait_state" / f"t3-stop-{_digest(self.t3.thread, run)}.json"

    def stopped(self, page: dict[str, Any]) -> bool:
        """Leave a stopped conversation alone until a person writes in it or claude-cto releases that Stop.

        T3 v0.1.18 marks only a stopped run as interrupted. A crash gives cancelled or failed.
        """
        order = {run["runId"]: run["ordinal"] for run in page["recentRuns"]}
        stops = [run["runId"] for run in page["recentRuns"] if run["status"] == "interrupted"]
        last = max(stops, key=order.__getitem__, default=None)
        if last is None or self._released(last).exists():
            return False
        while True:
            messages = [item for item in page["items"] if item["type"] == "user_message" and item["runId"] in order]
            if any(item["createdBy"] == "user" and order[item["runId"]] > order[last] for item in messages):
                self.release(last)
                return False
            # A long conversation since then fills more than one page. Read back to the Stop itself.
            earlier = page.get("earlierPosition")
            if earlier is None or any(order[item["runId"]] <= order[last] for item in messages):
                break
            page = self.t3.call(
                "t3_thread_read", view="messages", beforePosition=earlier,
                limit=100, runLimit=0,  # not-a-parameter: page size allowed by the v0.1.18 MCP schema
            )
        self.alarm(
            "owner-stop-" + _digest(self.t3.thread, last),
            f"The owner stopped {self.recipient}. Its mail waits and nothing wakes it until a person writes in the "
            f"conversation. To release this Stop yourself, run the waker's command once with --release {last}",
            "The CTO is stopped and work waits",
            "Somebody pressed Stop in the CTO's conversation in T3 Code. Work waits there, and nothing wakes the CTO "
            "until you write in that conversation. One line is enough.",
            wait=True,
        )
        return True

    def alarm(self, key: str, body: str, subject: str, text: str, *, wait: bool = False) -> None:
        """Tell claude-cto once. For the CTO's own seat that is the one that stands still, so the owner gets one e-mail.

        After a Stop the owner has a minute to write on. A mail that surely failed is tried again after a minute.
        """
        if self.recipient != DURABLE_CTO_RECIPIENT:
            with AuthorityService(root=self.root) as service:
                service.publish_message(
                    sender=_SENDER, recipients=[DURABLE_CTO_RECIPIENT], kind="wake-fault", body=body, idempotency_key=key,
                )
            return
        record = self.root / "seat_wait_state" / f"t3-owner-{_digest(key)}.json"
        try:
            last = json_depth.loads(record.read_text(), max_depth=1)  # not-a-parameter: flat record
        except FileNotFoundError:
            last = {"at": self.now() if wait else 0, "mail": "waits"}
            atomic_write_json(record, last)
        if last["mail"] in ("sent", "unconfirmed") or self.now() - last["at"] < timing()["renew_seconds"]:
            return
        print(body, file=sys.stderr)  # this seat has no letter that names the run for --release
        # Written first: after a crash in here nobody knows whether it went out. One more try, and never a third.
        atomic_write_json(record, {"at": self.now(), "mail": "unconfirmed" if last["mail"] == "cut off" else "cut off"})
        atomic_write_json(record, {"at": self.now(), "mail": self.mail(subject, text, key)})

    def release(self, run: str) -> None:
        atomic_write_json(self._released(run), {"released": run})

    def fault(self, delivery: AuthorityDelivery, key: str, reason: str) -> str:
        with AuthorityService(root=self.root) as service:
            if service.get_delivery(delivery.delivery_id) != delivery:
                return "handled"
        self.alarm(
            "wake-fault-" + key, f"{reason} Pending delivery {delivery.delivery_id} for {self.recipient}.",
            "The CTO does not get its mail",
            f"{reason} Mail waits for the CTO in T3 Code, and its waker has stopped. Tell the guard who oversees T3 Code.",
        )
        return "fault"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recipient", required=True)
    parser.add_argument("--thread", required=True)
    parser.add_argument("--holder", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--tasks-dir", type=Path)
    parser.add_argument("--database", type=Path, help="Store with the seat's claim, for the hand-over. Default: this host's")
    parser.add_argument("--pr", action="append", type=pr_wait.parse_pr_ref, default=[])
    parser.add_argument("--watch-parent")
    parser.add_argument("--release", metavar="RUN", help="claude-cto only: allow wakes after this stopped run, and end")
    parser.add_argument("--once", action="store_true", help="Probe once and print a body-free status")
    args = parser.parse_args(argv)
    if any(os.environ.get(key) for key in ("LU_WRITE_BOUNDARY_BROKER", "LU_INBOX_WORKER", peer_relay.RELAY_ENV)):
        parser.error("run on the authority host outside a worker or seat consumer")
    cto = not args.watch_parent and args.recipient == DURABLE_CTO_RECIPIENT
    try:
        root = seat_wait._resolve_plane_root(args.root)
        config = seat_wait.load_seat_wait_config()
    except (seat_wait.PlaneRootAnchorError, ValueError, TypeError):
        parser.error("Fleet root or configuration unavailable")
    interval = config.poll_interval_seconds
    if not math.isfinite(interval) or interval <= 0:
        parser.error("Fleet polling interval must be finite and positive")
    handover = Handover(args.database or default_database_path())
    waker = Waker(root, args.recipient, args.holder, T3(args.port, args.token_file, args.thread, interval), handover)
    if args.release:
        if not re.fullmatch(r"\S+:ordinal:[0-9]+", args.release):
            parser.error("name the run from the message about the Stop")
        waker.release(args.release)
        print("released")
        return 0
    stopped = Event()
    if not args.once:
        signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    while not stopped.is_set():
        try:
            result = waker.tick(
                config=config, timeout=0 if args.once else interval, tasks_dir=args.tasks_dir, prs=args.pr,
                watch_parent_task_id=args.watch_parent, watch_cto_tasks=cto,
                watch_initiator=None if args.watch_parent or cto else args.recipient,
            )
        except (OSError, sqlite3.Error, HTTPException, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
            print("T3 wake unavailable", file=sys.stderr)
            result = "unknown"
        if args.once or result in {"fault", "off"}:
            print(result)
            return 3 if result in {"unknown", "fault"} else 0
        if result not in {"timeout", "workers", "pr", "recheck"}:
            stopped.wait(interval)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

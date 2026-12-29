"""Opt-in Fleet waiter for a coordinator in a local T3 Code v0.1.18 thread."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from time import sleep
from typing import Any, Protocol

from lu_machinery.common import json_depth
from lu_machinery.fleet_comms import peer_relay, seat_wait
from lu_machinery.fleet_comms.authority import DURABLE_CTO_RECIPIENT, AuthorityService
from lu_machinery.orchestration import pr_wait
from lu_machinery.orchestration.task_family.storage import atomic_write_json

_PROTOCOL = "2026-07-28"
_POLL = 5.0
_TERMINAL = {"completed", "failed", "interrupted", "cancelled", "rolled_back"}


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
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=15)) as conn:
            conn.request("POST", "/mcp", json.dumps(request), headers)
            response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError("T3 unavailable")
            envelope = json_depth.loads(response.read(), max_depth=64)
        result = envelope["result"]
        if envelope["id"] != 1 or result.get("isError") or not isinstance(result.get("structuredContent"), dict):
            raise RuntimeError("T3 refused request")
        return dict(result["structuredContent"])


def _digest(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


@dataclass(frozen=True)
class Waker:
    root: Path
    recipient: str
    holder: Path
    t3: Thread

    def forward(self, fact: dict[str, Any]) -> None:
        """Give a watcher fact a Fleet delivery before its watcher can forget it."""
        body = json.dumps(fact, sort_keys=True)
        with AuthorityService(root=self.root) as service:
            service.publish_message(
                sender="t3-waker", recipients=[self.recipient], kind="seat-event", body=body,
                idempotency_key="seat-event-" + _digest(self.recipient, body),
            )

    def tick(self, **options: Any) -> str:
        # Stand-in for the holder gate. Hand-over takes this same lock exclusively
        # and clears the binding until the successor is ready in the same thread.
        with self.holder.open() as gate:
            try:
                fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "held"
            if gate.read().strip() != f"{self.recipient} {self.t3.thread}":
                return "off"
            event, ok = seat_wait.run_seat_wait(
                recipient=self.recipient, root=self.root, before_report=self.forward, **options,
            )
            if not ok:
                raise RuntimeError("Fleet wait unavailable")
            if event["event"] != "mail":
                return str(event["event"])
            return self.wake(event["mail"]["delivery_id"])

    def wake(self, did: str) -> str:
        if not re.fullmatch(r"authority-delivery_[0-9a-f]{32}", did):
            raise ValueError("unexpected delivery id")
        with AuthorityService(root=self.root) as service:
            delivery = service.get_delivery(did)
        if delivery.recipient != self.recipient or delivery.state not in {"queued", "running"}:
            return "settled"
        if delivery.state == "running" and (
            not delivery.lease_expires_at or delivery.lease_expires_at > seat_wait._iso_utc(seat_wait._utc_now())
        ):
            return "held"
        line = f"You have mail {did}"
        # A fresh fence means the previous turn took the mail but its lease
        # expired. The coordinator must recover its effect by delivery ID.
        key = _digest(self.t3.thread, did, str(delivery.fence_token))
        page = self.t3.call("t3_thread_read", view="messages", limit=100, runLimit=50, maxCharsPerItem=256)
        thread = page["thread"]
        if thread["threadId"] != self.t3.thread or thread["archived"]:
            raise RuntimeError("wrong or archived thread")
        if (thread["pendingRequestCount"] != 0 or thread.get("pendingQuestionRequestIds")
                or thread["activeRunId"] is not None or thread["status"] not in _TERMINAL | {"idle", "queued"}):
            return "busy"

        runs = {run["runId"]: run["status"] for run in page["recentRuns"]}
        # Queue entries have no visible user_message until started. Keep only
        # their run receipts so cancellation survives a lost response/restart.
        for attempt in range(2):
            base = f"fleet-{key}-{attempt}"
            receipt = self.root / "seat_wait_state" / f"t3-{base}.json"
            request = base
            try:
                paused = json_depth.loads(receipt.read_text(), max_depth=2)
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
                if runs[marker["runId"]] not in _TERMINAL:
                    return "busy"
                continue
            with AuthorityService(root=self.root) as service:
                if service.get_delivery(did) != delivery:
                    return "settled"
            # Unlike the CLI, this tool has no answer branch even when a
            # question opens during the send. Replay uses the same server key.
            sent = self.t3.call("t3_thread_send", message=line, mode="queue", clientRequestId=request)
            if sent["threadId"] != self.t3.thread or not sent["messageId"].endswith(":thread-send:" + request):
                raise RuntimeError("wrong send receipt")
            # A replay can find an old run outside the recent history window.
            if sent["status"] in _TERMINAL:
                continue
            if sent["status"] == "queued":
                atomic_write_json(receipt, {"request": request, "run": sent["runId"]})
            return "sent"
        with AuthorityService(root=self.root) as service:
            if service.get_delivery(did) != delivery:
                return "settled"
            service.publish_message(
                sender="t3-waker", recipients=[DURABLE_CTO_RECIPIENT], kind="wake-fault",
                body=f"Two T3 turns ended without taking {did} for {self.recipient}. Check the seat gate.",
                idempotency_key="wake-fault-" + key,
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
    parser.add_argument("--pr", action="append", type=pr_wait.parse_pr_ref, default=[])
    parser.add_argument("--watch-parent")
    parser.add_argument("--once", action="store_true", help="Probe once and print a body-free status")
    args = parser.parse_args(argv)
    if any(os.environ.get(key) for key in ("LU_WRITE_BOUNDARY_BROKER", "LU_INBOX_WORKER", peer_relay.RELAY_ENV)):
        parser.error("run on the authority host outside a worker or seat consumer")
    cto = not args.watch_parent and args.recipient == DURABLE_CTO_RECIPIENT
    try:
        root = seat_wait._resolve_plane_root(args.root)
    except seat_wait.PlaneRootAnchorError:
        parser.error("Fleet root unavailable")
    waker = Waker(root, args.recipient, args.holder, T3(args.port, args.token_file, args.thread))
    while True:
        try:
            result = waker.tick(
                timeout=0 if args.once else _POLL, tasks_dir=args.tasks_dir, prs=args.pr,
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
            sleep(_POLL)


if __name__ == "__main__":
    raise SystemExit(main())

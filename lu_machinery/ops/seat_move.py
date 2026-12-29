"""One guarded T3 Code trial per stream. See docs/runbooks/t3-code-seat-move.md.

Only the guard and system timer have access to the private seat directory.
The local control adapter is the boundary to the gate, keeper and mail waker.
It fences and deduplicates mutations by (seat, number, operation), including
late children of a killed caller. No callback or executable comes from state.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import secrets
import subprocess
import sys
from contextlib import suppress
from dataclasses import asdict, dataclass
from os import fstat
from pathlib import Path
from time import time
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import state_root
from lu_machinery.fleet_comms.authority import DURABLE_CTO_RECIPIENT
from lu_machinery.ops.cto_service import PROBE_SECONDS, START_SECONDS
from lu_machinery.orchestration.task_family.storage import advisory_lock, atomic_write_json

CONTROL = "/usr/libexec/lu-seat-control"
PHASES = {"checked", "refused", "stopping", "finding", "trial", "moved", "returning", "notifying", "returned"}


class Refused(RuntimeError):
    pass


def require(ok: bool, reason: str) -> None:
    if not ok:
        raise Refused(reason)


def seat_directory(seat: str) -> Path:
    return state_root() / "seat-move" / seat


# Both launchers get the coordinator service's startup window. Each local
# request is bounded by one probe interval or the remaining trial, if shorter.
def command(executable: str, *args: str, payload: str = "", timeout: float = PROBE_SECONDS) -> str:
    require(timeout > 0, "deadline reached")
    try:
        if executable == CONTROL and not args:
            return subprocess.run(
                ["/usr/libexec/lu-seat-control"],
                input=payload,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=timeout,
                check=True,
            ).stdout
        require(executable == "/usr/bin/systemctl" and not payload, "unsupported local command")
        return subprocess.run(
            ["/usr/bin/systemctl", *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
            check=True,
        ).stdout
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise Refused("local command unavailable") from exc


def arm(seat: str) -> None:
    # The recurring timer also retries interrupted rollback and notification.
    unit = f"lu-seat-move@{seat}"
    timer = unit + ".timer"
    command("/usr/bin/systemctl", "start", timer)
    properties = command(
        "/usr/bin/systemctl",
        "show",
        timer,
        "--property=UnitFileState,ActiveState,Persistent,Unit",
    )
    require(
        {"UnitFileState=enabled", "ActiveState=active", "Persistent=yes", f"Unit={unit}.service"}
        <= set(properties.splitlines()),
        "persistent timer unavailable",
    )


@dataclass
class Move:
    seat: str
    number: str
    phase: str = "refused"
    kind: str = ""
    lease: str = ""
    note: str = ""
    deadline: float = 0
    thread: str = ""
    challenge: str = ""

    def save(self, phase: str) -> None:
        self.phase = phase
        atomic_write_json(seat_directory(self.seat) / "move.json", asdict(self))

    def call(self, operation: str, **fields: str) -> dict[str, Any]:
        """One JSON request on stdin, one flat reply on stdout.

        Reads must be fresh. The controller binds the check to its original
        lease, revalidates it and the handover at stop-old and blocks old
        wakeups until ensure-old. Find returns only a unique marked thread.
        Holder checks the live, unexpired lease of this trial and thread
        (or the resumed old launcher). Seal fences late effects before stop.
        New-gone requires an empty service cgroup including all descendants.
        Release is fenced to this check's exact new claim, never a force close.
        """
        # A reply is evidence for one operation of one trial only. In
        # particular, never put the expected answer in a proof request.
        key = {"seat": self.seat, "number": self.number, "operation": operation}
        timeout = float(PROBE_SECONDS)
        if self.phase in ("stopping", "finding", "trial"):
            timeout = min(timeout, self.deadline - time())
        raw = command(CONTROL, payload=json.dumps({**key, "kind": self.kind, **fields}), timeout=timeout)
        try:
            reply = json_depth.loads(raw, max_depth=1)
        except (ValueError, RecursionError) as exc:
            raise Refused("unreadable control reply") from exc
        if not isinstance(reply, dict) or not key.items() <= reply.items() or reply.get("ok") is not True:
            raise Refused(f"{operation} unconfirmed")
        return reply

    def inspect(self, *, report: bool) -> bool:
        path = seat_directory(self.seat) / "handover.md"
        try:
            with path.open("rb") as handle:
                body = handle.read()
                fresh = bool(body.strip()) and 0 <= time() - fstat(handle.fileno()).st_mtime <= START_SECONDS
                self.note = hashlib.sha256(body).hexdigest()
        except OSError:
            fresh = False
        try:
            facts = self.call("inspect")
        except Refused:
            facts = {}
        self.kind = facts.get("kind", "")
        self.lease = facts.get("lease", "")
        points = {
            "fresh handover": fresh,
            "no unfinished mail": facts.get("mail_idle") is True,
            "no owner question": facts.get("owner_clear") is True,
            "return dry run": self.kind in ("cto", "turn")
            and isinstance(self.lease, str)
            and bool(self.lease)
            and facts.get("dry_run") is True,
        }
        if report:
            print("check", self.number)
            for label, ok in points.items():
                print(label, "yes" if ok else "no")
        return all(points.values())

    def begin(self) -> None:
        checked = self.kind, self.lease, self.note
        self.save("refused")  # consume go even on a failed recheck
        require(self.inspect(report=False) and checked == (self.kind, self.lease, self.note), "check changed")
        arm(self.seat)
        self.deadline = time() + START_SECONDS
        self.save("stopping")
        try:
            self.call("stop-old", lease=self.lease, note=self.note)
            proof = self.call("old-gone")
            require(proof.get("empty") is True and proof.get("free") is True, "old seat still busy")
        except Refused:
            self.back()
            return
        if time() >= self.deadline:
            self.back()
            return
        # Write intent BEFORE the one non-idempotent thread start. Even if
        # there was no answer, only list/show by the unique marker from here.
        self.save("finding")
        with suppress(Refused):
            self.call("start", note=self.note)
        self.tick()

    def tick(self) -> None:
        if self.phase in ("stopping", "returning", "notifying"):
            self.back()
            return
        if self.phase not in ("finding", "trial"):
            return
        if time() < self.deadline:
            try:
                if self.phase == "finding":
                    thread = self.call("find").get("thread")
                    if not isinstance(thread, str) or not thread:
                        raise Refused("no unique thread")
                    self.thread = thread
                    word = secrets.token_hex(16)
                    self.challenge = hashlib.sha256(word.encode()).hexdigest()
                    self.save("trial")
                    self.call("send", thread=thread, word=word)
                proof = self.call("proof", thread=self.thread)
                answer = proof.get("answer")
                if (
                    proof.get("thread") == self.thread
                    and proof.get("read") == self.note
                    and proof.get("mail") is True
                    and isinstance(answer, str)
                    and hashlib.sha256(answer.encode()).hexdigest() == self.challenge
                    and self.call("holder", thread=self.thread).get("holder") == "new"
                    and time() < self.deadline
                ):
                    self.save("moved")
                    return
            except Refused:
                pass  # no positive proof, leave the deadline armed
        if time() >= self.deadline:
            self.back()

    def back(self) -> None:
        if self.phase in ("returned", "refused"):
            return
        if self.phase == "checked":
            self.save("refused")
            return
        if self.phase != "notifying":
            self.save("returning")
            try:
                # Close admission first, including delayed start requests.
                self.call("seal")
                command("/usr/bin/systemctl", "stop", f"lu-t3-seat@{self.seat}.service")
                proof = self.call("new-gone")
                require(proof.get("sealed") is True and proof.get("empty") is True, "stop unproven")
                # Exact claim only, or an idempotent no-op if already released.
                self.call("release")
                self.call("ensure-old")
                require(self.call("holder").get("holder") == "old", "old lease unproven")
            except Refused:
                self.call(
                    "alarm",
                    recipient=DURABLE_CTO_RECIPIENT,
                    message=f"Recovery of {self.seat} is unconfirmed and will retry automatically.",
                )
                raise
            self.save("notifying")
        self.call(
            "notice",
            recipient=DURABLE_CTO_RECIPIENT,
            message=f"The original coordinator holds {self.seat} again.\nOwner: The trial ended and the seat is back.",
        )
        self.save("returned")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("seat", help="epic:<number>")
    verbs = parser.add_subparsers(dest="action", required=True)
    verbs.add_parser("check", help="Run all four checks and replace any earlier approval")
    move = verbs.add_parser("move", help="Arm rollback and begin one approved trial")
    move.add_argument("approval", choices=["go"])
    move.add_argument("number")
    verbs.add_parser("state", help="Show the last committed phase and deadline", allow_abbrev=False).add_argument(
        "--tick", action="store_true", help="system timer only"
    )
    verbs.add_parser("back", help="Cancel or restore the original coordinator")
    args = parser.parse_args(argv)
    seat = args.seat
    if not re.fullmatch(r"epic:[1-9][0-9]{0,17}", seat):
        parser.error("invalid seat")
    try:
        directory = seat_directory(seat)
        path = directory / "move.json"
        require(directory.is_dir(), "seat not provisioned")
        with advisory_lock(directory / "lock"):
            try:
                record = json_depth.loads(path.read_bytes(), max_depth=1)
                trial = Move(**record)
                require(
                    record.keys() == asdict(trial).keys() and trial.seat == seat and trial.phase in PHASES,
                    "unknown move record",
                )
            except FileNotFoundError:
                require(args.action == "check", "no check")
                trial = Move(seat, "")
            if args.action == "check":
                require(trial.phase in ("refused", "checked", "returned"), "move already active")
                trial = Move(seat, str(secrets.randbits(96)))
                trial.save("refused")
                if not trial.inspect(report=True):
                    return 1
                trial.save("checked")
                return 0
            if args.action == "move":
                require(trial.phase == "checked" and args.number == trial.number, "need latest successful check")
                trial.begin()
            elif args.action == "back":
                trial.back()
            elif args.tick:
                trial.tick()
        print(json.dumps({"seat": seat, "check": trial.number, "phase": trial.phase, "deadline": trial.deadline}))
        return int(args.action == "move" and trial.phase == "returned")
    except (Refused, OSError, RecursionError, TypeError, ValueError) as exc:
        print(str(exc) if isinstance(exc, Refused) else "seat record unavailable", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

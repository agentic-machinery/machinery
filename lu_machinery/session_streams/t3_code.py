"""Opt-in T3 Code v0.1.18 Claude launcher, lifecycle proof and independent lease keeper."""

from __future__ import annotations

import argparse
import os
import re
import shlex
import signal
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from threading import Event
from typing import Any
from uuid import UUID, uuid4

from lu_machinery.common import json_depth
from lu_machinery.config_layer import load_config_data
from lu_machinery.fleet_comms.authority import DURABLE_CTO_RECIPIENT
from lu_machinery.lib.git_identity import git_identity_env

from . import t3_hooks
from .app_lifecycle import VerifiedAppLifecycleProof, make_receipt
from .db import SessionStreamDatabase
from .model import (
    HolderKind,
    Lease,
    LeaseHolder,
    SessionState,
    canonical_json,
    isoformat_z,
    parse_timestamp,
    sha256_text,
)
from .store import T3_HOLDER_HARNESS, LeaseConflictError, SessionStreamStore
from .t3_unit import SLICE, STOP_SIGNALS, SeatBusy, SeatUnit, UnitError, manager_environment


class T3ReadError(ValueError):
    """The native thread, provider or effective settings could not be verified."""


class T3ViewsDisagree(T3ReadError):
    """T3 gave two different answers one after the other."""


HARNESS = T3_HOLDER_HARNESS
_FAILURES = (RuntimeError, ValueError, LookupError, TypeError, OSError, sqlite3.Error, subprocess.SubprocessError)


def timing() -> dict[str, int]:
    return dict(load_config_data("t3_seats.yaml"))


def _uuid(value: str) -> str:
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise T3ReadError("invalid native UUID")
    return value


def holder(thread: str, native: str) -> LeaseHolder:
    if not isinstance(thread, str) or not thread.startswith("mcp:"):
        raise T3ReadError("expected an MCP thread")
    return LeaseHolder("claude", HARNESS, _uuid(native), task_id=_uuid(thread[4:]), holder_kind=HolderKind.APP_THREAD)


def environment(lease: Lease) -> dict[str, str]:
    return {
        "T3CODE_THREAD_ID": f"mcp:{lease.holder.task_id}",
        "SESSION_STREAM_ID": lease.stream_id,
        "SESSION_STREAM_SESSION_ID": lease.session_id,
        "SESSION_STREAM_LEASE_ID": lease.lease_id,
        "SESSION_STREAM_GENERATION": str(lease.generation),
        "SESSION_STREAM_FENCING_TOKEN": str(lease.fencing_token),
        "SESSION_STREAM_AGENT": lease.holder.agent,
        "SESSION_STREAM_HARNESS": lease.holder.harness,
        "SESSION_STREAM_HOLDER_KIND": lease.holder.holder_kind.value,
        "SESSION_STREAM_INSTANCE_ID": lease.holder.instance_id,
        "SESSION_STREAM_TASK_ID": str(lease.holder.task_id),
    }


@dataclass(frozen=True)
class Snapshot:
    thread: str
    ordinal: int
    updated: datetime
    observed: datetime
    window: timedelta
    digest: str
    terminal: bool
    running: bool
    questions: object = None
    failure: tuple[str, str] | None = None

    def prove(
        self, lease: Lease, operation: str, *, rollover: str | None = None, replaced: bool = False
    ) -> VerifiedAppLifecycleProof:
        if self.thread != f"mcp:{lease.holder.task_id}" or lease.holder != holder(
            self.thread, lease.holder.instance_id
        ):
            raise T3ReadError("proof belongs to another holder")
        receipt = make_receipt(
            operation=operation,
            provider=HARNESS,
            adapter_version="0.1.18",
            holder=lease.holder,
            state="terminal" if self.terminal or replaced else "active",
            observed_at=isoformat_z(self.observed),
            valid_until=isoformat_z(self.observed + self.window),
            source_schema_digest=sha256_text("t3-code/0.1.18/thread-show+list"),
            source_authority="t3 thread show/list",
            readback_digest=self.digest,
            stream_id=lease.stream_id,
            session_id=lease.session_id,
            lease_id=lease.lease_id,
            generation=lease.generation,
            fencing_token=lease.fencing_token,
            rollover_id=rollover,
        )
        return VerifiedAppLifecycleProof(receipt, "t3-code/0.1.18")


def _activity_clock() -> datetime:
    """T3 activity timestamps include fractions of a second."""
    return datetime.now(UTC)


@dataclass(frozen=True)
class T3Code:
    read: Callable[..., object]
    now: Callable[[], datetime] = _activity_clock
    instance: str = "claudeAgent"

    def observe(self, thread: str) -> Snapshot:
        """Read both views. A turn that moves on between the two reads is read again."""
        for _ in range(2):
            try:
                return self._observe(thread)
            except T3ViewsDisagree:
                continue
        return self._observe(thread)

    def _observe(self, thread: str) -> Snapshot:
        """updatedAt is last activity, even for an idle but live thread."""
        window = timedelta(seconds=timing()["proof_seconds"])
        observed = self.now()
        detail = self.read("show", thread, "--messages", "0")
        rows = self.read("list")
        if not isinstance(detail, dict) or not isinstance(rows, list) or detail.get("messages") != []:
            raise T3ReadError("incomplete T3 answer")
        row = detail.get("thread")
        matches = [item for item in rows if isinstance(item, dict) and item.get("threadId") == thread]
        # T3 v0.1.18 omits archived conversations from list. Only show can
        # establish that terminal state, and only when list confirms removal.
        if not isinstance(row, dict) or row.get("threadId") != thread:
            raise T3ReadError("T3 thread missing or ambiguous")
        archived = row.get("archived") is True
        if len(matches) != (0 if archived else 1):
            raise T3ReadError("T3 thread missing or ambiguous")
        fields = ("threadId", "projectId", "providerInstanceId", "latestRunId", "status", "settled", "updatedAt")
        if any(key not in row for key in fields) or (
            matches and any(row[key] != matches[0].get(key) for key in fields)
        ):
            raise T3ViewsDisagree("T3 views disagree")
        prefix = f"run:thread:{thread.replace(':', '%3A')}:ordinal:"
        # A message that waits behind the running turn is already the latest run.
        latest, active = row["latestRunId"], row.get("activeRunId")
        run = latest if active is None else active
        if (
            row["providerInstanceId"] != self.instance
            or not row["projectId"]
            or row.get("parentThreadId", False) is not None
            or type(row.get("archived")) is not bool
            or type(row["settled"]) is not bool
            or not isinstance(run, str)
            or not run.startswith(prefix)
            or not run[len(prefix) :].isdigit()
            or not isinstance(latest, str)
            or not latest.startswith(prefix)
            or not latest[len(prefix) :].isdigit()
            or int(run[len(prefix) :]) > int(latest[len(prefix) :])
            or row["status"] not in ("running", "waiting", "completed", "interrupted", "cancelled", "failed")
            or "activeRunId" not in row
            or "error" not in detail
            or (row["status"] in ("running", "completed") and detail["error"] is not None)
        ):
            raise T3ReadError("unsupported T3 thread")
        # T3 says "waiting" for a run with an open question, and then names that run as active. It says the same
        # when the turn is over and only a background command still works, and then no run is active.
        running = row["status"] == "running" or (row["status"] == "waiting" and active is not None)
        terminal = archived
        if (active is not None) != running or (running and (archived or row["settled"])):
            raise T3ReadError("contradictory T3 run")
        updated = parse_timestamp(row["updatedAt"])
        finished = self.now()
        if not observed <= finished < observed + window or updated > finished:
            raise T3ReadError("stale or future T3 answer")
        evidence = {key: row[key] for key in (*fields, "archived", "activeRunId")}
        ordinal = int(run[len(prefix) :])
        if ordinal < 1:
            raise T3ReadError("invalid run ordinal")
        return Snapshot(
            thread,
            ordinal,
            updated,
            observed,
            window,
            sha256_text(canonical_json(evidence)),
            terminal,
            running,
            row.get("pendingRequestCount"),
            _failure(detail["error"]) if row["status"] == "failed" else None,
        )


# Only words of time. T3's text can quote private values, so nothing else of it is passed on.
_RESET = re.compile(
    r"\b[Rr]esets?(?: (?:at|in|on|and|later|tomorrow|hours?|minutes?|days?|[A-Z][a-z]{2,8}|\d[\w:,]{0,5}|\([A-Z][\w/]+\))(?!\w))+"
)


def _failure(error: object) -> tuple[str, str]:
    """The kind of a failed turn and the reset, if T3 names it."""
    text = error if isinstance(error, str) else ""
    if re.search(r"\b(?:hit your|usage|rate|weekly|session) (?:[\w'-]+ ){0,3}limits?\b", text, re.IGNORECASE):
        reset = _RESET.search(text)
        return LIMIT, f" ({reset[0]})" if reset else ""
    if re.search(r"\b(?:authenticat\w*|oauth|sign[ -]?in|log[ -]?in)\b", text, re.IGNORECASE):
        return SIGN_IN, ""
    return UNKNOWN, ""


def _first_run(lease: Lease) -> int:
    # A CLI answer can be recent but refer to a run before this provider was launched.
    return int(lease.lease_id.rsplit("-", 1)[1])


DRAIN = "needs a check before hand-over. The previous turn or its commands may still be running."
LIMIT = "a usage limit is reached"
SIGN_IN = "the Claude sign-in was refused"
UNKNOWN = "see its conversation for the reason"
FAILED = "stands still. Its last turn failed: {}. The seat stays held."
QUIET = "has shown no new sign for a long time in a running turn, without an open question. Nothing was stopped."


@dataclass(frozen=True)
class Seat:
    store: SessionStreamStore
    stream: str
    adapter: T3Code
    alert: Callable[[str, str], None]

    def admits(self, thread: str) -> None:
        """Refuse a conversation while the claim of another one runs. Its Claude is not ours to wait for or stop."""
        projection = self.store.lease_projection(self.stream)
        if not projection or projection[1] != "active":
            return
        lease = projection[0]
        own = lease.holder.harness == HARNESS and thread == f"mcp:{lease.holder.task_id}"
        if not own and parse_timestamp(lease.expires_at) > self.adapter.now():
            raise LeaseConflictError("another conversation holds this seat")

    def start(self, thread: str, native: str, *, resume: bool = False, asked: datetime | None = None) -> Lease:
        """Claim or continue the seat. ``asked`` is when T3 called, before any leftover was stopped."""
        candidate = holder(thread, native)
        snapshot = self.adapter.observe(thread)
        projection = self.store.lease_projection(self.stream)
        prior = projection[0] if projection else None
        active = prior if projection and projection[1] == "active" else None
        # The holder's own conversation may start Claude again late in one turn, when a tool server hangs.
        own = active is not None and active.holder.harness == HARNESS and active.holder.task_id == candidate.task_id
        fresh = (asked or self.adapter.now()) - snapshot.updated < snapshot.window
        if not snapshot.running or not (own or fresh):
            raise T3ReadError("no fresh Claude turn")
        if resume:
            if active is None or active.holder != candidate:
                raise LeaseConflictError("this session no longer holds the seat. Begin a fresh one from the note")
            if snapshot.ordinal < _first_run(active):
                raise LeaseConflictError("resume of an earlier turn")
            if parse_timestamp(active.expires_at) <= self.adapter.now():
                # The keeper was away. The old claim ends with its proof, then anybody may win the next one.
                self.store.close_session(
                    active,
                    app_proof=snapshot.prove(active, "close", replaced=True),
                    now=self.adapter.now(),
                    reason="T3 lease expired between turns",
                )
                active = None
        if resume and active is not None:
            self.store.transition_session(
                active,
                to_state=SessionState.OPEN,
                reason="T3 Claude resume",
                app_proof=snapshot.prove(active, "transition"),
                now=self.adapter.now(),
            )
            return active
        ttl = timing()["lease_seconds"]
        lease = Lease(
            self.stream,
            f"t3-{native}-{prior.generation + 1 if prior else 1}",
            f"lease-{uuid4().hex}-{snapshot.ordinal}",
            prior.generation + 1 if prior else 1,
            prior.fencing_token + 1 if prior else 1,
            candidate,
            "",
            "",
            ttl,
            0,
        )
        lineage = f"t3-{candidate.task_id}"
        if active is None:
            return self.store.open_session(
                stream_id=self.stream,
                holder=candidate,
                app_proof=snapshot.prove(lease, "acquire"),
                now=self.adapter.now(),
                lineage_id=lineage,
                ttl_seconds=ttl,
                session_id=lease.session_id,
                lease_id=lease.lease_id,
            )
        if (
            active.holder.harness != HARNESS
            or active.holder.holder_kind != HolderKind.APP_THREAD
            or active.holder == candidate
        ):
            raise LeaseConflictError("seat already held")
        same_thread = active.holder.task_id == candidate.task_id
        self.admits(thread)
        try:
            if same_thread and snapshot.ordinal < _first_run(active):
                raise LeaseConflictError("start of an earlier turn")
            if self.store.session_state(self.stream, active.session_id) != SessionState.ROLLING:
                raise LeaseConflictError("previous Claude process has not drained")
            old = snapshot if same_thread else self.adapter.observe(f"mcp:{active.holder.task_id}")
            if not same_thread and (old.running or old.ordinal < _first_run(active)):
                raise LeaseConflictError("previous turn may still be running")
            rollover = f"rollover-{uuid4().hex}"
            return self.store.recover_app_session(
                predecessor=active,
                successor=candidate,
                rollover_id=rollover,
                predecessor_proof=old.prove(active, "recover", rollover=rollover, replaced=True),
                successor_proof=snapshot.prove(lease, "recover", rollover=rollover),
                now=self.adapter.now(),
                lineage_id=lineage,
                ttl_seconds=ttl,
                session_id=lease.session_id,
                lease_id=lease.lease_id,
            )
        except Exception:
            self.alert(active.lease_id, DRAIN)
            raise

    def _ended(self, lease: Lease, operation: str) -> VerifiedAppLifecycleProof:
        # A fresh turn can already be visible in T3 by the time the last child exits.
        # Call only after SeatUnit.end(). This proof authorizes no work.
        now = self.adapter.now()
        receipt = make_receipt(
            operation=operation,
            provider=HARNESS,
            adapter_version="0.1.18",
            holder=lease.holder,
            state="terminal",
            observed_at=isoformat_z(now),
            valid_until=isoformat_z(now + timedelta(seconds=timing()["proof_seconds"])),
            source_schema_digest=sha256_text("systemd/user-service+cgroup.events"),
            source_authority="systemd and cgroup v2",
            readback_digest=sha256_text(f"{lease.lease_id}:empty"),
            stream_id=lease.stream_id,
            session_id=lease.session_id,
            lease_id=lease.lease_id,
            generation=lease.generation,
            fencing_token=lease.fencing_token,
        )
        return VerifiedAppLifecycleProof(receipt, "systemd-user-service")

    def drained(self, lease: Lease) -> None:
        self.store.transition_session(
            lease,
            to_state=SessionState.ROLLING,
            reason="T3 Claude and descendants exited",
            app_proof=self._ended(lease, "transition"),
            now=self.adapter.now(),
        )

    def release(self) -> None:
        """Give up exactly the T3 claim that is there. T3 Code is not asked. Call only after SeatUnit.end()."""
        projection = self.store.lease_projection(self.stream)
        if projection and projection[1] == "active" and projection[0].holder.harness == HARNESS:
            self.store.close_session(
                projection[0],
                app_proof=self._ended(projection[0], "close"),
                now=self.adapter.now(),
                reason="T3 seat ended by hand",
            )

    def renew(self, lease: Lease) -> bool:
        projection = self.store.lease_projection(self.stream)
        if not projection or projection[1] != "active" or projection[0].lease_id != lease.lease_id:
            return False
        if self.adapter.now() >= parse_timestamp(projection[0].expires_at):
            return False
        snapshot = self.adapter.observe(f"mcp:{lease.holder.task_id}")
        if snapshot.ordinal < _first_run(lease):
            raise T3ReadError("T3 read predates the holder")
        if snapshot.terminal:
            if self.store.session_state(self.stream, lease.session_id) == SessionState.ROLLING:
                self.store.close_session(
                    lease,
                    app_proof=snapshot.prove(lease, "close"),
                    now=self.adapter.now(),
                    reason="T3 conversation ended",
                )
            else:
                self.alert(lease.lease_id, DRAIN)
            return False
        self.store.heartbeat(lease, now=self.adapter.now(), app_proof=snapshot.prove(lease, "renew"))
        quiet = self.adapter.now() - snapshot.updated
        if snapshot.running and snapshot.questions == 0 and quiet.total_seconds() >= timing()["quiet_seconds"]:
            # A long test looks the same, so nobody stops it. Fleet keeps one message for each key.
            self.alert(f"quiet-{lease.lease_id}-{snapshot.ordinal}", QUIET)
        if snapshot.failure and quiet.total_seconds() >= timing()["failed_seconds"]:
            kind, reset = snapshot.failure
            # At a limit each new message fails and is still the same event.
            event = snapshot.ordinal if kind == UNKNOWN else f"{snapshot.updated:%Y%m%d}-{sha256_text(kind)[-8:]}"
            self.alert(f"failed-{lease.lease_id}-{event}", FAILED.format(kind + reset))
        return True


@dataclass(frozen=True)
class Checks:
    """What the seat's repository demands, read from origin/main."""

    settings: dict[str, Any]
    folder: Path
    digest: str


# What T3 says about rights, in both spellings. Without a prompt tool no question reaches T3's page.
_T3_RIGHTS = (
    "--permission-mode",
    "--allow-dangerously-skip-permissions",
    "--dangerously-skip-permissions",
    "--tools",
    "--allowedTools",
    "--allowed-tools",
    "--disallowedTools",
    "--disallowed-tools",
    "--strict-mcp-config",
    "--permission-prompt-tool",
)
_OUR_RIGHTS = ("--permission-mode", "--allowedTools", "--disallowedTools", "--mcp-config")


def coordinator_rights(sign_in: str, product: str) -> list[str]:
    """The options that the dispatcher gives to an orchestrator turn, taken from its own command."""
    from lu_machinery.common.repo_root import PRODUCT_ROOT_ENV
    from lu_machinery.dispatcher.providers import claude
    from lu_machinery.dispatcher.types import TaskSpec

    # A dry run writes nothing. Its model, prompt and files are not used.
    options = {"orchestrator_stream": "t3", "dry_run": "True"}
    nothing = Path(os.devnull)
    spec = TaskSpec("t3", "claude", "t3", None, "workspace-write", nothing, nothing, nothing, sign_in, options=options)
    os.environ[PRODUCT_ROOT_ENV] = product
    try:
        argv = claude.build(spec, {}).argv
    except _FAILURES as exc:
        reason = "a coordinator's rights cannot be read. Name the product with --env LU_PRODUCT_ROOT=<folder>"
        raise UnitError(reason) from exc
    taken = [f"{flag}={argv[argv.index(flag) + 1]}" for flag in _OUR_RIGHTS]
    # A sign-in whose personal settings the dispatcher leaves out brings none here either.
    return [*taken, "--strict-mcp-config", "--setting-sources=" + ("" if "--setting-sources" in argv else "user")]


def _without_t3_rights(args: list[str]) -> list[str]:
    kept, dropping = [], False
    for arg in args:
        if arg.startswith("--"):
            name, equals, _ = arg.partition("=")
            dropping = name in _T3_RIGHTS and not equals
            if name in _T3_RIGHTS:
                continue
        elif dropping:
            continue
        kept.append(arg)
    return kept


def claude_args(args: list[str], database: Path, stream: str, checks: Checks, rights: list[str]) -> list[str]:
    """Merge into the SDK's flag settings so the checks and the gate travel with this provider only."""
    args = _without_t3_rights(args)
    # Project and local settings are writable by Claude. Neither may disable the gate.
    sources = [i for i, arg in enumerate(args) if arg.partition("=")[0] == "--setting-sources"]
    if len(sources) > 1:
        raise T3ReadError("ambiguous Claude settings sources")
    if sources:
        start = sources[0]
        end = start + (1 if "=" in args[start] else 2)
        if end > len(args) or (end == start + 2 and args[end - 1].startswith("--")):
            raise T3ReadError("missing Claude settings sources")
        del args[start:end]
    args.extend(rights)
    if args.count("--settings") > 1 or any(arg.startswith("--settings=") for arg in args):
        raise T3ReadError("ambiguous Claude settings")
    if "--settings" not in args:
        args.extend(["--settings", "{}"])
    index = args.index("--settings") + 1
    policy = timing()
    settings = json_depth.loads(args[index], max_depth=policy["json_depth"])
    if not isinstance(settings, dict) or settings.get("disableAllHooks", False) is not False:
        raise T3ReadError("Claude hooks disabled")
    if "permissions" in settings:
        raise T3ReadError("T3 permissions would replace the repository's")
    gate_args = (str(database), stream, str(checks.folder), checks.digest)
    command = shlex.join([sys.executable, "-I", "-m", "lu_machinery.hooks.t3_seat_gate", *gate_args])
    gate = {"type": "command", "command": command, "timeout": policy["hook_seconds"], "onFailure": "block"}
    required = checks.settings
    hooks = {event: list(groups) for event, groups in required["hooks"].items()}
    for event, groups in settings.get("hooks", {}).items():
        hooks.setdefault(event, []).extend(groups)
    for event in ("UserPromptSubmit", "PreToolUse"):
        hooks.setdefault(event, []).append({"hooks": [gate]})
    settings["hooks"] = hooks
    # A summary prepared by a second Claude would run beside the holder.
    settings["precomputeCompactionEnabled"] = False
    settings["env"] = {**settings.get("env", {}), **required.get("env", {})}
    if "permissions" in required:
        settings["permissions"] = required["permissions"]
    args[index] = canonical_json(settings)
    return args


def settle(seat: Seat, unit: SeatUnit) -> None:
    """Prove that nothing of the last Claude is left and record it. The caller holds admission."""
    try:
        result = unit.end()
    except UnitError:
        held = seat.store.lease_projection(seat.stream)
        seat.alert(held[0].lease_id if held else "unclaimed", DRAIN)
        raise
    projection = seat.store.lease_projection(seat.stream)
    if not projection or projection[1] != "active":
        return
    lease = projection[0]
    if (
        lease.holder.harness == HARNESS
        and lease.holder.holder_kind is HolderKind.APP_THREAD
        and seat.store.session_state(seat.stream, lease.session_id) == SessionState.OPEN
    ):
        seat.drained(lease)
        if result != "success":
            # The number that T3 sees is the same for every kill, so the reason is kept here.
            reason = "out of memory" if result == "oom-kill" else result
            print(f"The service of this seat ended: {reason}.", file=sys.stderr)


def _pair(text: str) -> tuple[str, str]:
    name, equals, value = text.partition("=")
    if not equals or not re.fullmatch(r"[A-Za-z_]\w*", name, re.ASCII):
        raise argparse.ArgumentTypeError("expected NAME=VALUE")
    return name, value


def seat_environment(own: Mapping[str, str]) -> dict[str, str]:
    """What T3 set for the conversation, plus the seat's own values.

    T3's service has a PATH and host values of its own. A coordinator uses those of our user manager.
    """
    passed = {k: v for k, v in os.environ.items() if k != "PATH" and not k.startswith("LU_")}
    return {**passed, **git_identity_env("claude"), **own}


def _alert(stream: str, own: Mapping[str, str], key: str, text: str, *, beside: bool = True) -> None:
    # The mail settings are hidden from the T3 Code service, so its launcher mails from beside it.
    outside = ["systemd-run", "--user", "--pipe", "--wait", "--collect", "--quiet"]
    outside += [*(f"--setenv={name}" for name in own), "--"]
    try:
        # No shell. Every word is ours or an option of this seat's operator.
        subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [
                *(outside if beside else ()),
                sys.executable,
                "-I",
                "-m",
                "lu_machinery.fleet_comms",
                "channel",
                "publish",
                "cto",
                "-",
                "--sender",
                "t3-code",
                "--source",
                "cto",
                "--recipient",
                DURABLE_CTO_RECIPIENT,
                "--kind",
                "message",
                "--idempotency-key",
                f"t3-seat-{stream}-{key}",
            ],
            env={**manager_environment(), **own},
            input=f"The T3 Code seat for {stream} {text}",
            text=True,
            capture_output=True,
            timeout=timing()["command_seconds"],
            check=True,
        )
    except OSError, subprocess.SubprocessError:
        # The refusal that led here must stay the reason that people see.
        print("claude-cto could not be told.", file=sys.stderr)


def _read_cli(executable: Path, project: Path, *args: str) -> object:
    policy = timing()
    command = ["thread", *args, "--json"]
    if args[0] == "list":
        command.extend(["--project", str(project)])
    result = subprocess.run(
        ["t3", *command], executable=executable, capture_output=True, timeout=policy["read_seconds"], check=True
    )
    return json_depth.loads(result.stdout, max_depth=policy["json_depth"])


def _reclaim(seat: Seat, unit: SeatUnit) -> None:
    """Stop a Claude whose launcher has died. A living launcher holds admission and is left alone."""
    try:
        with unit.admission(0):
            settle(seat, unit)
    except SeatBusy:
        return


def _keep(seat: Seat, unit: SeatUnit, thread: str, stop: Event) -> None:
    """Run outside T3's process tree. Each tick binds to a single current fence."""
    while True:
        projection = seat.store.lease_projection(seat.stream)
        if not projection or projection[1] != "active":
            return
        lease = projection[0]
        if lease.holder != holder(thread, lease.holder.instance_id):
            return
        try:
            _reclaim(seat, unit)
            renewed = seat.renew(lease)
        except LeaseConflictError:
            # A fresh provider can recover between our read and the fenced write.
            renewed = False
        except subprocess.SubprocessError, ValueError, OSError, UnitError:
            # A turn can change between show and list. Retry with a fresh pair only.
            if seat.adapter.now() >= parse_timestamp(lease.expires_at):
                return
            renewed = True
        if not renewed:
            current = seat.store.lease_projection(seat.stream)
            if not current or current[1] != "active" or current[0].lease_id == lease.lease_id:
                return
            continue
        if stop.wait(timing()["renew_seconds"]):
            return


def _settings_probe(args: list[str]) -> bool:
    """T3's hook-disabled settings and account probe. It has no thread, no seat and T3's own folder."""
    return (
        not any(arg.partition("=")[0] in ("--session-id", "--resume", "--model") for arg in args)
        and "--no-session-persistence" in args
        and "--strict-mcp-config" in args
        and "T3CODE_THREAD_ID" not in os.environ
    )


def _launch(
    seat: Seat,
    unit: SeatUnit,
    claude: Path,
    project: Path,
    sign_in: str,
    own: Mapping[str, str],
    args: list[str],
    memory: int | None = None,
) -> int:
    asked = seat.adapter.now()
    flags = [
        (i, arg.partition("=")) for i, arg in enumerate(args) if arg.partition("=")[0] in ("--session-id", "--resume")
    ]
    if _settings_probe(args):
        return subprocess.call(
            ["claude", *args],
            executable=claude,
            timeout=timing()["command_seconds"],
            env={k: v for k, v in os.environ.items() if not k.startswith("SESSION_STREAM_")},
        )
    ((index, (flag, equals, value)),) = flags
    native = value if equals else args[index + 1]
    policy = timing()
    thread = os.environ["T3CODE_THREAD_ID"]
    # From here a stop waits until it can end the service. None is lost between two steps.
    signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS | {signal.SIGCHLD})

    # T3 starts the next Claude when this process ends, so a predecessor is on its way out or in charge.
    # Another conversation can win the claim meanwhile, so that is asked again on the way.
    def allowed() -> None:
        unit.refuse_barred()
        seat.admits(thread)

    with unit.admission(policy["stop_seconds"] + policy["command_seconds"], allowed):
        unit.refuse_barred()  # the seat can be ended between the last question and the lock
        settle(seat, unit)
        checks = Checks(*t3_hooks.read(project, unit.folder / "hooks"))
        rights = coordinator_rights(sign_in, own.get("LU_PRODUCT_ROOT", ""))
        command = [str(claude), *claude_args(args, seat.store.database.path, seat.stream, checks, rights)]
        lease = seat.start(thread, native, resume=flag == "--resume", asked=asked)
        try:
            return unit.run(
                command,
                {**seat_environment(own), **environment(lease)},
                sign_in=sign_in,
                memory=memory or policy["seat_memory_mb"],
            )
        finally:
            settle(seat, unit)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stream", required=True)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--t3", type=Path, required=True)
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--sign-in", choices=("a", "b"), help="Claude sign-in this seat must use")
    parser.add_argument(
        "--instance", default="claudeAgent", help="T3 provider instance that belongs to this seat alone"
    )
    parser.add_argument("--slice", default=SLICE, help="Common slice of all seats, with a memory limit")
    parser.add_argument("--memory-mb", type=int, help="Limit of this seat. Default: seat_memory_mb in t3_seats.yaml")
    parser.add_argument(
        "--env", type=_pair, action="append", default=[], metavar="NAME=VALUE", help="Set for Claude and for our mail"
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--claude", type=Path)
    mode.add_argument("--keep", metavar="MCP_THREAD")
    parser.add_argument("provider_args", nargs=argparse.REMAINDER)
    options = parser.parse_args()
    args = options.provider_args
    if args[:1] == ["--"]:
        args = args[1:]
    if not all(path.is_absolute() for path in (options.database, options.t3, options.project)):
        parser.error("use absolute paths")
    if options.keep is not None and args:
        parser.error("keeper takes no provider arguments")
    if options.claude is not None and options.sign_in is None:
        parser.error("name the Claude sign-in")
    if options.memory_mb is not None and options.memory_mb <= 0:
        parser.error("the memory limit must be positive")
    adapter = T3Code(lambda *args: _read_cli(options.t3, options.project, *args), instance=options.instance)
    seat = Seat(
        SessionStreamStore(SessionStreamDatabase(options.database)),
        options.stream,
        adapter,
        partial(_alert, options.stream, dict(options.env)),
    )
    try:
        policy = timing()
        unit = SeatUnit.of(
            options.stream, options.database, policy["command_seconds"], policy["stop_seconds"], options.slice
        )
        if options.keep is not None:
            stop = Event()
            signal.signal(signal.SIGTERM, lambda signum, frame: stop.set())
            _keep(seat, unit, options.keep, stop)
            return 0
        if not options.claude.is_absolute():
            parser.error("use an absolute Claude executable")
        if args in (["--version"], ["auth", "status", "--json"]):
            return subprocess.call(["claude", *args], executable=options.claude, timeout=timing()["command_seconds"])
        # Hooks and rules protect the folder in which Claude stands. From a worktree the project itself is open.
        if not _settings_probe(args) and not Path.cwd().samefile(options.project):
            raise UnitError(
                "a coordinator works in its project folder. Start its conversation in the current checkout, not in a worktree"
            )
        own = dict(options.env)
        return _launch(seat, unit, options.claude, options.project, options.sign_in, own, args, options.memory_mb)
    except _FAILURES as exc:
        # Our own refusals carry fixed reasons. Other text could quote a private path or value.
        ours = isinstance(exc, (UnitError, T3ReadError, LeaseConflictError, t3_hooks.HookSetError))
        reason = f" Reason: {exc}." if ours else ""
        print(f"The T3 Code seat could not be verified.{reason}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

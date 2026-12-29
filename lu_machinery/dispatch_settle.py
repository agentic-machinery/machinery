"""One owner wakeup per silent dispatch and its seven-day outcome report (#3936).

The existing provider watchdog samples on the machine that runs the provider.
Only the ordering dispatcher can resolve the current owner and send a message.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shlex
import sqlite3
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

from lu_machinery import config_layer
from lu_machinery.dispatcher import store

_LOG = logging.getLogger(__name__)


def _children(pid: int) -> list[int]:
    """Linux children belong to the thread that spawned them, including waiting shells."""
    threads = Path(f"/proc/{pid}/task")
    return [int(child) for thread in threads.iterdir() for child in (thread / "children").read_bytes().split()]


def provider_idle(pid: int, agent: str, wrapped: bool = False) -> bool:
    """Look through the sandbox launcher and Codex's resident code-mode host, never through a command."""
    from lu_machinery.dispatcher.watchdog import _process_stat

    try:
        if _process_stat(Path(f"/proc/{pid}/stat")).state in {b"Z", b"X"}:
            return False
        children = _children(pid)
        relays: tuple[list[bytes], ...] = ()
        if wrapped:
            def bwrap(process: int) -> bool:
                return Path(f"/proc/{process}/comm").read_bytes().strip() == b"bwrap"

            # Only the outer launcher can have a local Sources server alongside
            # the sandbox. Inside bwrap every command belongs to the provider.
            if not bwrap(pid):
                sandboxes = [child for child in children if bwrap(child)]
                if len(sandboxes) > 1:
                    return False
                if sandboxes:
                    pid = sandboxes[0]
                    children = _children(pid)
            while bwrap(pid):
                if len(children) != 1:
                    return False
                pid = children[0]
                children = _children(pid)
            argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0", 4)
            if len(argv) == 5 and argv[1] == b"-I" and argv[2].endswith(b"/forwarder.py"):
                from lu_machinery.dispatcher.write_boundary import sources_command

                root = os.path.dirname(argv[2])
                if (not os.path.basename(argv[0]).startswith(b"python") or not os.path.isabs(root)
                        or argv[3] != root + b"/egress.sock" or len(children) != 1):
                    return False
                # Bound and AGY launches project stdio.py beside the forwarder. The write
                # boundary exposes the same relay under a fixed mount inside the namespace.
                relays = ([*argv[:2], root + b"/stdio.py", root + b"/sources.sock"],
                          [os.fsencode(arg) for arg in sources_command()])
                pid = children[0]
                if _process_stat(Path(f"/proc/{pid}/stat")).state in {b"Z", b"X"}:
                    return False
                children = _children(pid)
        for child in children:
            proc = Path(f"/proc/{child}")
            if _process_stat(proc / "stat").state in {b"Z", b"X"}:
                continue
            if agent == "codex" and (proc / "comm").read_bytes().strip() == b"codex-code-mode" and not _children(child):
                continue
            if relays and (proc / "cmdline").read_bytes().removesuffix(b"\0").split(b"\0") in relays and not _children(child):
                continue
            return False
        return True
    except (ImportError, OSError, ValueError, IndexError):
        return False  # a disappearing thread or unreadable child cannot prove idleness


class SilenceWatch:
    """Launch-local samples. A retry must observe its own output before it can alert."""

    def __init__(self, task_id: str, nonce: str, agent: str, *, wrapped: bool = False):
        self.task_id, self.nonce, self.agent = task_id, nonce, agent
        self.wrapped = wrapped
        self.busy_at: datetime | None = None
        self.sent = False
        self.latest: str | None = None
        self.window: timedelta | None = None
        try:
            step = config_layer.load_config_data("signals.yaml")["stall_ladder"]["step_s"]
            if type(step) is not int or step <= 0:
                raise ValueError
            self.window = timedelta(seconds=step)
        except (OSError, ValueError, TypeError, LookupError, OverflowError, RuntimeError):
            _LOG.warning("No silence alert for %s without signals.yaml stall_ladder.step_s", task_id)

    def observe(self, at: str) -> None:
        self.latest = at

    def due(self, pid: int, output: str | None, now: datetime) -> bool:
        last = store.parse_utc_timestamp(output)
        if self.sent or self.window is None or last is None or last > now:
            return False
        if not provider_idle(pid, self.agent, self.wrapped):
            self.busy_at = now
            return False
        return now - max(last, self.busy_at or last) >= self.window

    def check(self, pid: int, output: str | None, now: datetime) -> None:
        if self.due(pid, output, now):
            self.notify(output, now)

    def notify(self, output: str | None, now: datetime, *, peer_launch: int | None = None) -> None:
        last = store.parse_utc_timestamp(output)
        if self.sent or self.window is None or last is None or now - last < self.window:
            return
        try:
            from lu_machinery.dispatcher import item_owner
            from lu_machinery.dispatcher.placement_base import run_hash
            from lu_machinery.fleet_comms.authority import DURABLE_CTO_RECIPIENT
            from lu_machinery.fleet_comms.bottleneck_alerts import ALERT_CHANNEL
            from lu_machinery.signals.notify import FleetCommsNotifier, resolve_lane_recipient

            path = store.record_path(self.task_id)
            with store.task_state_lock(path):
                record = store.read(self.task_id, self.nonce)
                if (not record or record.get("status") != "running" or record.get("pid") != os.getpid()
                        or record.get("last_output_at") != output or record.get("settling_at")
                        or record.get("provider_exited_at") or record.get("waiting_for")
                        or record.get(store.CLIENT_CANCEL_NONCE_KEY) or "silence_alert" in record):
                    return
                owner = item_owner.seat_for(record)
                if peer_launch is None:
                    log = str(path.parent / "logs" / f"{self.task_id}.stdout.log")
                    command = f"tail -n 20 -- {shlex.quote(log)}"
                    if record.get("review_attempt"):
                        # The bound runtime only exports the redacted trace at settlement.
                        logs = record.get("log_paths")
                        diagnostic = logs.get("provider") if isinstance(logs, dict) else None
                        if isinstance(diagnostic, str) and diagnostic:
                            command = f"tail -n 20 -- {shlex.quote(diagnostic)}"
                        else:
                            command = (f"if test -r {shlex.quote(log)}; then {command}; else "
                                       f"jq '{{provider_started_at,first_output_at,last_output_at}}' {shlex.quote(str(path))}; fi")
                else:
                    log = f"runs/{run_hash(self.task_id, self.nonce)}/launches/{peer_launch}/out/stdout"
                    command = (f"On {record['placement']['server']} from the hands state directory, run\n"
                               f"tail -n 20 -- {shlex.quote(log)}")
                key = "dispatch-silent-" + run_hash(self.task_id, self.nonce)
                destination = resolve_lane_recipient("cto")[0] if owner == DURABLE_CTO_RECIPIENT else ALERT_CHANNEL
                receipt = FleetCommsNotifier().send(
                    recipient=owner, channel=destination,
                    body=f"Worker {self.task_id} has been silent since {output}.\n{command}",
                    idempotency_key=key, correlation_id=key,
                )
                if not receipt.ok:
                    _LOG.warning("Silent worker notification unavailable for %s", self.task_id)
                    return
                record["silence_alert"] = dict(sent_at=now.isoformat(), since=output, recipient=owner,
                                               message_id=receipt.receipt_id, outcome="pending")
                store.replace(record, path, require_existing=True)
                self.sent = True
        except (ImportError, OSError, ValueError, TypeError, LookupError, RuntimeError, sqlite3.Error) as exc:
            _LOG.warning("Silent worker notification for %s failed (%s)", self.task_id, type(exc).__name__)


def weekly_counts(now: datetime) -> dict:
    """Count by notification time, and measure output coverage separately by end time."""
    start = now - timedelta(weeks=1)  # not-a-parameter: calendar week named by the seven-day report
    outcomes = dict.fromkeys(("resumed", "ended", "cancelled", "pending"), 0)
    unknown: Counter[str] = Counter()
    ended = 0
    for record in store.iter_tasks(include_archive=True, strict=True):
        alert = record.get("silence_alert")
        if isinstance(alert, dict) and (sent := store.parse_utc_timestamp(alert.get("sent_at"))) and start <= sent <= now:
            outcome = alert.get("outcome")
            if not isinstance(outcome, str) or outcome not in outcomes:
                raise ValueError("unrecognized silence alert outcome")
            outcomes[outcome] += 1
        finish = store.parse_utc_timestamp(record.get("finished_at"))
        status = record.get("status")
        if not isinstance(status, str) or status not in store.TERMINAL or not finish or not start <= finish <= now:
            continue
        ended += 1
        last = store.parse_utc_timestamp(record.get("last_output_at"))
        if not last or last > finish:
            placement = record.get("placement")
            server = placement.get("server") if isinstance(placement, dict) else record.get("server")
            route = "placed" if server and server != "main" else "bound" if record.get("review_attempt") else "local"
            unknown[route] += 1
    return dict(since=start.isoformat(), until=now.isoformat(), alerts=outcomes, ended_runs=ended,
                not_known=unknown.total(), unknown_by_route=dict(unknown))


if __name__ == "__main__":
    argparse.ArgumentParser(description="Count worker silence alerts and missing output times over seven days.").parse_args()
    print(json.dumps(weekly_counts(datetime.now(UTC)), sort_keys=True))

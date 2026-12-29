"""One stateless server capacity rule and a bounded, private comparison journal (#3993, #2960)."""

from __future__ import annotations

import argparse
import json
import os
import struct
import sys
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

from lu_machinery.common import json_depth
from lu_machinery.orchestration import admission_shadow

HOUR = 3600  # not-a-parameter: seconds per hour
DURATION = 48 * HOUR  # not-a-parameter: observation window decided in #3993
_STAMP = struct.Struct("!d")
_MAX_BYTES = 256 * 1024 * 1024  # not-a-parameter: journal safety bound
_KINDS = {"read-only", "workspace-write", "danger", "orchestrator", "review", "unknown"}
_PHASES = {"precheck", "evaluate", "locked", "placement", "queue", "retry"}
_SERVERS = ("main", "peer")


@dataclass(frozen=True)
class Limits:
    enforce: bool
    load_per_cpu: float
    cpu_avg10: float
    cpu_avg60: float
    io_full_avg60: float
    memory_avg10: float
    memory_avg60: float
    age_s: float


class Readings(NamedTuple):
    load_per_cpu: float | None
    cpu_avg10: float | None
    cpu_avg60: float | None
    io_full_avg60: float | None
    memory_avg10: float | None
    memory_avg60: float | None
    age_s: float | None


def number(value: object, *, percent: bool = False) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not 0 <= value <= (100 if percent else sys.float_info.max):
        return None
    return float(value)


def _values(sample: Readings) -> dict[str, float | None]:
    return {key: number(value, percent=key not in {"age_s", "load_per_cpu"})
            for key, value in sample._asdict().items()}


def closed_by(sample: Readings, limits: Limits) -> str | None:
    """Return None if open, otherwise the first unknown, stale or excessive reading. No I/O or clock."""
    values = _values(sample)
    for key, value in values.items():
        if value is None:
            return f"unknown:{key}"
    age = values.pop("age_s")
    if age is not None and age > limits.age_s:
        return "age_s"
    return next((key for key, value in values.items() if value is not None and value > getattr(limits, key)), None)


def _now() -> float:
    return time.time()


def _append(row: dict[str, Any]) -> None:
    """Two single O_APPEND writes, no shared lock. Count a failed detail write even across process death."""
    try:
        override = os.environ.get(admission_shadow.DIRECTORY_ENV)
        if not override and "PYTEST_CURRENT_TEST" in os.environ:
            return
        if override:
            base = Path(override)
        else:
            from lu_machinery import state_paths
            from lu_machinery.common.repo_root import state_root

            base = state_paths.admission_shadow_dir(state_root())
        root = base / "server-full"
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        stamp = _now()
        fd = os.open(root / "attempts", flags | os.O_RDWR, 0o600)
        try:
            first = os.pread(fd, _STAMP.size, 0)
            if first and stamp >= _STAMP.unpack(first)[0] + DURATION:
                return
            if os.fstat(fd).st_size >= _MAX_BYTES or os.write(fd, _STAMP.pack(stamp)) != _STAMP.size:
                return
        finally:
            os.close(fd)
        data = (json.dumps({"timestamp": stamp, **row}, allow_nan=False, separators=(",", ":")) + "\n").encode()
        fd = os.open(root / "decisions.jsonl", flags | os.O_WRONLY, 0o600)
        try:
            if os.fstat(fd).st_size + len(data) <= _MAX_BYTES:
                os.write(fd, data)
        finally:
            os.close(fd)
    except (OSError, ValueError, TypeError, OverflowError, RuntimeError, struct.error):  # Never veto on journal failure.
        return


def lock_timeout() -> None:
    _append({"event": "lock_timeout", "server": "main"})


def compare(sample: Readings, limits: Limits, *, current: str | None, shared: str | None,
            server: str, phase: str, kind: str, record: bool) -> str | None:
    """Compare the two gates before force overrides, carrying unrelated vetoes into both answers."""
    cause = closed_by(sample, limits)
    if record:
        _append({"server": server, "phase": phase, "kind": kind if kind in _KINDS else "unknown",
                 "current": current, "trial": shared or cause, "reading": cause, "readings": _values(sample)})
    return cause


def _kernel_events(path: Path, server: str, since: float, end: float) -> list[dict[str, Any]]:
    """One event for each kernel victim line, never copy a message, PID or process name."""
    events = []
    with path.open("rb") as stream:
        for raw in stream:
            doc = json_depth.loads(raw, max_depth=8)  # not-a-parameter: kernel export parser bound
            message = doc["MESSAGE"]
            if isinstance(message, str) and "Killed process " in message:
                stamp = int(doc["__REALTIME_TIMESTAMP"]) / 1_000_000
                if since <= stamp < end:
                    events.append({"server": server, "timestamp": stamp, "event": "oom"})
    return events


def _counts() -> dict[str, int]:
    return dict(decisions=0, current_open_trial_closed=0, current_closed_trial_open=0, unknown=0, stale=0)


def _decision(row: dict[str, Any]) -> bool:
    if row["phase"] not in _PHASES or row["kind"] not in _KINDS:
        return False
    sample = Readings(**row["readings"])
    return (sample._asdict() == _values(sample) and not any(isinstance(v, bool) for v in sample)
            and all(row[k] is None or isinstance(row[k], str) for k in ("current", "trial", "reading")))


def report(directory: Path, since: float | None, hours: int, main_kernel: Path, peer_kernel: Path) -> dict[str, Any]:
    """Count evaluations, not unique tasks. A stamped attempt without a valid matching row is missing."""
    with (directory / "attempts").open("rb") as stream:
        first = _STAMP.unpack(stream.read(_STAMP.size))[0]
        if since is None:
            since = first
        end = since + hours * HOUR
        stream.seek(0)
        attempts = Counter(t for (t,) in _STAMP.iter_unpack(stream.read()) if since <= t < end)
    events = _kernel_events(main_kernel, "main", since, end) + _kernel_events(peer_kernel, "peer", since, end)
    totals = _counts()
    servers = {name: _counts() for name in _SERVERS}
    hourly = [_counts() for _ in range(hours)]
    samples = []
    invalid = 0
    details = directory / "decisions.jsonl"
    if details.exists():
        with details.open("rb") as stream:
            for raw in stream:
                try:
                    row = json_depth.loads(raw, max_depth=4)  # not-a-parameter: journal parser bound
                    stamp = number(row["timestamp"])
                    server = row["server"]
                    if stamp is None or server not in _SERVERS:
                        raise ValueError
                    in_window = since <= stamp < end
                    if not since - HOUR <= stamp < end:
                        continue
                    if in_window and not attempts[stamp]:
                        raise ValueError
                    if row.get("event") == "lock_timeout":
                        if in_window:
                            events.append({"server": server, "timestamp": stamp, "event": "lock_timeout"})
                            attempts[stamp] -= 1
                        continue
                    if not _decision(row):
                        raise ValueError
                    samples.append({"timestamp": stamp, "server": server, "readings": row["readings"]})
                    if not in_window:
                        continue
                    attempts[stamp] -= 1
                    for counts in (totals, servers[server], hourly[int((stamp - since) // HOUR)]):
                        counts["decisions"] += 1
                        counts["current_open_trial_closed"] += row["current"] is None and row["trial"] is not None
                        counts["current_closed_trial_open"] += row["current"] is not None and row["trial"] is None
                        counts["unknown"] += (row["reading"] or "").startswith("unknown:")
                        counts["stale"] += row["reading"] == "age_s"
                except (KeyError, ValueError, TypeError, RecursionError):
                    invalid += 1
    samples.sort(key=lambda r: r["timestamp"])
    events.sort(key=lambda r: r["timestamp"])
    for event in events:
        event["prior_hour"] = [s for s in samples if s["server"] == event["server"]
                               and event["timestamp"] - HOUR <= s["timestamp"] < event["timestamp"]]
    bins = [{"start": since + i * HOUR, **counts} for i, counts in enumerate(hourly)]
    return {**totals, "window_complete": first <= since and end <= min(first + DURATION, _now()),
            "since": since, "until": end, "trial_start": first, "hours": bins, "servers": servers,
            "missing": attempts.total(), "invalid_rows_in_journal": invalid, "events": events}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare server admission rules from local files.\n"
        "Use after observation to check coverage and incidents. This cannot enable enforcement.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Example\n  python -m lu_machinery.orchestration.server_full --directory server-full "
        "--main-kernel main.jsonl --peer-kernel peer.jsonl\n"
        "Outputs: JSON on stdout, no writes.\nExit codes: 0 report, 1 unreadable evidence, 2 invalid window or arguments.\n"
        "Related: docs/runbooks/admission-psi-shadow.md, #3993 and #2960.",
    )
    parser.add_argument("--directory", type=Path, required=True, help="Journal containing attempts and decisions.jsonl")
    parser.add_argument("--since", type=datetime.fromisoformat, help="ISO time with offset, e.g. 2026-12-29T00:00Z (default first sample)")
    parser.add_argument("--hours", type=int, default=DURATION // HOUR, help="Whole hours to compare (1 to 48, default 48)")
    parser.add_argument("--main-kernel", type=Path, required=True, help="Main kernel journalctl JSON lines")
    parser.add_argument("--peer-kernel", type=Path, required=True, help="Peer kernel journalctl JSON lines")
    args = parser.parse_args(argv)
    if not 1 <= args.hours <= DURATION // HOUR or (args.since and args.since.tzinfo is None):
        parser.error("use 1 to 48 hours and include a UTC offset")
    try:
        result = report(args.directory, args.since.timestamp() if args.since else None,
                        args.hours, args.main_kernel, args.peer_kernel)
        print(json.dumps(result, allow_nan=False))
    except (OSError, KeyError, TypeError, ValueError, OverflowError, struct.error):
        print("Trial or kernel evidence missing, unreadable or malformed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

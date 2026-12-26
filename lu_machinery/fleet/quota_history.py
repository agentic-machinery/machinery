"""Hourly, privacy-safe allowance history for the eight quota slots (#11144, #12696, #1754).

``collect`` appends one allowlisted JSON line per series (slot and window) from the Monitor's
``/api/state/routing-budget``: every slot's weekly window, and the five-hour window of the AGY
Claude/GPT quota, whose exhaustion AGY answers with 429 while the weekly window still has room.
``resets`` reports observed used-percent drops and reset-timestamp jumps with weekdays; it infers no schedule.
"""

import argparse
import collections
import datetime as dt
import fcntl
import http.client
import json
import math
import os
import stat
import sys
import urllib.request
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.common.safe_open import UnsafeEntryError, safe_open_below
from lu_machinery.common.safe_unit_install import InstallError, open_unit_dir

# Deepest JSON this module reads (json_depth): the Monitor routing-budget response and its own sample lines.
_JSON_MAX_DEPTH = 128
# First read of :func:`load_since`: over two days of samples ten minutes apart.
_TAIL_BYTES = 1024 * 1024  # not-a-parameter: first read size, doubled until the asked time is covered

SLOTS = (
    "codex", "codex:a", "codex:b", "claude:a", "claude:b", "grok",
    "antigravity", "agy:gemini:b", "agy:claude_gpt", "agy:claude_gpt:b",
)
SLOT_PROVIDER = {slot: slot.split(":")[0] for slot in SLOTS}
# The recorded (slot, window) series, in write order.
SERIES = (
    *((slot, "weekly") for slot in SLOTS),
    ("agy:claude_gpt", "five_hour"),
    ("agy:claude_gpt:b", "five_hour"),
)
# The AGY Claude/GPT rows of the subscriptions snapshot (``subscriptions.POOL_IDS``) and the block each window reads.
AGY_CLAUDE_GPT_ACCOUNT = "AGY Claude/GPT"
AGY_B_GEMINI_ACCOUNT = "AGY b Gemini"
AGY_B_CLAUDE_GPT_ACCOUNT = "AGY b Claude/GPT"
_SUBSCRIPTION_ACCOUNT_BY_SLOT = {
    "agy:claude_gpt": AGY_CLAUDE_GPT_ACCOUNT,
    "agy:claude_gpt:b": AGY_B_CLAUDE_GPT_ACCOUNT,
}
SUBSCRIPTION_WINDOW_BLOCK = {"weekly": "weekly", "five_hour": "session"}
STATUSES = ("known", "stale", "unknown")
# Fixed codes only: exception text and payload values are never persisted or printed.
REASONS = frozenset(
    {"source_unavailable", "row_missing", "value_invalid", "source_stale", "not_fresh", "source_time_invalid"}
)
FRESH_LABELS = frozenset({"ok", "fresh", "live", "current"})
# The subscriptions snapshot the pools view is built from is served only on request; the slot reads its read time.
ROUTING_BUDGET_PATH = "/api/state/routing-budget?include_subscriptions=true"
# The Monitor's own bound when a snapshot publishes no usable ``diagnostics.stale_threshold_s``
# (``scripts.api.state_router.ROUTING_BUDGET_MAX_AGE_S``; a test keeps the two equal).
ROUTING_BUDGET_MAX_AGE_S = 900.0
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
FILE_ENV = "LU_QUOTA_HISTORY_FILE"
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
UNCERTAINTY = {
    "used_drop": "the reset lies between the two observations; its exact time is unknown",
    "reset_timestamp_jump": "the reported reset timestamp changed; this is not an observed reset",
}


def default_path() -> Path:
    """``$LU_QUOTA_HISTORY_FILE``, else the user-local state directory."""
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(os.environ.get(FILE_ENV) or f"{state}/learn-ukrainian/quota-history/samples.jsonl")


def _moment(value: Any) -> dt.datetime | None:
    """A timezone-aware ISO timestamp as a UTC datetime; anything else, including one whose UTC
    value falls outside the representable years 1..9999, is None."""
    if not isinstance(value, str):
        return None
    try:
        moment = dt.datetime.fromisoformat(value)
        return None if moment.tzinfo is None else moment.astimezone(dt.UTC)
    except (ValueError, OverflowError):
        return None


def _utc(value: Any) -> str | None:
    """A timezone-aware ISO timestamp as UTC ``...Z``; anything else is None."""
    moment = _moment(value)
    return None if moment is None else moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def _number(value: Any) -> float | None:
    """A finite, non-boolean JSON number as a float, else None. An integer too large for a float is None."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _pct(value: Any) -> float | None:
    """A finite, non-boolean number in 0..100, else None."""
    number = _number(value)
    return number if number is not None and 0 <= number <= 100 else None


def _node(container: Any, *keys: str) -> dict[str, Any] | None:
    for key in keys:
        container = container.get(key) if isinstance(container, dict) else None
    return container if isinstance(container, dict) else None


def _fields(
    status: str, reason: str | None = None, source: Any = None, used: float | None = None, resets: Any = None
) -> dict[str, Any]:
    return {
        "source_observed_at": _utc(source),
        "used_percent": used,
        "resets_at": _utc(resets),
        "status": status,
        "reason": reason,
    }


RECORD_FIELDS = frozenset(_fields("unknown")) | {"provider", "slot", "window", "observed_at"}


def _series_label(slot: str, window: str) -> str:
    """A series' report name: the slot for its weekly window, ``slot/window`` otherwise."""
    return slot if window == "weekly" else f"{slot}/{window}"


def _subscription_account(payload: dict[str, Any], account: str) -> dict[str, Any] | None:
    """The first account row named ``account`` in the served subscriptions snapshot, else None."""
    providers = (_node(payload, "subscriptions") or {}).get("providers")
    for provider in providers if isinstance(providers, list) else []:
        accounts = provider.get("accounts") if isinstance(provider, dict) else None
        rows: list[Any] = accounts if isinstance(accounts, list) else []
        for row in rows:
            if isinstance(row, dict) and row.get("account") == account:
                found: dict[str, Any] = row
                return found
    return None


def _snapshot_bounds(payload: dict[str, Any]) -> tuple[float, bool]:
    """The routing snapshot's age bound and whether the snapshot itself is past it.

    The Monitor publishes ``diagnostics.stale_threshold_s`` and ``diagnostics.data_age_s`` (source
    age plus time in its cache); past the threshold a snapshot must not authorize a lane. Like the
    Monitor, a missing or unusable threshold falls back to :data:`ROUTING_BUDGET_MAX_AGE_S`. A
    present but invalid age cannot be checked against the bound and counts as past it.
    """
    diagnostics = _node(payload, "diagnostics") or {}
    threshold = _number(diagnostics.get("stale_threshold_s"))
    if threshold is None or threshold <= 0:
        threshold = ROUTING_BUDGET_MAX_AGE_S
    raw_age = diagnostics.get("data_age_s")
    age = _number(raw_age)
    return threshold, raw_age is not None and (age is None or age > threshold)


def _slot_fields(slot: str, window: str, payload: dict[str, Any], observed: dt.datetime) -> dict[str, Any]:
    """One series' fields. Anything not proven fresh and valid stays null.

    ``known`` needs a fresh label, an explicit ``stale: false``, a source time that is valid, not
    after ``observed`` and no older than the snapshot's age bound, and a valid value.
    Agent rows also need the snapshot itself within that threshold; the per-account Claude and
    Codex rows keep their own evidence, so a stored snapshot's age does not apply to them.

    ``agy:claude_gpt`` reads the subscriptions snapshot's AGY Claude/GPT account row, the reading
    the routing-budget ``pools`` view is built from: the reading's ``read_at`` and its
    ``fresh``/``stale`` status, and the window's own used percent and reset. The served copy is
    aged with its snapshot, so that row keeps its own evidence too. A window that is not ``ok``
    has no value.
    """
    threshold, snapshot_expired = _snapshot_bounds(payload)
    if slot in _SUBSCRIPTION_ACCOUNT_BY_SLOT:
        row = _subscription_account(payload, _SUBSCRIPTION_ACCOUNT_BY_SLOT[slot])
        if row is None:
            return _fields("unknown", "row_missing")
        reading = _node(row, "reading") or {}
        block = _node(row, SUBSCRIPTION_WINDOW_BLOCK[window]) or {}
        used = _pct(block.get("used_pct")) if block.get("status") == "ok" else None
        source, resets = reading.get("read_at"), block.get("resets_at")
        label = reading.get("status")
        stale_flag = {"fresh": False, "stale": True}.get(label) if isinstance(label, str) else None
        snapshot_expired = False
    elif slot == "agy:gemini:b":
        row = _node(payload, "agy_accounts", slot)
        account_meta = _node(row, "codexbar") if row is not None else None
        if account_meta is not None:
            used = _pct(account_meta.get("weekly_used_pct"))
            source, resets = account_meta.get("fetched_at"), account_meta.get("weekly_resets_at")
            label, stale_flag = account_meta.get("freshness"), account_meta.get("stale")
        else:
            sub_row = _subscription_account(payload, AGY_B_GEMINI_ACCOUNT)
            if sub_row is None:
                return _fields("unknown", "row_missing")
            reading = _node(sub_row, "reading") or {}
            block = _node(sub_row, SUBSCRIPTION_WINDOW_BLOCK[window]) or {}
            used = _pct(block.get("used_pct")) if block.get("status") == "ok" else None
            source, resets = reading.get("read_at"), block.get("resets_at")
            label = reading.get("status")
            stale_flag = {"fresh": False, "stale": True}.get(label) if isinstance(label, str) else None
        snapshot_expired = False
    elif slot.startswith("claude:") or slot.startswith("codex:"):
        family = slot.split(":", 1)[0]
        row = _node(payload, f"{family}_accounts", slot)
        if row is None:
            return _fields("unknown", "row_missing")
        if family == "claude":
            weekly = _node(row, "weekly") or {}
            left = _pct(weekly.get("left_pct"))
            used = None if left is None else 100.0 - left
            source, resets = row.get("updated"), weekly.get("resets_at")
            label, stale_flag = row.get("status"), row.get("stale")
        else:
            # Same rule as the Claude account rows: this account's own probe, not ``agents.codex``.
            account_meta = _node(row, "codexbar") or {}
            used = _pct(account_meta.get("weekly_used_pct"))
            # The probe can report the percent alone; the pool's verdict then has the meter's reset.
            resets = account_meta.get("weekly_resets_at") or (_node(row, "pool_pace") or {}).get("weekly_resets_at")
            source, label, stale_flag = account_meta.get("fetched_at"), account_meta.get("freshness"), account_meta.get("stale")
        snapshot_expired = False
    else:
        # The antigravity slot reads the Monitor's aggregate ``gemini`` agent row.
        lane = "gemini" if slot == "antigravity" else slot
        meta = _node(payload, "agents", lane, "codexbar")
        if meta is None:
            return _fields("unknown", "row_missing")
        used, source, resets = _pct(meta.get("weekly_used_pct")), meta.get("fetched_at"), meta.get("weekly_resets_at")
        label, stale_flag = meta.get("freshness"), meta.get("stale")
    label = label if isinstance(label, str) else None  # an unhashable label must not reach the set test
    if stale_flag is True or str(label or "").startswith("stale"):
        return _fields("stale", "source_stale", source)
    if label not in FRESH_LABELS or stale_flag is not False:
        return _fields("unknown", "not_fresh", source)
    source_moment = _moment(source)
    if source_moment is None or source_moment > observed:
        return _fields("unknown", "source_time_invalid")
    if snapshot_expired or (observed - source_moment).total_seconds() > threshold:
        return _fields("stale", "source_stale", source)
    if used is None:
        return _fields("unknown", "value_invalid", source)
    return _fields("known", None, source, used, resets)


def collect(base: str, timeout: float, now: dt.datetime | None = None) -> list[dict[str, Any]]:
    """One bounded fetch, one row per series. An unreachable Monitor yields one explicit unknown per series.

    The observation time is taken after the response arrives (or is ``now``), so a source sample
    refreshed while the request was in flight is never later than it.
    """
    try:
        with urllib.request.urlopen(base + ROUTING_BUDGET_PATH, timeout=timeout) as response:
            payload = json_depth.loads(response.read(MAX_RESPONSE_BYTES).decode("utf-8"), max_depth=_JSON_MAX_DEPTH)
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        payload = None
    moment = (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC)
    observed = _utc(moment.isoformat())
    rows = []
    for slot, window in SERIES:
        if isinstance(payload, dict):
            fields = _slot_fields(slot, window, payload, moment)
        else:
            fields = _fields("unknown", "source_unavailable")
        rows.append({"provider": SLOT_PROVIDER[slot], "slot": slot, "window": window, "observed_at": observed, **fields})
    return rows


class UnsafeHistoryPathError(OSError):
    """The history path is not a private regular file in a private directory reached without a symlink.

    The message is fixed wording and never names a path.
    """

    def __init__(self) -> None:
        super().__init__("history path refused: not a private regular file in a private directory")


def _require_private(info: os.stat_result) -> None:
    """Refuse an entry another user owns or that grants any group or other permission bit."""
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise UnsafeHistoryPathError


def append(path: Path, rows: list[dict[str, Any]]) -> None:
    """Append all rows in one locked write. Never truncates, rewrites, prunes or changes permissions.

    The directory is reached one component at a time without following a symlink (missing
    components are created 0700) and must be ours and 0700-private; the file is opened through
    that descriptor with ``O_NOFOLLOW`` and must be our regular file, 0600-private. Anything else
    raises :class:`UnsafeHistoryPathError` before a byte is written.
    """
    data = "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows).encode("utf-8")
    try:
        dir_fd = open_unit_dir(path.parent, create=True, directory_mode=0o700)
    except InstallError:
        raise UnsafeHistoryPathError from None
    if dir_fd is None:  # a component vanished during the walk
        raise UnsafeHistoryPathError
    try:
        _require_private(os.fstat(dir_fd))
        fd = safe_open_below(dir_fd, path.name, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    except UnsafeEntryError:
        raise UnsafeHistoryPathError from None
    finally:
        os.close(dir_fd)
    with os.fdopen(fd, "ab") as handle:
        _require_private(os.fstat(handle.fileno()))
        fcntl.flock(handle, fcntl.LOCK_EX)
        handle.write(data)


def _validate(row: Any) -> dict[str, Any] | None:
    """A stored line as a typed sample, or None unless it is exactly one of our records."""
    if not isinstance(row, dict) or set(row) != RECORD_FIELDS:
        return None
    status, reason, used = row["status"], row["reason"], row["used_percent"]
    if SLOT_PROVIDER.get(row["slot"]) != row["provider"] or status not in STATUSES:
        return None
    if not isinstance(row["window"], str) or (row["slot"], row["window"]) not in SERIES:
        return None
    if reason is not None and reason not in REASONS:
        return None
    parsed = {key: None if row[key] is None else _utc(row[key]) for key in ("source_observed_at", "resets_at")}
    observed = _utc(row["observed_at"])
    if observed is None or any(parsed[key] is None and row[key] is not None for key in parsed):
        return None
    if (status == "known") != (reason is None) or (status == "known") != (used is not None):
        return None
    # A known sample is one the collector proved fresh: a valid value and a source time not after the observation.
    source = parsed["source_observed_at"]
    if status == "known" and (_pct(used) is None or source is None or source > observed):
        return None
    return {**row, **parsed, "observed_at": observed}


def _sample(line: bytes) -> dict[str, Any] | None:
    """One stored line as a valid sample, else None: invalid or too deeply nested JSON, or an unhashable value."""
    try:
        return _validate(json_depth.loads(line, max_depth=_JSON_MAX_DEPTH))
    except (TypeError, ValueError, RecursionError):
        return None


def load(path: Path) -> tuple[list[dict[str, Any]], int]:
    """Valid samples in file order, and the count of lines that are not valid records."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return [], 0
    # JSONL is LF-delimited; U+2028 stays inside a record
    parsed = [_sample(line) for line in filter(bytes.strip, raw.split(b"\n"))]
    samples = [sample for sample in parsed if sample is not None]
    return samples, len(parsed) - len(samples)


def load_since(path: Path, since: dt.datetime) -> list[dict[str, Any]]:
    """Valid samples in file order, from the end of the append-only file back to one observed before ``since``.

    Older samples come along; a caller filters by time. The bytes read double until the time is covered or the
    file is read whole, so a dense or damaged tail never hides a needed sample. Collections append in time
    order except for ones that overlap: a caller adds a margin to ``since`` for those.
    """
    try:
        handle = path.open("rb")
    except FileNotFoundError:
        return []
    with handle:
        size, span = handle.seek(0, os.SEEK_END), _TAIL_BYTES
        while True:
            start = max(0, size - span)
            handle.seek(start)
            lines = handle.read().split(b"\n")
            if start == 0:
                break
            del lines[0]  # cut by the seek
            oldest = next(filter(None, map(_sample, lines)), None)
            if oldest is not None and dt.datetime.fromisoformat(oldest["observed_at"]) < since:
                break
            span *= 2
    return [sample for sample in map(_sample, lines) if sample is not None]


def _weekday(stamp: str | None) -> str | None:
    return None if stamp is None else WEEKDAYS[dt.datetime.fromisoformat(stamp).weekday()]


def _event(kind: str, prev: dict[str, Any], cur: dict[str, Any]) -> dict[str, Any]:
    event = {
        "kind": kind,
        "slot": cur["slot"],
        "window": cur["window"],
        "previous_observed_at": prev["observed_at"],
        "observed_at": cur["observed_at"],
        "observed_weekday": _weekday(cur["observed_at"]),
        "uncertainty": UNCERTAINTY[kind],
    }
    if kind == "used_drop":
        return {**event, "previous_used_percent": prev["used_percent"], "used_percent": cur["used_percent"]}
    return {
        **event,
        "previous_resets_at": prev["resets_at"],
        "resets_at": cur["resets_at"],
        "previous_resets_weekday": _weekday(prev["resets_at"]),
        "resets_weekday": _weekday(cur["resets_at"]),
    }


def analyze(samples: list[dict[str, Any]], malformed: int) -> dict[str, Any]:
    """Events between consecutive known observations of one series, in observed-time order.

    A series is one slot's window; ``slots`` counts each under :func:`_series_label`.
    Duplicates (same series, source time, values) count once. Out-of-order lines are sorted into place.
    Unknown and stale samples are counted but never compared.
    """
    counts = {_series_label(*series): collections.Counter() for series in SERIES}
    out_of_order, latest = 0, ""
    for sample in samples:
        out_of_order += sample["observed_at"] < latest
        latest = max(latest, sample["observed_at"])
        counts[_series_label(sample["slot"], sample["window"])][sample["status"]] += 1
    events, seen, previous, duplicates = [], set(), {}, 0
    for sample in sorted(samples, key=lambda item: item["observed_at"]):
        if sample["status"] != "known":
            continue
        series = (sample["slot"], sample["window"])
        key = (*series, sample["source_observed_at"], sample["used_percent"], sample["resets_at"])
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        prev = previous.get(series)
        previous[series] = sample
        if prev is None:
            continue
        if sample["used_percent"] < prev["used_percent"]:
            events.append(_event("used_drop", prev, sample))
        if prev["resets_at"] and sample["resets_at"] and prev["resets_at"] != sample["resets_at"]:
            events.append(_event("reset_timestamp_jump", prev, sample))
    return {
        "valid_samples": len(samples),
        "malformed_lines": malformed,
        "duplicate_samples": duplicates,
        "out_of_order_samples": out_of_order,
        "known_samples": sum(slot["known"] for slot in counts.values()),
        "slots": {name: {status: slot[status] for status in STATUSES} for name, slot in counts.items()},
        "events": events,
    }


def _render(report: dict[str, Any]) -> str:
    lines = [
        f"valid samples: {report['valid_samples']}, malformed lines: {report['malformed_lines']}, "
        f"duplicates: {report['duplicate_samples']}, out of order: {report['out_of_order_samples']}",
        *(f"  {slot}: " + " ".join(f"{k}={v}" for k, v in counts.items()) for slot, counts in report["slots"].items()),
    ]
    if report["known_samples"] == 0:
        lines.append("no known samples: this history cannot evidence any reset")
    lines.append("observed changes only; no reset schedule is inferred")
    for event in report["events"]:
        if event["kind"] == "used_drop":
            detail = f"{event['previous_used_percent']}% -> {event['used_percent']}%"
        else:
            detail = f"reset {event['previous_resets_at']} ({event['previous_resets_weekday']})"
            detail += f" -> {event['resets_at']} ({event['resets_weekday']})"
        lines.append(
            f"  {event['kind']} {_series_label(event['slot'], event['window'])} between {event['previous_observed_at']} and "
            f"{event['observed_at']} (observed {event['observed_weekday']}): {detail}; {event['uncertainty']}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    # Named as it was started: by its import name under ``-m``, else by its file.
    entry = f"-m {__spec__.name}" if __spec__ is not None else os.fspath(__file__)
    parser = argparse.ArgumentParser(prog=f"python {entry}", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    collect_cmd = commands.add_parser("collect", help="append one sanitized row per series (hourly timer)")
    collect_cmd.add_argument("--timeout", type=float, default=10.0, help="Monitor request timeout in seconds")
    resets_cmd = commands.add_parser("resets", help="report observed used-percent drops and reset jumps")
    resets_cmd.add_argument("--json", action="store_true", help="print JSON instead of text")
    for command in (collect_cmd, resets_cmd):
        command.add_argument("--file", type=Path, help=f"history file (default: ${FILE_ENV} or the user state dir)")
    args = parser.parse_args(argv)
    path = args.file or default_path()
    if args.command == "collect":
        base = os.environ.get("DELEGATE_MONITOR_API", "http://127.0.0.1:8765").rstrip("/")
        rows = collect(base, args.timeout)
        try:
            append(path, rows)
        except UnsafeHistoryPathError:
            print("quota-history: unsafe history path refused; no rows written", file=sys.stderr)
            return 1
        except OSError:
            print("quota-history: append failed; no rows written", file=sys.stderr)
            return 1
        statuses = dict(collections.Counter(row["status"] for row in rows))
        reasons = dict(collections.Counter(row["reason"] for row in rows if row["reason"]))
        print(f"quota-history: appended {len(rows)} rows; status={statuses}; reasons={reasons or 'none'}")
        return 0
    samples, malformed = load(path)
    report = analyze(samples, malformed)
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else _render(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

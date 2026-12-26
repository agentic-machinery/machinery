"""Read cumulative session reports for the Fleet and Subscriptions pages."""

from __future__ import annotations

import os
import re
import stat
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.session_streams.model import parse_timestamp

_COMPUTERS = ("own-mac", "own-windows")
_TOOLS = ("claude", "codex")
_ACCOUNT = re.compile(r"[A-Za-z]|unknown")
_SESSION = re.compile(r"[A-Za-z0-9_-]{1,128}")
_TOKEN_FIELDS = ("input", "output", "cache_read", "cache_write")
_COUNTER_FIELDS = (*_TOKEN_FIELDS, "tool_calls", "errors")
_MAX_LINE_BYTES = 4096  # not-a-parameter: hard parser bound for one flat own-report.v1 record
# The writer rotates after crossing 16 MiB. Allow the last append in that file.
_MAX_FILE_BYTES = 16 * 1024 * 1024 + _MAX_LINE_BYTES
_MAX_FILE_ROWS = 100_000  # not-a-parameter: parser allocation ceiling for a file full of short broken lines
_MAX_SAFE_INT = (1 << 53) - 1  # not-a-parameter: largest integer the browser can represent exactly
_WINDOW = timedelta(days=7)  # not-a-parameter: the Fleet and Subscriptions views show a seven-day window
_OPEN_FOR = timedelta(hours=1)  # not-a-parameter: the session-state contract defines an hour of silence


@dataclass(frozen=True)
class _Report:
    session: str
    tool: str
    received: datetime
    state: str
    model: str
    account: str
    project: str
    start: datetime
    end: datetime
    counters: dict[str, int]


def _label(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 128 and value.isprintable()


def _parse(line: bytes, computer: str) -> _Report | None:
    if not line or len(line) > _MAX_LINE_BYTES:
        return None
    try:
        row = json_depth.loads(line.decode("utf-8"), max_depth=1)
        if not isinstance(row, dict) or row.get("schema") != "own-report.v1" or row.get("computer") != computer:
            return None
        tool, session, state = row["tool"], row["session"], row["state"]
        model, account, project = row["model"], row["account"], row["project"]
        if tool not in _TOOLS or state not in ("open", "ended"):
            return None
        if not _SESSION.fullmatch(session) or not _ACCOUNT.fullmatch(account) or not (_label(model) and _label(project)):
            return None
        counters = {field: row[field] for field in _COUNTER_FIELDS}
        if any(type(value) is not int or not 0 <= value <= _MAX_SAFE_INT for value in counters.values()):
            return None
        return _Report(session, tool, parse_timestamp(row["received"]), state, model, account.lower(), project,
                       parse_timestamp(row["start"]), parse_timestamp(row["end"]), counters)
    except (ValueError, KeyError, TypeError, RecursionError):
        return None


def _read_file(path: Path) -> tuple[list[bytes], bool] | None:
    """Take a bounded tail of a single inode, newest append last."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("report must be a regular file")
        offset = max(0, info.st_size - _MAX_FILE_BYTES)
        with open(fd, "rb", closefd=False) as stream:
            stream.seek(offset)
            data = stream.read(info.st_size - offset)
    finally:
        os.close(fd)
    lines = data.rsplit(b"\n", _MAX_FILE_ROWS + 1)
    if lines and lines[-1] == b"":
        lines.pop()
    if len(lines) > _MAX_FILE_ROWS:
        return lines[-_MAX_FILE_ROWS:], True
    if offset:
        return lines[1:], True  # The first line can start in the middle of a report.
    return lines, False


def _sessions(directory: Path, computer: str, now: datetime) -> tuple[str, list[_Report]]:
    availability = "missing"
    latest = []
    seen: set[tuple[str, str]] = set()
    cutoff = now - _WINDOW
    try:
        for suffix in (".jsonl", ".1.jsonl"):
            reading = _read_file(directory / (computer + suffix))
            if reading is None:
                continue
            lines, clipped = reading
            if availability == "missing":
                availability = "available"
            if clipped:
                availability = "partial"
            for line in reversed(lines):
                row = _parse(line, computer)
                if row is None:
                    availability = "partial"
                    continue
                if row.received > now:
                    continue
                identity = (row.tool, row.session)
                if identity not in seen:
                    seen.add(identity)
                    if row.received >= cutoff:
                        latest.append(row)
    except OSError:
        return "unavailable", []
    return availability, latest


def _session_row(row: _Report, now: datetime) -> dict[str, Any]:
    state = "no_news" if row.state == "open" and now - row.received >= _OPEN_FOR else row.state
    return {
        "tool": row.tool, "model": row.model, "account": row.account, "project": row.project,
        "state": state, "received": row.received.isoformat(), "start": row.start.isoformat(), "end": row.end.isoformat(),
        "open_until": (row.received + _OPEN_FOR).isoformat() if state == "open" else None,
    }


def read_own_computers(plane_root: Path | None, *, now: datetime, max_rows: int) -> dict[str, Any]:
    """Project the last report per computer, tool and session within the server-time window."""
    computers = []
    accounts: dict[str, Counter[str]] = {}
    for computer in _COMPUTERS:
        availability, reports = (
            _sessions(plane_root / "external-reports", computer, now) if plane_root is not None else ("unavailable", [])
        )
        groups: dict[tuple[str, str, str, str], Counter[str]] = {}
        for row in reports:
            group = groups.setdefault((row.tool, row.model, row.account, row.project), Counter())
            group.update(row.counters)
            group["sessions"] += 1
            if row.account != "unknown":
                totals = accounts.setdefault(f"{row.tool}:{row.account}", Counter())
                totals.update({field: row.counters[field] for field in _TOKEN_FIELDS})
        # Current sessions first, then the most recent other reports, including ended sessions.
        reports.sort(key=lambda row: (row.state == "open" and now - row.received < _OPEN_FOR, row.received), reverse=True)
        usage = [
            {"tool": tool, "model": model, "account": account, "project": project, **totals}
            for (tool, model, account, project), totals in sorted(groups.items())[:max_rows]
        ]
        computers.append({
            "computer": computer, "availability": availability, "usage": usage,
            "sessions": [_session_row(row, now) for row in reports[:max_rows]],
            "usage_truncated": len(groups) > max_rows, "sessions_truncated": len(reports) > max_rows,
        })
    return {"observed_at": now.isoformat(), "computers": computers, "accounts": accounts}

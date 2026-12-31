"""Summarize completed UTC days and publish redacted error digests."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import suppress
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryFile, mkstemp
from typing import Any

from lu_machinery import state_paths
from lu_machinery.api.opsec_scan import scan_text
from lu_machinery.common import json_depth
from lu_machinery.common.task_scratch import PYTEST_NAMESPACE_DIRNAME
from lu_machinery.common.task_store_paths import require_not_direct_task_store_path
from lu_machinery.dispatcher import store
from lu_machinery.dispatcher.pool_selector import provider_error_events
from lu_machinery.dispatcher.providers.codex import UNKNOWN_EXEC_REJECTION, exec_rejection_reason
from lu_machinery.secret_redactor import iter_url_matches, redact_text

_UNIT_FIELDS = "_SYSTEMD_USER_UNIT,_SYSTEMD_UNIT,_COMM,_UID,_PID,USER_UNIT,SYSLOG_IDENTIFIER"
_DAY_FIELDS = f"PRIORITY,_TRANSPORT,{_UNIT_FIELDS},MESSAGE,MESSAGE_ID"
# SD_MESSAGE_UNIT_FAILURE_RESULT, emitted when a unit enters the failed state.
# SD_MESSAGE_UNIT_FAILED describes a failed start job and can accompany this record.
_UNIT_FAILURE = "d9b373ed55a64feb8242e02dbe79a49c"
_JOURNAL_TIMEOUT_S = 300
_EGRESS_TIMEOUT_S = 60
_MICROSECOND = timedelta(microseconds=1)
_VERSION = "v1"
_LEDGER = "error-digest-kinds.v1.json"
_PUBLISH_STATE = ".error-digest-publish.v2.json"
_REPORT_PREFIX = "error-digest-"
_TOP_KINDS = 10
_JOURNAL_HEADLINE_LIMIT = 140
_JOURNAL_BODY_LIMIT = 2000
_SIGNATURE = re.compile(r"[0-9a-f]{12}")
_KIND_FIELDS = frozenset({"first_seen", "source", "severity", "template"})
_LEDGER_FIELDS = _KIND_FIELDS | {"proposed_at", "proposal_day"}
_PENDING_KIND_FIELDS = _KIND_FIELDS | {"sig", "count", "group"}
_SEVERITIES = ("error", "warning", "unparsed")
_TIMESTAMP = re.compile(
    r"(?<!\w)\d{4}-\d\d-\d\d(?:[Tt ]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:[Zz]|[+-]\d\d:?\d\d| UTC)?)?(?!\w)"
    r"|(?<!\w)\d\d:\d\d:\d\d(?:[.,]\d+)?(?!\w)"
)
_UUID = re.compile(r"(?i)[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_UNIT_ID = re.compile(_UUID.pattern + r"$")
_ID_TOKEN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_ISSUE = re.compile(r"#\d+\b")
_HEX = re.compile(r"(?i)\b(?:0x)?[0-9a-f]{7,64}\b")
_EMAIL_HOST = re.compile(r"@[A-Za-z0-9\ue000-\ue009.-]+")
_IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?(?![\w:]|\.\d)")
_IPV6 = re.compile(r"(?<![\w:])(?:\[[0-9a-fA-F:.]+(?:%[\w.-]+)?\](?::\d+)?"
                   r"|[0-9a-fA-F]*:[0-9a-fA-F:.]*:[0-9a-fA-F:.]*(?:%[\w.-]+)?)(?![\w:])")
_PATH = re.compile(r"""(?<![\w/])(?:~[\w\ue000-\ue009.-]*)?/[^\s<>"'`]+""")
_NUMBER = re.compile(r"(?<!\w)[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")
_REASON = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
_MCP_PHASE = re.compile(r"[a-z][a-z/_-]{0,63}")
_SLOW_REQUEST_LOG = " [WARNING] lu_machinery.api.resilience: slow_api_request "
_SLOW_REQUEST_FIELDS = ("method=", "path=", "status=", "duration_ms=", "planned_wait_ms=", "source=")
_ROUTE_TEMPLATE = re.compile(r"/(?!/)(?:[A-Za-z0-9._~/-]|\{[A-Za-z_]\w*(?::[A-Za-z_]\w*)?\})*", re.ASCII)
_HTTP_STATUS = re.compile(r"[1-5][0-9]{2}")
_OVERLAY_XINO_WARNING = re.compile(
    r"overlayfs: fs on '(/[^'\r\n]+)' does not support file handles, falling back to xino=off\."
)
# During normalization a replacement can be inside a URL or path that a
# later step removes. Keep markers out of those token delimiters until done.
_MARKERS = {name: chr(0xE000 + index) for index, name in enumerate(
    ("ts", "uuid", "task", "agent", "n", "hex", "url", "email", "addr", "path")
)}
_EXPAND_MARKERS = str.maketrans({value: f"<{name}>" for name, value in _MARKERS.items()})
_CLEAR_MARKERS = str.maketrans({value: "\ufffd" for value in _MARKERS.values()})
_EMAIL_NAME_PUNCTUATION = frozenset("_.!#$%&'*+/=?^`{|}~-" + "".join(_MARKERS.values()))


class DigestError(ValueError):
    """A refusal safe to display without source paths or payload text."""


class PartialJournalError(DigestError):
    """A journal window that can no longer be reconstructed."""


def _address(match: re.Match[str]) -> str:
    value = match.group()
    if value.startswith("["):
        address = value[1:value.index("]")]
    elif match.re is _IPV4:
        address = value.partition(":")[0]
    else:
        address = value.rstrip(".")
    try:
        ipaddress.ip_address(address)
    except ValueError:
        return value
    return _MARKERS["addr"] + (value[len(address):] if match.re is _IPV6 and not value.startswith("[") else "")


def _replace_emails(text: str) -> str:
    parts: list[str] = []
    cursor = 0
    # Start at @ so a long run without a hostname is never retried at each
    # character. Backward scans stop at separators or already emitted text.
    for match in _EMAIL_HOST.finditer(text):
        host = match.group()[1:].rstrip(".")
        if "." not in host or not all(host.split(".")):
            continue
        start = match.start()
        while start > cursor:
            char = text[start - 1]
            if not char.isalnum() and char not in _EMAIL_NAME_PUNCTUATION:
                break
            start -= 1
        if start < match.start():
            parts.extend((text[cursor:start], _MARKERS["email"]))
            cursor = match.start() + 1 + len(host)
    parts.append(text[cursor:])
    return "".join(parts)


def normalise(message: str, task_ids: set[str], agent_names: set[str]) -> str:
    """Return the first-line v1 template with exact dispatcher identity replacement."""
    first_line = message.partition("\n")[0].partition("\r")[0]
    if reason := exec_rejection_reason(first_line):
        if reason == UNKNOWN_EXEC_REJECTION:
            return "CreateProcess { message: Rejected(<cmd>) }"
        return f"CreateProcess {{ reason_code: {reason} }}"
    # Redact intact credentials before replacing numeric fields or clipping the template.
    text = (redact_text(first_line) or "").translate(_CLEAR_MARKERS)
    text = _TIMESTAMP.sub(_MARKERS["ts"], text)

    def replace_id(match: re.Match[str]) -> str:
        token = match.group()
        # Match against the original token so a UUID inside a known task ID
        # doesn't split that ID into two tokens.
        stem = token.rstrip(".")
        for candidate in (token, stem + "." if len(stem) < len(token) else token, stem):
            if candidate in task_ids:
                return _MARKERS["task"] + token[len(candidate):]
            if candidate in agent_names:
                return _MARKERS["agent"] + token[len(candidate):]
        return _UUID.sub(_MARKERS["uuid"], token)

    text = _ID_TOKEN.sub(replace_id, text)
    text = _ISSUE.sub("#" + _MARKERS["n"], text)
    text = _HEX.sub(_MARKERS["hex"], text)
    parts: list[str] = []
    cursor = 0
    for match in iter_url_matches(text):
        parts.extend((text[cursor:match.start()], _MARKERS["url"]))
        cursor = match.end()
    parts.append(text[cursor:])
    text = _replace_emails("".join(parts))
    text = _IPV4.sub(_address, _IPV6.sub(_address, text))
    text = _PATH.sub(_MARKERS["path"], text)
    text = _NUMBER.sub(_MARKERS["n"], text)
    return " ".join(text.translate(_EXPAND_MARKERS).split())[:200]


def _slow_request_template(message: str) -> str | None:
    timestamp, marker, payload = message.partition(_SLOW_REQUEST_LOG)
    if not marker or not _TIMESTAMP.fullmatch(timestamp):
        return None
    fields = payload.split(maxsplit=len(_SLOW_REQUEST_FIELDS))
    if len(fields) != len(_SLOW_REQUEST_FIELDS) or not all(
        field.startswith(key) for field, key in zip(fields, _SLOW_REQUEST_FIELDS, strict=True)
    ):
        # Older records without planned waits could log a raw request path.
        return None
    # This producer's path field comes from the matched route, not the URL.
    route = fields[1].removeprefix("path=")
    status = fields[2].removeprefix("status=")
    if not (route == "unmatched" or _ROUTE_TEMPLATE.fullmatch(route)) or not _HTTP_STATUS.fullmatch(status):
        return "slow_api_request <invalid-fields>"
    return f"slow_api_request route={route} status={status[0]}xx"


def signature(source: str, family: str, severity: str, template: str) -> str:
    return hashlib.sha256(f"{_VERSION}|{source}|{family}|{severity}|{template}".encode()).hexdigest()[:12]


def _safe_text(text: str) -> tuple[str, bool]:
    redacted = redact_text(text) or ""
    if findings := scan_text(redacted):
        return f"<withheld:opsec:{findings[0].kind}>", True
    return redacted, False


def _journal_rows(deadline: float, *args: str) -> Iterator[dict[str, Any]]:
    """Stream journalctl JSON and reject output from a failed or truncated read."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise DigestError("journal: unavailable (timeout)")
    try:
        with TemporaryFile() as diagnostics, subprocess.Popen(
            ["journalctl", "--user", "--no-pager", "--output=json", *args],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=diagnostics,
        ) as process:
            assert process.stdout is not None
            expired = threading.Event()

            def stop() -> None:
                expired.set()
                process.kill()

            timer = threading.Timer(remaining, stop)
            timer.start()
            try:
                for line in process.stdout:
                    if not line.endswith(b"\n"):
                        raise DigestError("journal: unavailable (truncated_json)")
                    row = json_depth.loads(line.decode(), max_depth=8)
                    if not isinstance(row, dict):
                        raise DigestError("journal: unavailable (invalid_entry)")
                    yield row
                exit_code = process.wait()
            finally:
                timer.cancel()
                timer.join()
                if process.poll() is None:
                    process.kill()
            if expired.is_set():
                raise DigestError("journal: unavailable (timeout)")
            if exit_code or diagnostics.tell():
                raise DigestError("journal: unavailable (journalctl_refused)")
    except (OSError, RecursionError, UnicodeError, json.JSONDecodeError):
        raise DigestError("journal: unavailable (journalctl_or_json_error)") from None


def _realtime(row: dict) -> int:
    value = row.get("__REALTIME_TIMESTAMP")
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal() or len(value) > 20:
        raise DigestError("journal: unavailable (invalid_realtime_timestamp)")
    return int(value)


def _journal_edge(deadline: float, *, head: bool) -> int:
    rows = list(_journal_rows(deadline, "--lines=+1" if head else "--lines=1", "--output-fields=PRIORITY"))
    if len(rows) != 1:
        edge = "head" if head else "tail"
        raise DigestError(f"journal: unavailable (no_readable_{edge})")
    return _realtime(rows[0])


def _window(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, datetime.min.time(), UTC)
    return start, start + timedelta(days=1)


def _journal_time(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S.%f UTC")


def _micros(value: datetime) -> int:
    return (value - datetime(1970, 1, 1, tzinfo=UTC)) // _MICROSECOND


def _priority(row: dict) -> int | None:
    value = row.get("PRIORITY")
    if isinstance(value, str) and value in "01234567" and len(value) == 1:
        return int(value)
    return None


def _text(row: dict, key: str) -> str:
    value = row.get(key)
    return value if isinstance(value, str) else ""


def _unit_family(unit: str) -> str:
    unit = redact_text(unit) or ""
    base, dot, suffix = unit.rpartition(".")
    if dot and "@" in base:
        unit = f"{base.partition('@')[0]}@.{suffix}"
    elif dot:
        unit = f"{_UNIT_ID.sub('<id>', base)}.{suffix}"
    return _safe_text(unit)[0]


class Digest:
    def __init__(self, records: list[dict]) -> None:
        self.task_ids = {_text(record, "task_id") for record in records} - {""}
        self.agent_names = {_text(record, "agent") for record in records} - {""}
        self.kinds: Counter[tuple[str, tuple[str, ...], str, str]] = Counter()
        self.journal: dict[tuple[str, bool, bool], Counter[str]] = {}
        self.workers: dict[tuple[str, str], Counter[str]] = {}
        self.withheld = 0

    def add(self, source: str, group: tuple[str, ...], severity: str, message: str, *, literal: bool = False,
            count: int = 1) -> None:
        template = message
        if not literal:
            template = normalise(message, self.task_ids, self.agent_names)
        template, withheld = _safe_text(template)
        self.withheld += int(withheld)
        self.kinds[source, group, severity, template] += count

    def collect_journal(self, start: datetime, end: datetime, deadline: float) -> int:
        first, stop = _micros(start), _micros(end)
        if _journal_edge(deadline, head=True) > first:
            raise PartialJournalError("journal: partial (head_after_window_start)")
        if _journal_edge(deadline, head=False) < stop:
            raise PartialJournalError("journal: partial (tail_before_window_end)")

        tagged = set()
        for row in _journal_rows(
            deadline, f"--until={_journal_time(start - _MICROSECOND)}",
            "--output-fields=PRIORITY,_TRANSPORT,_SYSTEMD_USER_UNIT",
            "_TRANSPORT=stdout", *(f"PRIORITY={n}" for n in range(8) if n != 6),
        ):
            if row.get("_TRANSPORT") == "stdout" and _priority(row) not in (None, 6):
                tagged.add(_text(row, "_SYSTEMD_USER_UNIT"))

        units_seen: dict[str, set[str]] = {}
        unit_families: dict[str, str] = {}
        identifiers: dict[str, str] = {}
        uid = str(os.getuid())
        manager = f"user@{uid}.service"
        entries = 0
        for row in _journal_rows(
            deadline, f"--since={_journal_time(start)}", f"--until={_journal_time(end - _MICROSECOND)}",
            f"--output-fields={_DAY_FIELDS}",
        ):
            if not first <= _realtime(row) < stop:
                raise DigestError("journal: unavailable (entry_outside_window)")
            entries += 1
            priority = _priority(row)
            emitter = _text(row, "_SYSTEMD_USER_UNIT")
            if emitter and row.get("_TRANSPORT") == "stdout" and priority not in (None, 6):
                tagged.add(emitter)
            # USER_UNIT and MESSAGE_ID are supplied by the sender. Only the
            # user manager in its reserved scope can attribute other units.
            unit_failed = (
                row.get("MESSAGE_ID") == _UNIT_FAILURE
                and row.get("_TRANSPORT") == "journal"
                and emitter == "init.scope"
                and row.get("_COMM") == "systemd"
                and row.get("_SYSTEMD_UNIT") == manager
                and row.get("_UID") == uid
            )
            unit = (_text(row, "USER_UNIT") if unit_failed else "") or emitter
            # A login scope can contain application processes without a user unit.
            host = row.get("_TRANSPORT") in ("kernel", "audit", "driver") or (
                not emitter and (row.get("_PID") == "1" or _text(row, "_SYSTEMD_UNIT").endswith(".service"))
            )
            if unit:
                if unit not in unit_families:
                    unit_families[unit] = _unit_family(unit)
                family = unit_families[unit]
                units_seen.setdefault(family, set()).add(unit)
            else:
                identifier = _text(row, "SYSLOG_IDENTIFIER") or "unknown"
                if identifier not in identifiers:
                    identifiers[identifier] = _safe_text("ident:" + identifier)[0]
                family = identifiers[identifier]
            key = (family, bool(unit), host)
            counts = self.journal.setdefault(key, Counter())
            if unit_failed:
                severity = "error"
            elif priority is None:
                severity = "unparsed"
            elif priority <= 4:
                severity = "warning" if priority == 4 else "error"
            else:
                continue
            message = "unit-failed" if unit_failed else (_text(row, "MESSAGE") or "<unparsed-message>")
            # Check the mount before redaction makes test and production paths indistinguishable.
            if (
                severity == "warning"
                and row.get("_TRANSPORT") == "kernel"
                and family == "ident:kernel"
                and (match := _OVERLAY_XINO_WARNING.fullmatch(message))
                and PYTEST_NAMESPACE_DIRNAME in Path(os.path.normpath(match[1])).parent.parts
            ):
                continue
            counts[severity] += 1
            template = None
            if not host and severity == "warning" and row.get("_TRANSPORT") == "stdout":
                template = _slow_request_template(message)
            self.add("host" if host else "journal", (family,), severity, template or message,
                     literal=unit_failed or template is not None)

        if _journal_edge(deadline, head=True) > first:
            raise PartialJournalError("journal: partial (head_moved_into_window)")
        if _journal_edge(deadline, head=False) < stop:
            raise PartialJournalError("journal: partial (tail_before_window_end)")
        self.unproven = {family for family, units in units_seen.items() if units - tagged}
        return entries

    def collect_tasks(self, records: list[dict], start: datetime, end: datetime) -> int:
        settled = 0
        for record in records:
            status = _text(record, "status")
            if status in store.ACTIVE:
                continue
            finished = store.parse_utc_timestamp(record.get("finished_at"))
            if status not in store.TERMINAL or finished is None:
                self.add("digest", (), "error", "digest/unreadable-record/invalid-lifecycle", literal=True)
                continue
            if not start <= finished < end:
                continue
            settled += 1
            group = tuple(_safe_text(_text(record, key) or "unknown")[0] for key in ("agent", "model"))
            agent, model = group
            counts = self.workers.setdefault((agent, model), Counter())
            if status != "done":
                reason = _text(record, "error").partition(":")[0]
                reason = reason if _REASON.fullmatch(reason) else "untyped"
                counts["error"] += 1
                self.add("task", group, "error", f"task/{status}/{reason}", literal=True)
            failures = record.get("mcp_failures", [])
            for failure in failures if isinstance(failures, list) else [None]:
                server, phase, number = (
                    failure.get(key) if isinstance(failure, dict) else None for key in ("server", "phase", "count")
                )
                if not (isinstance(server, str) and server and isinstance(phase, str) and _MCP_PHASE.fullmatch(phase)
                        and type(number) is int and number > 0):
                    counts["error"] += 1
                    self.add("digest", group, "error", "digest/unreadable-record/invalid-mcp-failure", literal=True)
                    continue
                severity = "warning" if status == "done" else "error"
                counts[severity] += number
                # The server name is the group, so each MCP server's failures get one owner and one count.
                self.add("mcp", (_safe_text(server)[0],), severity, f"mcp/{phase}", literal=True, count=number)
            try:
                for _ in provider_error_events(record):
                    severity = "warning" if status == "done" else "error"
                    counts[severity] += 1
                    self.add("provider", group, severity, "provider-error", literal=True)
            except (OSError, ValueError):
                counts["error"] += 1
                self.add("digest", group, "error", "digest/unreadable-log/io-or-path", literal=True)
        return settled

    def report(self, day: date, journal_entries: int, tasks_settled: int | None) -> dict[str, Any]:
        kinds = []
        totals: Counter[str] = Counter()
        for (source, group, severity, template), count in sorted(self.kinds.items()):
            family = "/".join(group)
            kinds.append(dict(source=source, group=list(group), severity=severity, template=template, count=count,
                              sig=signature(source, family, severity, template)))
            totals[severity] += count
        units = []
        for (family, is_unit, host), counts in sorted(self.journal.items()):
            item: dict[str, Any] = {"family": family}
            if host:
                item["host"] = True
            unproven = is_unit and family in self.unproven
            if is_unit:
                item["coverage"] = "severity unproven" if unproven else "tagged"
            for severity in _SEVERITIES:
                if not unproven or counts[severity]:
                    item[severity] = counts[severity]
            units.append(item)
        return {
            "schema": f"error-digest.{_VERSION}",
            "day": day.isoformat(),
            "journal": {"entries": journal_entries, "units": units},
            "tasks": {"status": "unavailable"} if tasks_settled is None else {
                "status": "available",
                "settled": tasks_settled,
                "workers": [
                    dict(agent=agent, model=model, **{severity: counts[severity] for severity in ("error", "warning")})
                    for (agent, model), counts in sorted(self.workers.items())
                ],
            },
            "totals": {severity: totals[severity] for severity in _SEVERITIES},
            "withheld": self.withheld,
            "kinds": kinds,
        }


def build_report(day: date, *, deadline: float | None = None) -> dict[str, Any]:
    start, end = _window(day)
    task_store_error = None
    digest = Digest([])

    def relevant_index(row: Any) -> bool:
        if row.task_id:
            digest.task_ids.add(row.task_id)
        if row.agent:
            digest.agent_names.add(row.agent)
        finished = store.parse_utc_timestamp(row.finished_at or None)
        return row.status not in store.TERMINAL or finished is None or start <= finished < end

    def relevant(record: dict) -> bool:
        # Even old identities redact today's journal. Preserve malformed lifecycles for the error count.
        if task_id := _text(record, "task_id"):
            digest.task_ids.add(task_id)
        if agent := _text(record, "agent"):
            digest.agent_names.add(agent)
        status = _text(record, "status")
        if status in store.ACTIVE:
            return False
        finished = store.parse_utc_timestamp(record.get("finished_at"))
        return status not in store.TERMINAL or finished is None or start <= finished < end

    try:
        records = store.list_tasks(strict=True, match_record=relevant, match_index=relevant_index)
    except (OSError, ValueError) as exc:
        digest = Digest([])  # discard partial identities too
        records = []
        task_store_error = type(exc).__name__
    if task_store_error:
        digest.add("digest", (), "error", f"digest/task-store-unreadable/{task_store_error}", literal=True)
    if deadline is None:
        deadline = time.monotonic() + _JOURNAL_TIMEOUT_S
    journal_entries = digest.collect_journal(start, end, deadline)
    tasks_settled = None if task_store_error else digest.collect_tasks(records, start, end)
    return {**digest.report(day, journal_entries, tasks_settled),
            "window": {"start": start.isoformat(), "end_exclusive": end.isoformat()}}


def _report_path(directory: Path, day: date) -> Path:
    return directory / f"{_REPORT_PREFIX}{day.isoformat()}.json"


def persisted_payload(day: date, directory: Path, *, deadline: float | None = None) -> bytes:
    path = _report_path(directory, day)
    require_not_direct_task_store_path(path, label="error digest")
    try:
        return path.read_bytes()
    except FileNotFoundError:
        pass
    payload = _json_bytes(build_report(day, deadline=deadline))
    if scan_text(payload.decode()):
        raise DigestError("report: refused (opsec_scan)")
    directory.mkdir(parents=True, exist_ok=True)
    _write_state(path, payload, replace=False)
    return path.read_bytes()


def _json_bytes(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, indent=2).encode() + b"\n"


def _write_state(path: Path, payload: bytes, *, replace: bool) -> None:
    require_not_direct_task_store_path(path, label="error digest")
    descriptor, temporary_path = mkstemp(dir=path.parent, prefix=".error-digest-")
    try:
        with os.fdopen(descriptor, "wb") as temporary:
            temporary.write(payload)
            temporary.flush()
            os.fsync(temporary.fileno())
        if replace:
            os.replace(temporary_path, path)
        else:
            with suppress(FileExistsError):
                os.link(temporary_path, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary_path)


def _date_text(value: object) -> bool:
    return isinstance(value, str) and date.fromisoformat(value).isoformat() == value


def _utf8_text(value: object, *, required: bool = False) -> bool:
    """A string that encodes as UTF-8; a JSON string can hold a lone surrogate."""
    if not isinstance(value, str) or (required and not value):
        return False
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return True


def _valid_sender(value: object) -> bool:
    """A sender Fleet may record as is: it passes the egress check unchanged."""
    return (
        isinstance(value, str) and _utf8_text(value, required=True) and value == value.strip()
        and not any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
        and redact_text(value) == value and not scan_text(value)
    )


def _ledger_row(row: object, *, proposed: bool) -> bool:
    """A kind row exactly as the publisher writes it, pending (``proposed=False``) or recorded."""
    return (
        isinstance(row, dict) and set(row) == (_LEDGER_FIELDS if proposed else _KIND_FIELDS)
        and _date_text(row["first_seen"]) and _utf8_text(row["template"]) and _utf8_text(row["source"])
        and row["severity"] in _SEVERITIES
        and (not proposed or (
            _date_text(row["proposal_day"]) and store.parse_utc_timestamp(row["proposed_at"]) is not None
        ))
    )


def _load_ledger(path: Path) -> dict[str, Any]:
    """An absent ledger is empty. An invalid ledger blocks proposals."""
    try:
        records = json_depth.loads(path.read_text(), max_depth=3)
        if not isinstance(records, dict):
            raise ValueError
        for sig, row in records.items():
            if not _SIGNATURE.fullmatch(sig) or not _ledger_row(row, proposed=True):
                raise ValueError
    except FileNotFoundError:
        return {}
    except (KeyError, TypeError, ValueError, RecursionError):
        raise DigestError("ledger: unavailable (invalid_state)") from None
    return records


def _pending_kind(kind: object, day: str) -> bool:
    """A candidate kind exactly as the publisher collects it for ``day``."""
    return (
        isinstance(kind, dict) and set(kind) == _PENDING_KIND_FIELDS
        and isinstance(kind["sig"], str) and _SIGNATURE.fullmatch(kind["sig"]) is not None
        and type(kind["count"]) is int and kind["count"] >= 1
        and isinstance(kind["group"], list) and all(_utf8_text(part) for part in kind["group"])
        and _ledger_row({field: kind[field] for field in _KIND_FIELDS}, proposed=False)
        and kind["first_seen"] <= day
    )


def _load_publish_state(path: Path) -> dict[str, Any]:
    """The pending proposal, kept until Fleet returns its receipt and the ledger records it.

    The attempt stores the collected kinds only; its body, kind rows and Fleet key
    are derived from them on every send, so they cannot disagree.
    """
    try:
        state = json_depth.loads(path.read_text(), max_depth=5)
        if not isinstance(state, dict) or set(state) != {"attempt"}:
            raise ValueError
        if state["attempt"] is not None and not _valid_attempt(state["attempt"]):
            raise ValueError
    except FileNotFoundError:
        return {"attempt": None}
    except (KeyError, TypeError, ValueError, RecursionError):
        raise DigestError("publish state: unavailable (invalid_state)") from None
    return state


def _valid_attempt(attempt: object) -> bool:
    """A pending attempt the loader accepts; the writer checks the same rules before persisting."""
    try:
        if not isinstance(attempt, dict) or set(attempt) != {"day", "sender", "max_new", "kinds"}:
            return False
        day, kinds = attempt["day"], attempt["kinds"]
        return (
            _date_text(day) and date.min < date.fromisoformat(day) < datetime.now(UTC).date()
            and _valid_sender(attempt["sender"])
            and type(attempt["max_new"]) is int and attempt["max_new"] >= 1
            and isinstance(kinds, list) and bool(kinds)
            and all(_pending_kind(kind, day) for kind in kinds)
            and len({kind["sig"] for kind in kinds}) == len(kinds)
        )
    except (KeyError, TypeError, ValueError):
        return False


def _proposal_key(day: str, sender: str, body: str) -> str:
    """The one Fleet key for this proposal.

    It is bound to the day, sender and body, so it never names another payload:
    not a key the v1 digest spent, nor a key another report directory used.
    """
    digest = hashlib.sha256(f"{sender}\n{body}".encode()).hexdigest()
    return f"error-digest:v2:{day}:{digest}"


def _deliver(state: dict, state_path: Path, ledger: dict, ledger_path: Path, deadline: float) -> DigestError | None:
    """Send the pending proposal, record its kinds, then clear it.

    A resend derives the same body and key. When an earlier send committed,
    Fleet returns that receipt and creates no second message.
    """
    attempt = state["attempt"]
    day = attempt["day"]
    try:
        body, proposed = _prepare_proposal(date.fromisoformat(day), attempt["kinds"], attempt["max_new"])
        _publish_proposal(body, attempt["sender"], _proposal_key(day, attempt["sender"], body),
                          deadline - _EGRESS_TIMEOUT_S)
    except DigestError as exc:
        return exc
    proposed_at = datetime.now(UTC).isoformat()
    for sig, row in proposed.items():
        ledger[sig] = {**row, "proposed_at": proposed_at, "proposal_day": day}
    _write_state(ledger_path, _json_bytes(ledger), replace=True)
    state["attempt"] = None
    _write_state(state_path, _json_bytes(state), replace=True)
    return None


def _recorded(ledger: dict, attempt: dict) -> bool:
    """The ledger already holds every kind row this attempt proposes, for its day."""
    rows = _kind_rows(_listed_kinds(attempt["kinds"], attempt["max_new"]))
    return all(
        (entry := ledger.get(sig)) is not None and entry["proposal_day"] == attempt["day"]
        and {field: entry[field] for field in _KIND_FIELDS} == row
        for sig, row in rows.items()
    )


def _pending_note(state: dict) -> str:
    if not (attempt := state.get("attempt")):
        return ""
    count = len(_listed_kinds(attempt["kinds"], attempt["max_new"]))
    return (
        f"Fleet proposal for {attempt['day']} ({count} kinds) not confirmed. "
        "The next run resends it under the same key."
    )


def _safe_output(text: str) -> str:
    clean = redact_text(text) or ""
    if scan_text(clean):
        raise DigestError("egress: refused (opsec_scan)")
    return clean


def _command(setting: str) -> str:
    value = os.environ.get(setting, "")
    if (
        value and value.strip() == value
        and not any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
        and (resolved := shutil.which(value))
    ):
        return resolved
    raise DigestError(f"egress: unavailable ({setting}_missing_or_invalid)")


def _send(command: list[str], target: str, deadline: float, *, read: bool = False, **kwargs: Any) -> bytes:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise DigestError(f"{target}: unavailable (timeout)")
    try:
        # Only the configured executables receive fixed argv and scanned data.
        result = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            command, stdout=subprocess.PIPE if read else subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
            timeout=min(_EGRESS_TIMEOUT_S, remaining), **kwargs,
        )
        return result.stdout or b""
    except subprocess.TimeoutExpired:
        raise DigestError(f"{target}: unavailable (timeout)") from None
    except (OSError, ValueError, subprocess.CalledProcessError):
        reason = "read_refused" if read else "write_refused"
        raise DigestError(f"{target}: unavailable ({reason})") from None


def _journal_published(cli: str, day: date, deadline: float) -> bool:
    """The multipart writer posted part one last, after all continuations succeeded."""
    daily = f"error-digest:{day}"
    completed = re.compile(rf"{daily}:[0-9a-f]{{64}}:part:1")
    # A completed day's note can only have been posted after its UTC window.
    since = _window(day)[1].isoformat()
    offset = 0
    limit = 100  # not-a-parameter: maximum page size accepted by journal list
    while True:
        payload = _send(
            [cli, "journal", "list", "--json", "--project", "fleet", "--type", "note",
             "--since", since, "--limit", str(limit), "--offset", str(offset)],
            "journal lookup", deadline, read=True, stdin=subprocess.DEVNULL,
        )
        try:
            page = json_depth.loads(payload, max_depth=8)  # not-a-parameter: parser bound for journal.v1
            entries, total = page["entries"], page["total"]
            if (page["schema"] != "journal.v1" or type(total) is not int or not isinstance(entries, list)
                    or len(entries) != min(limit, total - offset)):
                raise ValueError
            for entry in entries:
                key = entry["source_key"]
                if key is not None and (key == daily or completed.fullmatch(key)):
                    return True
            offset += len(entries)
            if offset == total:
                return False
        except (KeyError, TypeError, ValueError, RecursionError):
            raise DigestError("journal lookup: unavailable (invalid_page)") from None


def _post_journal(
    cli: str, day: date, headline: str, body: str, sender: str, deadline: float,
) -> None:
    headline, body = map(_safe_output, (headline, body))
    _send(
        [cli, "journal", "add", "--project", "fleet", "--type", "note",
         "--headline", headline[:_JOURNAL_HEADLINE_LIMIT],
         f"--body={body[:_JOURNAL_BODY_LIMIT]}", "--source-key", f"error-digest:{day}"],
        "journal write", deadline, env=dict(os.environ, LU_INBOX_WORKER=sender), stdin=subprocess.DEVNULL,
    )


def _cell(value: str, *, protect: bool = False) -> str:
    value = " ".join(value.replace("\0", " ").split()).replace("|", r"\|")
    return _safe_text(value)[0] if protect else value


def _rank(kinds: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(kinds, key=lambda kind: (-kind["count"], kind["sig"]))


def _kind_line(kind: dict[str, Any], *, show_source: bool = False, protect: bool = False) -> str:
    group = kind["group"]
    if show_source or not group:
        group = [kind["source"], *group]
    group = _cell(" / ".join(group), protect=protect)
    template = _cell(kind["template"], protect=protect)
    severity = f'[{kind["severity"]}]' if protect else kind["severity"]
    return f'- {kind["sig"]} ({kind["count"]}): {group} {severity} - {template}'


def _window_line(day: date) -> str:
    start, end = _window(day)
    return f"UTC window: {start.isoformat()} through {end.isoformat()} (end exclusive)."


def _journal_summary(
    report: dict, new_kinds: list[dict[str, Any]] | None, banner: str,
) -> tuple[str, str]:
    day = report["day"]
    units = report["journal"]["units"]
    unproven = sum(unit.get("coverage") == "severity unproven" for unit in units)
    kinds = report["kinds"]
    host_kinds = [kind for kind in kinds if kind["source"] == "host"]
    totals = Counter(report["totals"])
    for kind in host_kinds:
        totals[kind["severity"]] -= kind["count"]
    new = f"{len(new_kinds)} new" if new_kinds is not None else "new kind count unknown"
    headline = (
        f'Error digest {day}: {totals["error"]} errors, {totals["warning"]} warnings, '
        f'{len(kinds)} kinds ({new}); {unproven} units unproven'
    )
    summary = [_window_line(date.fromisoformat(day)), f'Withheld by OPSEC scan: {report["withheld"]}.']
    if "window" not in report:
        summary.append("Saved before host classification and journal tail verification.")
    if banner:
        summary.append(banner)
    if report["tasks"]["status"] == "unavailable":
        summary.append("Task counts unavailable.")

    def footer(more: int) -> str:
        if new_kinds is None:
            return "Full report saved with error-digest reports."
        return f"{more} more new kinds; full report saved with error-digest reports."

    summary_text = "\n".join(summary)
    shown_lines: list[str] = []
    ranked = _rank(new_kinds or [])
    for kind in ranked:
        line = _kind_line(kind, show_source=True, protect=True)
        candidate = "\n".join([summary_text, *shown_lines, line, footer(len(ranked) - len(shown_lines) - 1)])
        if len(candidate) > _JOURNAL_BODY_LIMIT:
            continue
        shown_lines.append(line)
        if len(shown_lines) == _TOP_KINDS:
            break
    last_line = footer(len(ranked) - len(shown_lines))
    prefix = "\n".join([summary_text, *shown_lines])[:_JOURNAL_BODY_LIMIT - len(last_line) - 1]
    return headline, f"{prefix}\n{last_line}"


def _read_report(payload: bytes, day: date) -> dict:
    try:
        report = json_depth.loads(payload.decode(), max_depth=8)
        if report["schema"] != f"error-digest.{_VERSION}" or report["day"] != day.isoformat():
            raise ValueError
        if not isinstance(report["kinds"], list):
            raise ValueError
        for kind in report["kinds"]:
            if (
                not _SIGNATURE.fullmatch(kind["sig"]) or kind["severity"] not in _SEVERITIES
                or not isinstance(kind["group"], list) or not all(isinstance(part, str) for part in kind["group"])
                or not isinstance(kind["source"], str) or not isinstance(kind["template"], str)
                or type(kind["count"]) is not int or kind["count"] < 1
            ):
                raise ValueError
    except (KeyError, TypeError, ValueError, RecursionError):
        raise DigestError("report: refused (invalid_state)") from None
    assert isinstance(report, dict)
    return report


def _saved_days(directory: Path, day: date) -> set[date]:
    days = set()
    for path in directory.glob(f"{_REPORT_PREFIX}????-??-??.json"):
        with suppress(ValueError):
            value = date.fromisoformat(path.stem.removeprefix(_REPORT_PREFIX))
            if date.min < value <= day and path == _report_path(directory, value):
                days.add(value)
    return days


def _backfill_start(day: date, saved: set[date], deadline: float) -> date:
    previous = max(saved - {day}, default=None)
    if day in saved and previous is None:
        return day
    if previous == day - timedelta(days=1):
        return previous
    try:
        start = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=_journal_edge(deadline, head=True))
        first_full_day = start.date() + timedelta(days=int(start.time() != datetime.min.time()))
    except OverflowError:
        raise DigestError("journal: unavailable (invalid_realtime_timestamp)") from None
    return min(day, max(first_full_day, previous or first_full_day))


def _collect_for_publish(
    directory: Path, day: date, *, saved: set[date], backfill: bool, ledger: dict, ledger_error: str,
    state: dict, recovered_day: date | None, cli: str, sender: str, deadline: float,
) -> tuple[list[dict[str, Any]], dict, list[dict[str, Any]] | None]:
    # Leave time for the last day's Fleet attempt and journal note.
    report_deadline = deadline - 2 * _EGRESS_TIMEOUT_S
    start = _backfill_start(day, saved, report_deadline) if backfill else day
    due = {start + timedelta(days=offset) for offset in range((day - start).days + 1)}
    if backfill and saved:
        # The last persisted report may have been followed by a failed journal write.
        due.add(max(saved - {day}, default=day))
    if recovered_day is not None and recovered_day in saved:
        due.add(recovered_day)
    candidates: dict[str, dict[str, Any]] = {}
    for current in sorted(saved | due):
        try:
            report = _read_report(persisted_payload(current, directory, deadline=report_deadline), current)
        except PartialJournalError as exc:
            if current in due:
                _post_journal(cli, current, f"Error digest {current}: journal partial",
                              f"{_window_line(current)}\n{exc}", sender, deadline)
            raise
        report_day = current.isoformat()
        new_kinds: dict[str, dict[str, Any]] = {}
        for kind in report["kinds"]:
            raw_kind = kind
            if kind["source"] == "host":
                # The Fleet ledger predates the display split. Keep its original kind identity.
                sig = signature("journal", "/".join(kind["group"]), kind["severity"], kind["template"])
                kind = {**kind, "source": "journal", "sig": sig}
            sig = kind["sig"]
            known = ledger.get(sig)
            if known is None:
                if sig in candidates:
                    candidates[sig]["count"] += kind["count"]
                else:
                    candidates[sig] = {**kind, "first_seen": report_day}
                known = candidates[sig]
            # Fleet may have succeeded before the note failed. Use the same
            # first day in either case, but count only this report's occurrences.
            if known["first_seen"] == report_day:
                if previous := new_kinds.get(sig):
                    new_kinds[sig] = {**kind, "count": previous["count"] + kind["count"]}
                else:
                    new_kinds[sig] = raw_kind
        new_for_journal = None if ledger_error else list(new_kinds.values())
        if current in due and current != day:
            if current in saved and _journal_published(cli, current, deadline):
                continue
            banner = "\n".join(filter(None, (ledger_error, _pending_note(state))))
            headline, body = _journal_summary(report, new_for_journal, banner)
            _post_journal(cli, current, headline, body, sender, deadline)
    # The target is the last day in the collection. Its note includes the
    # outcome of this invocation's Fleet attempt.
    # A capped proposal leaves kinds unrecorded; the saved reports collect them
    # again. Oldest first, so later and busier kinds cannot starve them.
    queue = sorted(_rank(list(candidates.values())), key=lambda kind: kind["first_seen"])
    return queue, report, new_for_journal


def _prepare_proposal(day: date, kinds: list[dict[str, Any]], max_new: int) -> tuple[str, dict[str, Any]]:
    heading = f"Error digest {day}. Suggested issues for {len(kinds)} new kinds."
    groups: dict[str, list[int]] = {}
    if len(kinds) > max_new:
        for kind in kinds:
            group = " / ".join(kind["group"]) or kind["source"]
            counts = groups.setdefault(group, [0, 0])
            counts[0] += 1
            counts[1] += kind["count"]
        heading = f"Error digest {day}. Normaliser miss: {len(kinds)} new kinds. Top {_TOP_KINDS} suggested issues."
        kinds = _listed_kinds(kinds, max_new)

    def render(*, protect: bool) -> str:
        lines = [heading]
        if groups:
            before_counts, after_counts = (" (", ")") if protect else (": ", "")
            lines.append("")
            for group, (distinct, occurrences) in sorted(groups.items()):
                label = _cell(group, protect=protect)
                counts = f"{distinct} new kinds, {occurrences} occurrences"
                lines.append(f"- {label}{before_counts}{counts}{after_counts}")
            lines.append("")
        lines.extend(_kind_line(kind, protect=protect) for kind in kinds)
        return _safe_output("\n".join(lines))

    try:
        body = render(protect=False)
    except DigestError:
        # A previously sendable proposal must keep its exact body and retry key.
        body = render(protect=True)
    return body, _kind_rows(kinds)


def _listed_kinds(kinds: list[dict[str, Any]], max_new: int) -> list[dict[str, Any]]:
    """The kinds a proposal lists line by line: all of them, or the top ones after an overflow."""
    return kinds[:_TOP_KINDS] if len(kinds) > max_new else kinds


def _kind_rows(kinds: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {kind["sig"]: {field: kind[field] for field in sorted(_KIND_FIELDS)} for kind in kinds}


def _publish_proposal(body: str, sender: str, key: str, deadline: float) -> None:
    command = (
        [_command("LU_ERROR_DIGEST_FLEET_CLI")]
        if "LU_ERROR_DIGEST_FLEET_CLI" in os.environ
        else [sys.executable, "-I", "-m", "lu_machinery.fleet_comms"]
    )
    _send(
        # One word per option value: a stored sender can start with "-".
        [*command, "channel", "publish", "cto", "-", f"--sender={sender}",
         "--recipient", "claude-cto", "--kind", "proposal", "--idempotency-key", key],
        "Fleet publish", deadline, input=body.encode(),
    )


def _publish_run(day: date, directory: Path, sender: str, *, backfill: bool, max_new: int) -> None:
    cli = _command("LU_DRIVER_STATE_CLI")
    deadline = time.monotonic() + _JOURNAL_TIMEOUT_S
    ledger_path = directory / _LEDGER
    state_path = directory / _PUBLISH_STATE
    require_not_direct_task_store_path(ledger_path, label="error digest ledger")
    directory.mkdir(parents=True, exist_ok=True)
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(directory_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DigestError("publish: unavailable (another_digest_running)") from None

        ledger, state, ledger_error = {}, {}, ""
        try:
            ledger = _load_ledger(ledger_path)
            state = _load_publish_state(state_path)
        except DigestError as exc:
            ledger_error = str(exc)
        failure = DigestError(ledger_error) if ledger_error else None
        recovered_day = None
        if attempt := state.get("attempt"):
            recovered_day = date.fromisoformat(attempt["day"])
            if _recorded(ledger, attempt):
                # The ledger replacement is atomic and committed: only the clear is left.
                state["attempt"] = None
                _write_state(state_path, _json_bytes(state), replace=True)
            else:
                failure = _deliver(state, state_path, ledger, ledger_path, deadline)
        saved = _saved_days(directory, day)
        kinds, report, new_for_journal = _collect_for_publish(
            directory, day, saved=saved, backfill=backfill, ledger=ledger, ledger_error=ledger_error,
            state=state, recovered_day=recovered_day, cli=cli, sender=sender, deadline=deadline,
        )
        if not failure and kinds and not any(row["proposal_day"] == day.isoformat() for row in ledger.values()):
            # A saved report kind can carry extra fields or text the loader refuses;
            # store only the pending fields, and nothing the next run would reject.
            attempt = {
                "day": day.isoformat(), "sender": sender, "max_new": max_new,
                "kinds": [{field: kind.get(field) for field in sorted(_PENDING_KIND_FIELDS)} for kind in kinds],
            }
            if not _valid_attempt(attempt):
                failure = DigestError("publish state: refused (invalid_attempt)")
            else:
                try:
                    _prepare_proposal(day, attempt["kinds"], max_new)
                except DigestError as exc:
                    failure = exc
                else:
                    state["attempt"] = attempt
                    _write_state(state_path, _json_bytes(state), replace=True)
                    failure = _deliver(state, state_path, ledger, ledger_path, deadline)
        banner = "\n".join(filter(None, (str(failure) if failure else "", _pending_note(state))))
        if day not in saved or not _journal_published(cli, day, deadline):
            headline, body = _journal_summary(report, new_for_journal, banner)
            _post_journal(cli, day, headline, body, sender, deadline)
        if failure:
            raise failure
    finally:
        os.close(directory_fd)


def main(argv: list[str] | None = None) -> int:
    today = datetime.now(UTC).date()
    parser = argparse.ArgumentParser(
        description="Persist redacted journal and dispatcher counts for a completed UTC day.\n"
                    "Use --publish from the daily service to write journal notes and propose new kinds.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Examples:\n"
               "  .venv/bin/python -m lu_machinery.ops.error_digest\n"
               "  .venv/bin/python -m lu_machinery.ops.error_digest --publish --sender devops\n"
               "Outputs: error-digest-<UTC day>.json in the report directory. Publication uses "
               "LU_DRIVER_STATE_CLI, sends at most one Fleet proposal and updates the ledger after delivery.\n"
               "ERROR_DIGEST_MAX_NEW sets the overflow threshold (default: 20). "
               "LU_ERROR_DIGEST_FLEET_CLI can select an alternate Fleet CLI executable.\n"
               "Exit codes: 0 = report ready, 1 = preparation or publication failed, 2 = invalid usage.\n"
               "Related: lu_machinery.orchestration.issue_quality_report.",
    )
    parser.add_argument("--day", type=date.fromisoformat,
                        help="UTC day, e.g. 2025-02-01 (default: yesterday, with backfill when publishing)")
    parser.add_argument("--report-dir", type=Path,
                        help="directory path, for example ./reports (default: configured state reports)")
    parser.add_argument("--publish", action="store_true",
                        help="post digest notes and propose new kinds (default: persist only)")
    parser.add_argument("--sender", default="devops",
                        help="journal author and Fleet sender seat (default: devops)")
    args = parser.parse_args(argv)
    day = args.day or today - timedelta(days=1)
    if not _valid_sender(args.sender):
        parser.error("--sender must be a name without surrounding spaces, control characters or flagged text")
    if not date.min < day < today:
        parser.error("--day must be a completed, representable UTC day")
    try:
        directory = args.report_dir or state_paths.reports_dir()
        if args.publish:
            try:
                max_new = int(os.environ.get("ERROR_DIGEST_MAX_NEW", "20"))
                if max_new < 1:
                    raise ValueError
            except ValueError:
                raise DigestError("publish: refused (invalid_ERROR_DIGEST_MAX_NEW)") from None
            _publish_run(day, directory, args.sender, backfill=args.day is None, max_new=max_new)
        else:
            persisted_payload(day, directory)
    except DigestError as exc:
        print(f"error digest: {exc}", file=sys.stderr)
        return 1
    except (KeyError, OSError, TypeError, ValueError):
        print("error digest: report unavailable (state_or_io_error)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Bounded readers of the ``telemetry-event.v2`` log.

Two surfaces with different trust:

* :func:`public_snapshot` reads only ``events/public/`` and confirmed-public model-stats rows; it feeds the
  shared, unauthenticated ``/metrics`` scrape. It re-validates every line and re-classifies every record, so a
  private, unclassified, malformed or legacy v1 record never contributes.
* :func:`events`, :func:`settlements` and :func:`trace` read either scope. No route serves them directly: the
  caller-scoped ``telemetry.query`` (plan Slice 4) reads the private scope only for a trusted caller.

Every read is bounded: only date-named regular segment files of the retained window, at most the scope cap in
bytes, and at most ``record_bytes`` per line. Settlement events are keyed by ``(task_id, run_nonce)`` and
deduplicated at read time (the store re-emits on every terminal write); the last line for a key wins.
The serving readers decode each segment once per process and read only the appended bytes of a growing one
(:class:`_SegmentCache`); re-classification still runs on every read.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any, BinaryIO

from lu_machinery.common import json_depth
from lu_machinery.telemetry import emit

if TYPE_CHECKING:
    from lu_machinery.orchestration.fleet_repos import FleetRepo

_log = logging.getLogger(__name__)
_EVENT_MAX_DEPTH = 3
_ROW_MAX_DEPTH = 32
_MAX_ROW_BYTES = 64 * 1024
_TAIL_CHUNK = 64 * 1024


def event_host_id(event: Mapping[str, Any]) -> str:
    """Return the stored server from a validated event, or unknown for a legacy row."""
    host_id = event.get("host_id")
    return host_id if isinstance(host_id, str) else emit.UNKNOWN_HOST_ID


def _decode(line: bytes, limits: emit.EventLogLimits) -> dict[str, Any] | None:
    if len(line) > limits.record_bytes or not line.endswith(b"\n"):
        return None
    try:
        event = json_depth.loads(line.decode("ascii"), max_depth=_EVENT_MAX_DEPTH,
                                 object_pairs_hook=emit.unique_members)
        valid = emit.validate_event(event) is None
    except (UnicodeDecodeError, ValueError, RecursionError, OverflowError):  # 1e400-sized ints overflow float checks
        return None
    return event if valid else None


def _segment_lines(stream: BinaryIO, limits: emit.EventLogLimits, start: int = 0) -> Iterator[tuple[bytes | None, int]]:
    """``(line, offset after it)`` per newline-terminated line from ``start``, a line boundary of the segment.

    Never reads past the segment cap. A line longer than one record comes back as ``None`` once its newline is
    read; a torn tail (no newline yet) or a cut at the cap is never yielded, so its offset is never consumed.
    """
    stream.seek(start)
    offset, budget = start, limits.segment_bytes - start
    while budget > 0:
        line = stream.readline(min(limits.record_bytes + 1, budget))
        if not line:
            return
        budget -= len(line)
        offset += len(line)
        if not line.endswith(b"\n"):  # longer than a record, or a torn tail: skip to the next newline
            while line and not line.endswith(b"\n") and budget > 0:
                line = stream.readline(min(limits.record_bytes + 1, budget))
                budget -= len(line)
                offset += len(line)
            if line.endswith(b"\n"):
                yield None, offset
            continue
        yield line, offset


def _scope_lines(path: Path, limits: emit.EventLogLimits) -> Iterator[bytes]:
    """Lines of one segment, never more than the segment cap and never a line longer than one record."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            return
        yield from (line for line, _offset in _segment_lines(stream, limits) if line is not None)


@dataclass(frozen=True)
class _Decoded:
    """One segment's valid events of its own scope, as read up to ``offset`` (a line boundary)."""

    identity: tuple[int, int, int, int]  # device, inode, size and modification time when read
    limits: emit.EventLogLimits
    offset: int
    tail: bytes  # the bytes just before ``offset``: an append keeps them, a replaced file almost never does
    events: tuple[dict[str, Any], ...]


class _SegmentCache:
    """Decoded events per segment file, shared by every caller of this process.

    A segment is decoded once. An unchanged file (same device, inode, size and modification time) is served from
    memory; a grown one (the active segment: the writer only appends) is read from where the last read stopped.
    Anything else (a cut or replaced file, other limits) is read again from the start. The entries hold only
    what :func:`_decode` accepts and what the segment's own scope stored, so caller scope and re-classification
    are applied after the cache, never inside it. Callers must not mutate the returned events.
    """

    _TAIL_BYTES = 256

    def __init__(self) -> None:
        self._lock = Lock()
        self._entries: dict[tuple[Path, str], _Decoded] = {}

    def events(self, path: Path, scope: str, limits: emit.EventLogLimits) -> tuple[dict[str, Any], ...]:
        with self._lock:
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            except OSError:
                self._entries.pop((path, scope), None)
                return ()
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    self._entries.pop((path, scope), None)
                    return ()
                identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                saved = self._entries.get((path, scope))
                if saved is not None and not self._extends(saved, identity, limits, fd):
                    saved = None
                if saved is not None and saved.identity == identity:
                    return saved.events
                offset, found = (0, []) if saved is None else (saved.offset, list(saved.events))
                for line, end in _segment_lines(stream, limits, offset):
                    if line is not None and (event := _decode(line, limits)) is not None and \
                            event["visibility"] == scope:
                        found.append(event)
                    offset = end
                kept = min(offset, self._TAIL_BYTES)
                decoded = _Decoded(identity, limits, offset, os.pread(fd, kept, offset - kept), tuple(found))
                self._entries[(path, scope)] = decoded
                return decoded.events

    @staticmethod
    def _extends(saved: _Decoded, identity: tuple[int, int, int, int], limits: emit.EventLogLimits, fd: int) -> bool:
        """Whether the open file is the one ``saved`` was read from, with everything read still in place.

        A file cut below the bytes already read returns a short tail, so it never matches.
        """
        # A same-size rewrite (changed mtime) or truncation can preserve the
        # cached tail while replacing earlier lines. Only growth is an append.
        if (saved.limits != limits or saved.identity[:2] != identity[:2]
                or (saved.identity != identity and identity[2] <= saved.identity[2])):
            return False
        return os.pread(fd, len(saved.tail), saved.offset - len(saved.tail)) == saved.tail

    def retain(self, scope_dir: Path, scope: str, paths: Iterable[Path]) -> None:
        """Forget the scope directory's segments that left the retained window (aged out or over the cap)."""
        keep = set(paths)
        with self._lock:
            for key in [key for key in self._entries
                        if key[1] == scope and key[0].parent == scope_dir and key[0] not in keep]:
                del self._entries[key]


_SEGMENTS = _SegmentCache()


def _window(scope_dir: Path, limits: emit.EventLogLimits, today: datetime | None) -> list[tuple[str, Path, int]]:
    """The retained segments, oldest first, newest ``age_days`` and at most the scope cap of bytes."""
    day = (today or emit._utcnow()).astimezone(UTC)
    oldest = f"{day - timedelta(days=limits.age_days - 1):%Y-%m-%d}"
    kept = [item for item in emit.segments(scope_dir) if oldest <= item[0] <= f"{day:%Y-%m-%d}"]
    total, window = 0, []
    for item in reversed(kept):
        total += item[2]
        if total > limits.scope_bytes:
            break
        window.append(item)
    # Footprint and freshness readers may be the only readers after rollover.
    # Prune on every complete inventory, including an empty directory.
    _SEGMENTS.retain(scope_dir, scope_dir.name, (path for _day, path, _size in window))
    return window[::-1]


def complete_from(batch_state: Path, scopes: Iterable[str], *, limits: emit.EventLogLimits | None = None,
                  today: datetime | None = None) -> str | None:
    """The first UTC day (``YYYY-MM-DD``) from which every one of ``scopes`` that holds a segment is whole, else None.

    Age and the byte cap both remove a scope's oldest segments first, and an earlier day without one may be removed
    or quiet: nobody can tell. A later day without one was quiet.
    """
    limits = limits or emit.DEFAULT_LIMITS
    windows = (_window(emit.checked_scope_dir(Path(batch_state), scope), limits, today) for scope in scopes)
    return max((window[0][0] for window in windows if window), default=None)


def _events(batch_state: Path, scope: str, limits: emit.EventLogLimits, today: datetime | None,
            repos: Mapping[str, Any] | None, *, reclassify: bool = True) -> Iterator[dict[str, Any]]:
    scope_dir = emit.checked_scope_dir(batch_state, scope)
    window = _window(scope_dir, limits, today)
    for _day, path, _size in window:
        for event in _SEGMENTS.events(path, scope, limits):
            if reclassify and scope == emit.PUBLIC and emit.record_visibility(event, repos) != emit.PUBLIC:
                continue  # classified public when written, not now: fail closed
            yield event


def events(batch_state: Path, scope: str, *, limits: emit.EventLogLimits | None = None,
           today: datetime | None = None, repos: Mapping[str, Any] | None = None,
           trusted: bool = False) -> Iterator[dict[str, Any]]:
    """Every valid v2 event of one scope's retained window, oldest segment first, undeduplicated.

    For an untrusted reader public-scope events are re-classified against ``repos`` (the fleet registry by default;
    an unreadable one classifies nothing public), so a record that is no longer confirmed public never comes back.
    A trusted reader (``trusted=True``, which may read every scope anyway) keeps them all. Callers outside this
    package reach the private scope only through ``telemetry.query`` with trusted caller authorization.
    """
    limits = limits or emit.DEFAULT_LIMITS
    if repos is None and scope == emit.PUBLIC and not trusted:
        repos = _repos_or_empty()
    yield from _events(Path(batch_state), scope, limits, today, repos, reclassify=not trusted)


def settlements(batch_state: Path, scope: str, *, limits: emit.EventLogLimits | None = None,
                today: datetime | None = None, repos: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """One settlement event per ``(task_id, run_nonce)`` of one scope, in first-seen order; last line wins.

    Internal-only for the private scope (plan Slice 4 owns caller authorization).
    """
    limits = limits or emit.DEFAULT_LIMITS
    if repos is None and scope == emit.PUBLIC:
        repos = _repos_or_empty()
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for event in _events(Path(batch_state), scope, limits, today, repos):
        if event["event_type"] == emit.SETTLEMENT_EVENT:
            by_key[(event["task_id"], event["run_nonce"])] = event
    return list(by_key.values())


def event_keys(batch_state: Path, scope: str, event_type: str, names: tuple[str, ...], *,
               prs: frozenset[int] | None = None,
               limits: emit.EventLogLimits | None = None,
               today: datetime | None = None) -> set[tuple[tuple[str, object], ...]]:
    """``emit.event_key`` of every retained valid ``event_type`` line one scope holds (the write-once check).

    Unlike the serving readers it does not re-classify public lines against the registry: a line written once
    counts as written whatever the registry says now, so an unreadable registry never lets a key be written twice.

    Decoding is the cost, so a line that cannot hold ``event_type`` is skipped first: JSON spells the name either as
    the quoted literal or with an escape, which needs a backslash. When a caller only needs some PRs,
    a valid PR is a positive integer. Check all candidate spellings and always decode escaped lines.
    """
    limits = limits or emit.DEFAULT_LIMITS
    scope_dir = emit.checked_scope_dir(Path(batch_state), scope)
    literal = json.dumps(event_type).encode("ascii")
    numbers = {str(pr).encode("ascii") for pr in prs} if prs is not None else None

    def candidate(line: bytes) -> bool:
        if b"\\" in line:
            return True
        if literal not in line:
            return False
        return numbers is None or not numbers.isdisjoint(re.findall(rb'"pr"\s*:\s*([0-9]+)', line))

    return {emit.event_key(event, names) for _day, path, _size in _window(scope_dir, limits, today)
            for line in _scope_lines(path, limits)
            if candidate(line) and (event := _decode(line, limits)) is not None and event["visibility"] == scope
            and event["event_type"] == event_type and (prs is None or event.get("pr") in prs)}


def trace(batch_state: Path, task_id: str, *, limits: emit.EventLogLimits | None = None,
          today: datetime | None = None, repos: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """Internal-only: every deduplicated settlement of ``task_id`` across both scopes, oldest event first."""
    found = [
        event
        for scope in emit.SCOPES
        for event in settlements(batch_state, scope, limits=limits, today=today, repos=repos)
        if event["task_id"] == task_id
    ]
    return sorted(found, key=lambda event: event["ts"])


_CONFIRMED: ContextVar[frozenset[tuple[str, str]] | None] = ContextVar("confirmed_public", default=None)


@contextmanager
def public_visibility(confirmed: frozenset[tuple[str, str]]) -> Iterator[None]:
    """Restrict one Monitor render to the active slugs in its GitHub proof."""
    token = _CONFIRMED.set(confirmed)
    try:
        yield
    finally:
        _CONFIRMED.reset(token)


def confirmed_public_pairs() -> frozenset[tuple[str, str]] | None:
    """None means no scoped render. An empty set authorizes no repository."""
    return _CONFIRMED.get()


def scoped_repos(repos: Mapping[str, FleetRepo]) -> dict[str, FleetRepo]:
    """Narrow a fleet catalog to the exact active repository identities of this render."""
    confirmed = confirmed_public_pairs()
    if confirmed is None:
        return dict(repos)
    return {
        key: replace(repo, github=slug, alternate_github=None)
        for key, slug in confirmed
        if (repo := repos.get(key)) is not None and slug in {s.lower() for s in repo.slugs}
    }


def _repos_or_empty() -> Mapping[str, Any]:
    try:
        return scoped_repos(emit.load_fleet_repos())
    except Exception:
        return {}  # an unreadable registry classifies nothing as public


@dataclass(frozen=True)
class PublicTelemetry:
    """The public-scope numbers the shared scrape may show. ``None`` means unknown, never zero."""

    events_last_ts: float | None
    independent_settlement_last_ts: float | None
    footprint_bytes: int
    emit_errors_total: int | None
    dropped_events_total: Mapping[str, int] | None = field(default=None)


def _epoch(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    offset = parsed.utcoffset()
    if offset is None or offset.total_seconds() != 0:
        return None
    return parsed.timestamp()


def _last_public_event_ts(batch_state: Path, limits: emit.EventLogLimits, today: datetime | None,
                          repos: Mapping[str, Any]) -> float | None:
    """The newest valid public event's time, reading the retained segments backwards in bounded chunks."""
    scope_dir = emit.checked_scope_dir(batch_state, emit.PUBLIC)
    for _day, path, size in reversed(_window(scope_dir, limits, today)):
        for line in _reversed_lines(path, size, limits):
            event = _decode(line, limits)
            if event is not None and event["visibility"] == emit.PUBLIC and \
                    emit.record_visibility(event, repos) == emit.PUBLIC:
                return _epoch(event["ts"])
    return None


def _reversed_lines(path: Path, size: int, limits: emit.EventLogLimits) -> Iterator[bytes]:
    """Newline-terminated lines of a segment, last first, from its newest ``segment_bytes`` at most.

    Bytes after the last newline (a torn append) and lines longer than one record are skipped, never joined.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return
        end = min(size, info.st_size)
        lower = max(0, end - limits.segment_bytes)
        pos, buf, discarding = end, b"", True
        while pos > lower:
            start = max(lower, pos - _TAIL_CHUNK)
            buf = os.pread(fd, pos - start, start) + buf
            pos = start
            if discarding:
                cut = buf.rfind(b"\n")
                if cut < 0:
                    buf = b"" if len(buf) > limits.record_bytes else buf
                    continue
                buf, discarding = buf[: cut + 1], False
            while (cut := buf.rfind(b"\n", 0, len(buf) - 1)) >= 0:
                yield buf[cut + 1:]
                buf = buf[: cut + 1]
            if len(buf) > limits.record_bytes:
                buf, discarding = b"", True  # over-long: resume at the end of the line before it
        if pos == 0 and buf and not discarding:
            yield buf
    finally:
        os.close(fd)


class _RowsCursor:
    """Incremental scan of ``model-stats/rows.jsonl`` for the newest confirmed-public settlement time.

    Each refresh reads only bytes appended since the last one, so the value depends on public rows alone (a
    private row is parsed, classified private and ignored); a replaced or truncated file or a changed registry
    restarts the scan.
    """

    def __init__(self) -> None:
        self._lock = Lock()
        self._state: dict[str, tuple[tuple[int, int], int, float | None, tuple[Any, ...]]] = {}

    def last_public(self, path: Path, repos: Mapping[str, Any]) -> float | None:
        signature = tuple(sorted((key, repo.authorized_visibility, repo.slugs) for key, repo in repos.items()))
        try:
            rows_dir = path.parent.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISDIR(rows_dir.st_mode):  # a symlinked rows directory is never followed: unknown
            _log.warning("model-stats rows directory is not a plain directory; freshness reference unknown")
            return None
        with self._lock:
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            except FileNotFoundError:
                self._state.pop(str(path), None)
                return None
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    return None
                identity = (info.st_dev, info.st_ino)
                saved = self._state.get(str(path))
                offset, newest = 0, None
                if saved is not None and saved[0] == identity and saved[1] <= info.st_size and saved[3] == signature:
                    offset, newest = saved[1], saved[2]
                with os.fdopen(os.dup(fd), "rb") as stream:
                    stream.seek(offset)
                    while True:
                        line = stream.readline(_MAX_ROW_BYTES + 1)
                        if not line.endswith(b"\n"):
                            if len(line) > _MAX_ROW_BYTES:  # over-long: skip it whole
                                offset += len(line)
                                while line and not line.endswith(b"\n"):
                                    line = stream.readline(_MAX_ROW_BYTES + 1)
                                    offset += len(line)
                                continue
                            break  # end of file, or a row still being written: read it next time
                        offset += len(line)
                        when = _public_row_time(line, repos)
                        if when is not None and (newest is None or when > newest):
                            newest = when
                self._state[str(path)] = (identity, offset, newest, signature)
                return newest
            finally:
                os.close(fd)


def _public_row_time(line: bytes, repos: Mapping[str, Any]) -> float | None:
    try:
        row = json_depth.loads(line.decode("utf-8"), max_depth=_ROW_MAX_DEPTH, object_pairs_hook=emit.unique_members)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    from lu_machinery.api.model_stats_rows import ROW_SCHEMA  # lazy-ok: the API package is heavy

    if not isinstance(row, dict) or row.get("schema") != ROW_SCHEMA:  # a row is written only at settlement
        return None
    if row.get("visibility") != emit.PUBLIC:  # classified by the writer from the raw record; absent is private
        return None
    if emit.record_visibility(row, repos) != emit.PUBLIC:
        return None
    return _epoch(row.get("finished_at"))


_ROWS = _RowsCursor()


def model_stats_rows_path(batch_state: Path) -> Path:
    from lu_machinery.api.model_stats_rows import ROWS_DIR, ROWS_FILE  # lazy-ok: the API package is heavy

    return Path(batch_state) / ROWS_DIR / ROWS_FILE


def public_snapshot(batch_state: Path, *, limits: emit.EventLogLimits | None = None,
                    today: datetime | None = None, repos: Mapping[str, Any] | None = None) -> PublicTelemetry:
    """Public-scope freshness, footprint, error and drop numbers; nothing private, unclassified or legacy."""
    limits = limits or emit.DEFAULT_LIMITS
    batch_state = Path(batch_state)
    if repos is None:
        repos = _repos_or_empty()
    scope_dir = emit.checked_scope_dir(batch_state, emit.PUBLIC)
    counters = _public_counters(scope_dir)
    return PublicTelemetry(
        events_last_ts=_last_public_event_ts(batch_state, limits, today, repos),
        independent_settlement_last_ts=_ROWS.last_public(model_stats_rows_path(batch_state), repos) if repos else None,
        footprint_bytes=emit.scope_bytes(scope_dir),
        emit_errors_total=None if counters is None else counters["emit_errors"],
        dropped_events_total=None if counters is None else dict(counters["dropped"]),
    )


def scope_counters(batch_state: Path, scope: str) -> dict[str, Any] | None:
    """One scope's drop and emit-error counters; None when they are unreadable or damaged (unknown, never 0)."""
    try:
        return _public_counters(emit.checked_scope_dir(Path(batch_state), scope))
    except OSError:
        return None


def _public_counters(scope_dir: Path) -> dict[str, Any] | None:
    path = scope_dir / emit.COUNTERS_FILE
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        # A missing file is unknown too: the first write creates it, and a drop the reserve refused before then
        # could not be counted (``emit._bump``), so no file is no evidence of no loss.
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        counters = emit.parse_counters(os.pread(fd, emit.MAX_COUNTERS_BYTES + 1, 0))
        if counters is not None:
            # The file is written once with zeros after the scope's first successful write and rewritten only by a
            # counted loss (``emit._bump``). So the modification time of a zero file is when counting began (a drop
            # the reserve refused before then was never counted), and of a non-zero file the latest loss.
            at = datetime.fromtimestamp(info.st_mtime, UTC).isoformat()
            lost = any(counters["dropped"].values()) or counters["emit_errors"]
            counters["last_loss_at" if lost else "counted_since"] = at
        return counters
    finally:
        os.close(fd)

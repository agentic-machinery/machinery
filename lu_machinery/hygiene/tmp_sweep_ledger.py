"""Append-only deletion ledger and quarantine state for the temp sweep (#9887).

Every entry the sweep takes from its original path gets a ``quarantine``
record here first, written with ``O_APPEND`` and flushed with ``fsync`` before
the rename. Each later step of the same entry (confirmed, returned, restored,
purged, reconciled after a crash) is another appended record with the same
``ledger_id``; normal appends never rewrite prior records. Folding the records by
``ledger_id`` gives each entry's current state. Under the exclusive lock, terminal
entries can be compacted atomically into one short summary line without their
file manifest while held entries and damaged lines remain verbatim.

The ledger lives in the XDG state home under the repository's namespace
(``$XDG_STATE_HOME/learn-ukrainian/tmp-sweep/ledger.jsonl``, default
``~/.local/state/...``), never under the temp root or inside the repository,
so cleaning the temp area never takes the record of what was removed with it.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import secrets
import stat
import sys
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth

SCHEMA = "tmp-sweep-ledger.v1"
STATE_NAMESPACE = ("learn-ukrainian", "tmp-sweep")
LEDGER_NAME = "ledger.jsonl"
LOCK_NAME = "ledger.lock"
COMPACT_TMP_PREFIX = ".ledger.compact."
COMPACT_RECLAIM_BYTES = 1 << 20  # not-a-parameter: skip rewriting under 1 MiB reclaimable
_COMPACT_KEYS = ("at", "run_id", "original_path", "kind", "owner_uid", "task", "allocated_bytes", "total_bytes", "file_count", "reason")
_OUTCOME_KEYS = ("found", "error", "verification", "verified")
DEFAULT_DIGEST_LIMIT = 64 * 1024 * 1024
DEFAULT_QUARANTINE_S = 7 * 86400
# Event -> state. Reconciliation, failed restores and pre-deletion vetoes
# depend on the outcome or prior state and are folded separately.
EVENT_STATES = {
    "quarantine": "pending",
    "quarantined": "quarantined",
    "quarantine_failed": "at_origin",
    "returned": "returned",
    "return_blocked": "return_blocked",
    "purge": "purging",
    "purge_failed": "purging",
    "purged": "purged",
    "purge_kept_ambiguous": "purge_kept_ambiguous",
    "restore": "restoring",
    "restored": "restored",
}
RECONCILE_OUTCOMES = frozenset({"at_origin", "returned", "return_blocked", "missing", "purged"})
TERMINAL_STATES = frozenset({"at_origin", "returned", "missing", "purged", "restored"})
# States whose entry should still sit in its quarantine location.
HELD_STATES = frozenset({"pending", "quarantined", "return_blocked", "purging", "purge_kept_ambiguous", "restoring"})
_FILE_FLAGS = os.O_NOFOLLOW | os.O_CLOEXEC


class LedgerError(Exception):
    """The ledger cannot be read, written or locked; nothing may leave its path."""


class DurabilityError(LedgerError):
    """A directory could not be synced, so a step cannot be recorded as complete; the run stops."""


class _CompactionFull(LedgerError):
    """The replacement ran out of space before it could replace the journal."""


def sync_directory(directory: Path | int) -> None:
    """``fsync`` a directory (a path or an open descriptor) so its entries survive power loss.

    Creating, renaming or removing an entry changes its parent directory, and
    ``fsync(2)`` on the file alone does not persist that change; the directory
    itself must be synced. Raises ``DurabilityError`` when the sync fails.
    """
    try:
        if isinstance(directory, int):
            os.fsync(directory)
            return
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as error:
        raise DurabilityError(f"directory sync failed: {error.strerror}") from error


def default_state_dir() -> Path:
    """``$XDG_STATE_HOME/learn-ukrainian/tmp-sweep``; a relative or empty value is ignored per the XDG spec."""
    configured = os.environ.get("XDG_STATE_HOME", "")
    base = Path(configured) if configured and Path(configured).is_absolute() else Path.home() / ".local" / "state"
    return base.joinpath(*STATE_NAMESPACE)


def utc_iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_iso(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def audit_time(value: object) -> float | None:
    if isinstance(value, str):
        with contextlib.suppress(ValueError, OverflowError, OSError):
            return parse_iso(value)
    return None


def _required_time(record: dict[str, Any]) -> float:
    at = audit_time(record.get("at"))
    if at is None:
        raise LedgerError("damaged ledger timestamp")
    return at


def _valid_event(record: dict[str, Any]) -> bool:
    event = record.get("event")
    return isinstance(event, str) and bool(event) and (event != "reconciled" or isinstance(record.get("outcome"), str))


def new_id() -> str:
    return secrets.token_hex(6)


def new_run_id(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)


def validate_state_dir(state_dir: Path, *, forbidden: tuple[Path, ...]) -> Path:
    """Return the resolved state directory; refuse one at or under any ``forbidden`` root (temp root, repository)."""
    resolved = state_dir.expanduser().resolve()
    for root in forbidden:
        root = root.resolve()
        if resolved == root or root in resolved.parents:
            raise LedgerError("the ledger directory must not be under the temp root or inside the repository")
    return resolved


@dataclass
class Entry:
    """One quarantined entry: its ``quarantine`` record, current state and every record in order."""

    ledger_id: str
    intent: dict[str, Any]
    state: str
    records: list[dict[str, Any]] = field(default_factory=list)
    prior_state: str | None = None
    relocation: dict[str, Any] | None = None
    transfer: dict[str, Any] | None = None

    @property
    def identity(self) -> list[int]:
        return list((self.relocation or self.intent)["identity"])

    @property
    def original(self) -> Path:
        return Path(self.intent["original_path"])

    @property
    def location(self) -> Path:
        return Path((self.relocation or self.intent)["quarantine_path"])

    @property
    def quarantined_at(self) -> float:
        return _required_time(self.intent)

    @property
    def confirmed_at(self) -> float | None:
        # A copy creates new inodes. Only their write check gets a new
        # baseline. Retention always starts at the original intent.
        if self.relocation:
            return _required_time(self.relocation)
        confirmed = [r for r in self.records if r["event"] == "quarantined"]
        return _required_time(confirmed[-1]) if confirmed else None


@dataclass
class LedgerPrefix:
    """Parsed complete lines private to one sweep. Sweep readers treat the records as read-only."""

    size: int = 0
    digest: bytes = b""
    records: list[dict[str, Any]] = field(default_factory=list)
    malformed: int = 0
    preview_quiet: Callable[[], bool] | None = None
    stamp: tuple[int, ...] | None = None


def _stamp(fd: int) -> tuple[int, ...]:
    info = os.fstat(fd)
    return info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns, info.st_mtime_ns


@dataclass
class _PackedManifest:
    """Keep the original nodes available for repeated verification without retaining millions of dicts."""

    chunks: list[bytes]

    def __iter__(self) -> Iterator[dict[str, Any]]:
        for chunk in self.chunks:
            yield from json_depth.loads(zlib.decompress(chunk), max_depth=json_depth.MAX_DEPTH_CEILING - 1)


_FoldState = tuple[list[tuple[int, int, dict[str, Any]]], set[int], set[str], dict[int, str], dict[str, int], dict[str, int]]


@dataclass(frozen=True)
class CompactionResult:
    """Outcome of one ledger compaction attempt."""

    compacted: bool
    bytes_before: int
    bytes_after: int
    compacted_entries: int
    kept_entries: int
    damaged_lines: tuple[int, ...] = ()


def _sweep_record(line: bytes, *, pack: bool = True, strict: bool = False) -> Any:
    """Decode large writer-produced manifests in batches. Other layouts use the ordinary reader."""
    marker = b',"manifest":['
    start = line.find(marker)
    end = line.rfind(b'],"newest_ctime":')
    if start >= 0 and end > start + len(marker):
        start += len(marker)
        header = line[:start] + line[end:].removesuffix(b"\n").removesuffix(b"\r")
        try:
            record = json_depth.loads(header.decode("ascii"), max_depth=json_depth.MAX_DEPTH_CEILING)
            # Round-trip the envelope to prove this is the unique top-level manifest.
            if (isinstance(record, dict) and record.get("manifest") == [] and header.count(marker) == 1
                    and json.dumps(record, sort_keys=True, separators=(",", ":")).encode() == header):
                chunks: list[bytes] = []
                while start < end:
                    boundary = line.find(b"},{", start + 32768, end)
                    stop = end if boundary < 0 else boundary + 1
                    chunk = b"[" + line[start:stop] + b"]"
                    # Validate every batch even for terminal entries. A delimiter in a
                    # string splits invalid JSON, so retry the original line below.
                    json_depth.loads(chunk.decode("ascii"), max_depth=json_depth.MAX_DEPTH_CEILING - 1)
                    if pack:
                        chunks.append(zlib.compress(chunk, level=1))
                    start = stop + 1
                if pack:
                    record["manifest"] = _PackedManifest(chunks)
                return record
        except (ValueError, RecursionError):
            pass
    text = line.decode("utf-8") if strict else line.decode("utf-8", errors="replace")
    return json_depth.loads(text, max_depth=json_depth.MAX_DEPTH_CEILING)


def _format_line_ranges(lines: tuple[int, ...]) -> str:
    parts: list[str] = []
    start = end = lines[0]
    for n in lines[1:]:
        if n == end + 1:
            end = n
        else:
            parts.append(str(start) if start == end else f"{start}-{end}")
            start = end = n
    parts.append(str(start) if start == end else f"{start}-{end}")
    return ", ".join(parts)


def _compact_line(entry: Entry) -> bytes:
    intent, last = entry.intent, entry.records[-1]
    row: dict[str, Any] = {
        "schema": SCHEMA, "event": "quarantine", "compacted": True, "ledger_id": entry.ledger_id, "outcome": entry.state,
        **{k: intent[k] for k in _COMPACT_KEYS if k in intent},
        **{k: last[k] for k in _OUTCOME_KEYS if k in last},
        **{f"outcome_{k}": last[k] for k in ("at", "run_id") if k in last},
    }
    return (json.dumps(row, sort_keys=True, ensure_ascii=True, separators=(",", ":")) + "\n").encode()


class Ledger:
    """The JSONL ledger file plus the lock that serializes every writer (apply runs and restores)."""

    def __init__(self, directory: Path, *, prefix: LedgerPrefix | None = None) -> None:
        self.directory = directory
        self.path = directory / LEDGER_NAME
        self._synced = False
        self._locked = False
        self._prefix = prefix
        self.auto_compaction_error: str | None = None

    def ensure_directory(self) -> None:
        """Create the directory (owner-only) and any missing ancestor; sync the chain before the first record.

        A created directory survives power loss only once its parent is
        synced. A run that failed or crashed before that sync leaves
        directories that exist but may not be durable, and a later run cannot
        tell them from durable ones. So each ``Ledger`` re-runs every sync its
        directory could need, idempotently, before its first record and after
        any creation: the ledger directory itself (for the ledger file's
        entry), then the parent of each ancestor this user owns (the only ones
        it can have created) on the same filesystem.
        """
        try:
            missing = []
            directory = self.directory
            while not os.path.lexists(directory):
                missing.append(directory)
                directory = directory.parent
            for created in reversed(missing):
                # Ancestors take the default mode, as ``mkdir -p`` would; the ledger directory is 0700.
                with contextlib.suppress(FileExistsError):
                    os.mkdir(created, 0o700 if created == self.directory else 0o777)
            info = os.lstat(self.directory)
            chain = self._sync_chain() if missing or not self._synced else []
        except OSError as error:
            raise LedgerError(f"ledger directory unavailable: {error.strerror}") from error
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise LedgerError("ledger directory is not a directory owned by this user")
        for directory in chain:
            sync_directory(directory)
        self._synced = True

    def _sync_chain(self) -> list[Path]:
        """The ledger directory, then each parent of an owned, same-filesystem ancestor, bottom up."""
        node = Path(os.path.abspath(self.directory))
        chain = [node]
        while node != node.parent:
            info, parent = os.lstat(node), os.lstat(node.parent)
            if info.st_uid != os.getuid() or info.st_dev != parent.st_dev:
                break
            node = node.parent
            chain.append(node)
        return chain

    @contextlib.contextmanager
    def exclusive(self, *, wait: bool) -> Iterator[None]:
        """Hold the writer lock; with ``wait=False`` a held lock raises ``LedgerError`` at once."""
        self.auto_compaction_error = None
        with self._exclusive(wait=wait, auto_compact=wait):
            yield

    @contextlib.contextmanager
    def _exclusive(self, *, wait: bool, auto_compact: bool) -> Iterator[None]:
        if self._prefix is not None:
            self._prefix.preview_quiet = None
        self.ensure_directory()
        try:
            fd = os.open(self.directory / LOCK_NAME, os.O_RDWR | os.O_CREAT | _FILE_FLAGS, 0o600)
        except OSError as error:
            raise LedgerError(f"ledger lock unavailable: {error.strerror}") from error
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError as error:
                raise LedgerError("another sweep or restore holds the ledger; retry later") from error
            self._locked = True
            try:
                yield
            except BaseException:
                raise
            else:
                if auto_compact:
                    try:
                        self._compact_locked(COMPACT_RECLAIM_BYTES)
                    except _CompactionFull:
                        self.auto_compaction_error = "ENOSPC"
            finally:
                self._locked = False
        finally:
            os.close(fd)

    def compact(self, *, min_reclaim_bytes: int = 0, wait: bool = False) -> CompactionResult:
        """Compact terminal entries into one short line each while keeping held and damaged lines verbatim."""
        if self._locked:
            return self._compact_locked(min_reclaim_bytes)
        with self._exclusive(wait=wait, auto_compact=False):
            return self._compact_locked(min_reclaim_bytes)

    def _compact_locked(self, min_reclaim_bytes: int) -> CompactionResult:
        replaced = False
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK | _FILE_FLAGS)
        except FileNotFoundError:
            return CompactionResult(False, 0, 0, 0, 0)
        except OSError as error:
            raise LedgerError(f"ledger not readable: {error.strerror}") from error
        try:
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                    raise LedgerError("ledger is not a regular file owned by this user")
                bytes_before = info.st_size
                if not bytes_before or (min_reclaim_bytes > 0 and bytes_before < min_reclaim_bytes):
                    return CompactionResult(False, bytes_before, bytes_before, 0, 0)
                parsed, with_manifest, bad, pre_tainted = [], set(), [], set()
                for lineno, raw in enumerate(handle, 1):
                    if raw in (b"\n", b"\r\n", b"\r"):
                        continue
                    try:
                        rec = _sweep_record(raw, pack=False, strict=True) if len(raw) > 4096 else json_depth.loads(raw.decode("utf-8"), max_depth=json_depth.MAX_DEPTH_CEILING)
                    except UnicodeDecodeError:
                        bad.append(lineno)
                        with contextlib.suppress(ValueError, RecursionError):
                            fallback = _sweep_record(raw, pack=False) if len(raw) > 4096 else json_depth.loads(raw.decode("utf-8", errors="replace"), max_depth=json_depth.MAX_DEPTH_CEILING)
                            if isinstance(fallback, dict) and isinstance(fallback.get("ledger_id"), str):
                                pre_tainted.add(fallback["ledger_id"])
                        continue
                    except (ValueError, RecursionError):
                        bad.append(lineno)
                        continue
                    if not (isinstance(rec, dict) and isinstance(rec.get("ledger_id"), str)):
                        bad.append(lineno)
                        continue
                    if not _valid_event(rec):
                        bad.append(lineno)
                        pre_tainted.add(rec["ledger_id"])
                        continue
                    # Keep the intent in the fold so valid follow-ups aren't reported as orphans.
                    if audit_time(rec.get("at")) is None or (
                        rec.get("compacted") is True and audit_time(rec.get("outcome_at")) is None
                    ):
                        bad.append(lineno)
                        pre_tainted.add(rec["ledger_id"])
                    if rec["event"] == "quarantine" and ("manifest" in rec or "xattr_paths" in rec):
                        with_manifest.add(rec["ledger_id"])
                        rec.pop("manifest", None)
                        rec.pop("xattr_paths", None)
                    parsed.append((lineno, len(raw), rec))
                fold_state: _FoldState = (parsed, set(), pre_tainted, {}, {}, {})
                entries, _ = self.entries(_fold_state=fold_state)
                _, fold_bad, tainted, line_ids, counts, sizes = fold_state
                damaged = tuple(sorted(set(bad) | fold_bad))
                compactable = {
                    lid: _compact_line(e) for lid, e in entries.items()
                    if e.state in TERMINAL_STATES
                    and lid not in tainted
                    and not (e.relocation and e.relocation.get("residue"))
                    and (counts[lid] > 1 or e.intent.get("compacted") is not True or lid in with_manifest)
                }
                if not compactable or (min_reclaim_bytes > 0 and sum(sizes[lid] - len(ln) for lid, ln in compactable.items()) < min_reclaim_bytes):
                    return CompactionResult(False, bytes_before, bytes_before, 0, len(entries), damaged)
                for stale in os.listdir(self.directory):
                    if stale.startswith(COMPACT_TMP_PREFIX):
                        with contextlib.suppress(OSError):
                            os.unlink(self.directory / stale)
                tmp_path = self.directory / f"{COMPACT_TMP_PREFIX}{os.getpid()}.{secrets.token_hex(6)}.tmp"
                tmp_fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FILE_FLAGS, 0o600)
                bytes_after = 0
                try:
                    handle.seek(0)
                    emitted: set[str] = set()
                    for lineno, raw in enumerate(handle, 1):
                        if raw in (b"\n", b"\r\n", b"\r"):
                            continue
                        lid = line_ids.get(lineno)
                        if lid in compactable:
                            if lid in emitted:
                                continue
                            out = compactable[lid]
                            emitted.add(lid)
                        else:
                            out = raw
                        view = memoryview(out)
                        while view:
                            view = view[os.write(tmp_fd, view) :]
                        bytes_after += len(out)
                    os.fsync(tmp_fd)
                    os.close(tmp_fd)
                    tmp_fd = -1
                    os.replace(tmp_path, self.path)
                    replaced = True
                    if self._prefix is not None:
                        self._prefix.size, self._prefix.digest, self._prefix.records, self._prefix.malformed, self._prefix.stamp = 0, b"", [], 0, None
                finally:
                    if tmp_fd >= 0:
                        os.close(tmp_fd)
                    if not replaced:
                        with contextlib.suppress(OSError):
                            os.unlink(tmp_path)
        except LedgerError:
            raise
        except OSError as error:
            if not replaced and error.errno == errno.ENOSPC:
                raise _CompactionFull(f"ledger compaction failed: {error.strerror}") from error
            raise LedgerError(f"ledger compaction failed: {error.strerror}") from error
        self._synced = False
        sync_directory(self.directory)
        self._synced = True
        if damaged:
            print(f"tmp-sweep ledger: kept {len(damaged)} damaged line(s) during compaction (lines {_format_line_ranges(damaged)})", file=sys.stderr)
        return CompactionResult(True, bytes_before, bytes_after, len(compactable), len(entries) - len(compactable), damaged)

    def append(self, record: dict[str, Any]) -> dict[str, Any]:
        """Append one record durably: ``O_APPEND`` write, then ``fsync`` (and the directory's on creation).

        A torn last line from a crash is closed with a newline first, so it
        stays one malformed record and never merges with this one.
        """
        record = {"schema": SCHEMA, **record}
        data = (json.dumps(record, sort_keys=True, ensure_ascii=True, separators=(",", ":")) + "\n").encode()
        self.ensure_directory()
        created = not os.path.lexists(self.path)
        try:
            # Read access only to inspect the last byte; every write lands at the end.
            fd = os.open(self.path, os.O_RDWR | os.O_APPEND | os.O_CREAT | _FILE_FLAGS, 0o600)
        except OSError as error:
            raise LedgerError(f"ledger not writable: {error.strerror}") from error
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise LedgerError("ledger is not a regular file owned by this user")
            if info.st_size and os.pread(fd, 1, info.st_size - 1) != b"\n":
                data = b"\n" + data
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
        except OSError as error:
            raise LedgerError(f"ledger write failed: {error.strerror}") from error
        finally:
            os.close(fd)
        if created:
            self._synced = False  # a failed sync here is re-run before this ledger's next record
            sync_directory(self.directory)
            self._synced = True
        return record

    def read(self) -> tuple[list[dict[str, Any]], int]:
        """Every well-formed record in file order, and the count of malformed lines (torn writes)."""
        return self._read(None)

    def _read(self, prefix: LedgerPrefix | None) -> tuple[list[dict[str, Any]], int]:
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK | _FILE_FLAGS)
        except FileNotFoundError:
            return [], 0
        except OSError as error:
            raise LedgerError(f"ledger not readable: {error.strerror}") from error
        records: list[dict[str, Any]] = []
        malformed = 0
        digest = hashlib.sha256()
        try:
            with os.fdopen(fd, "rb") as handle:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise LedgerError("ledger is not a regular file")
                # Only a read-only scheduled preview can supply a watch. An
                # apply pass always verifies the bytes, even under the writer lock.
                stamp = None
                if prefix is not None and prefix.preview_quiet is not None:
                    stamp = _stamp(fd)
                    try:
                        if prefix.preview_quiet() and stamp == prefix.stamp:
                            return prefix.records.copy(), prefix.malformed
                    except OSError:
                        prefix.preview_quiet = None
                    prefix.stamp = None
                # A preview can skip malformed events. A writer must recheck them before acting.
                if prefix is not None and prefix.size and not (self._locked and prefix.malformed):
                    remaining = prefix.size
                    while remaining and (block := handle.read(min(remaining, 1 << 20))):
                        digest.update(block)
                        remaining -= len(block)
                    if not remaining and digest.digest() == prefix.digest:
                        records = prefix.records.copy()
                        malformed = prefix.malformed
                    else:
                        handle.seek(0)
                        digest = hashlib.sha256()
                complete = True
                for line in handle:
                    if prefix is not None:
                        digest.update(line)
                        complete = line.endswith(b"\n")
                    if line in (b"\n", b"\r\n", b"\r"):
                        continue
                    try:
                        if prefix is not None and len(line) > 4096:
                            record = _sweep_record(line)
                        else:
                            record = json_depth.loads(line.decode("utf-8", errors="replace"), max_depth=json_depth.MAX_DEPTH_CEILING)
                    except (ValueError, RecursionError):
                        malformed += 1
                        continue
                    if not (isinstance(record, dict) and isinstance(record.get("ledger_id"), str)):
                        malformed += 1
                    elif not _valid_event(record):
                        if self._locked and not isinstance(record.get("event"), str):
                            raise LedgerError("damaged ledger event")
                        malformed += 1
                    else:
                        records.append(record)
                # An append can change the meaning of an unterminated last line.
                if prefix is not None and complete:
                    prefix.size, prefix.digest = handle.tell(), digest.digest()
                    prefix.records, prefix.malformed = records, malformed
                    if stamp is not None and stamp == _stamp(fd):
                        prefix.stamp = stamp
        except OSError as error:
            raise LedgerError(f"ledger not readable: {error.strerror}") from error
        return records, malformed

    def entries(self, *, _fold_state: _FoldState | None = None) -> tuple[dict[str, Entry], int]:
        """Fold records into entries by ``ledger_id``; records without a ``quarantine`` intent count as malformed."""
        if _fold_state is None:
            records, malformed = self._read(self._prefix)
            _fold_state = ([(0, 0, r) for r in records], set(), set(), {}, {}, {})
        else:
            malformed = 0
        items, damaged, tainted, line_ids, counts, sizes = _fold_state
        entries: dict[str, Entry] = {}
        for lineno, raw_len, record in items:
            ledger_id, event = record["ledger_id"], record["event"]
            if event == "quarantine":
                outcome = record.get("outcome")
                if ledger_id in entries or (
                    record.get("compacted") is True
                    and (not isinstance(outcome, str) or outcome not in TERMINAL_STATES or ("original_path" in record and not isinstance(record["original_path"], str)))
                ):
                    malformed += 1
                    damaged.add(lineno)
                    tainted.add(ledger_id)
                    continue
                entries[ledger_id] = Entry(ledger_id, record, outcome if record.get("compacted") is True and isinstance(outcome, str) else "pending", [record])
                line_ids[lineno], counts[ledger_id], sizes[ledger_id] = ledger_id, 1, raw_len
                continue
            entry = entries.get(ledger_id)
            if entry is None or entry.intent.get("compacted") is True:
                malformed += 1
                damaged.add(lineno)
                tainted.add(ledger_id)
                continue
            previous = entry.records[-1]
            entry.records.append(record)
            line_ids[lineno], counts[ledger_id], sizes[ledger_id] = ledger_id, counts[ledger_id] + 1, sizes[ledger_id] + raw_len
            if event in {"restore", "purge"}:
                entry.prior_state = entry.state
            if event == "restore":
                entry.transfer = record if "stage" in record else None
            if event in {"copy", "copied", "restore_ready"}:
                entry.transfer = record
                continue
            if event == "relocated":
                entry.relocation = record
                entry.transfer = None
                continue
            if event == "copy_failed":
                entry.transfer = None
                continue
            if event in {"restored", "restore_failed"}:
                entry.transfer = None
            if event == "reconciled" and record.get("outcome") in RECONCILE_OUTCOMES:
                entry.state = record["outcome"]
            elif event == "restore_failed":
                entry.state = entry.prior_state or "quarantined"
            elif (
                event == "purge_vetoed"
                and previous["event"] == "purge"
                and isinstance(run_id := record.get("run_id"), str)
                and run_id
                and run_id == previous.get("run_id")
            ):
                # Cancel only this intent for a known borrower. An incomplete
                # scan or an earlier interrupted purge still needs full proof.
                if record.get("reason") == "purge_borrowed_git_objects" and entry.prior_state == "quarantined":
                    entry.state = "quarantined"
            elif event in EVENT_STATES:
                entry.state = EVENT_STATES[event]
            else:
                malformed += 1
                damaged.add(lineno)
                tainted.add(ledger_id)
                line_ids.pop(lineno, None)
        return entries, malformed


def _read_digest(path: Path, info: os.stat_result) -> str:
    """SHA-256 of a regular file read by descriptor without following links or touching atime."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | _FILE_FLAGS | getattr(os, "O_NOATIME", 0))
    except PermissionError:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | _FILE_FLAGS)
    try:
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            raise OSError("file replaced while hashing")
        digest = hashlib.sha256()
        while chunk := os.read(fd, 1 << 20):
            digest.update(chunk)
        return digest.hexdigest()
    finally:
        os.close(fd)


def build_manifest(
    path: Path,
    *,
    digest_limit: int = DEFAULT_DIGEST_LIMIT,
    ctime: bool = False,
    allow_unreadable_owner_files: bool = False,
    allow_endpoints: bool = False,
) -> dict[str, Any]:
    """Describe every node below ``path`` (``.`` is the entry itself), sorted by relative path.

    Each node has its type, permission bits and mtime (ns); regular files add
    size and, up to ``digest_limit`` bytes, a SHA-256 (larger ones carry
    ``digest_skipped_size``; when ``allow_unreadable_owner_files`` is True,
    owner-owned non-readable regular files below a directory carry
    ``digest_skipped_unreadable``; both are counted in ``digest_skipped_files``);
    symlinks add their target; with ``allow_endpoints`` a socket or FIFO is
    recorded by type alone, and any other node raises. With ``ctime`` each node also carries
    ``ctime_ns``, for comparisons that are never recorded. Symlinks are never
    followed and devices never crossed; raises ``OSError`` when a directory,
    top-level file, foreign-owned file, owner-readable node or disallowed
    unreadable file cannot be read.
    """
    nodes: list[dict[str, Any]] = []
    total = files = skipped = 0
    newest_m = newest_c = 0.0
    device = path.lstat().st_dev
    pending = [(path, ".")]
    while pending:
        node, relative = pending.pop()
        info = node.lstat()
        if info.st_dev != device:
            raise OSError(f"{relative} is on another device")
        newest_m, newest_c = max(newest_m, info.st_mtime), max(newest_c, info.st_ctime)
        item: dict[str, Any] = {"path": relative, "mode": stat.S_IMODE(info.st_mode), "mtime_ns": info.st_mtime_ns}
        if ctime:
            item["ctime_ns"] = info.st_ctime_ns
        if stat.S_ISDIR(info.st_mode):
            item["type"] = "directory"
            prefix = "" if relative == "." else relative + "/"
            pending.extend((child, prefix + child.name) for child in node.iterdir())
        elif stat.S_ISREG(info.st_mode):
            item |= {"type": "file", "size": info.st_size}
            total += info.st_size
            files += 1
            if info.st_size <= digest_limit:
                try:
                    item["sha256"] = _read_digest(node, info)
                except PermissionError:
                    if (
                        not allow_unreadable_owner_files
                        or relative == "."
                        or info.st_uid != os.geteuid()
                        or (info.st_mode & stat.S_IRUSR)
                    ):
                        raise
                    fresh = node.lstat()
                    if (
                        fresh.st_dev,
                        fresh.st_ino,
                        fresh.st_mode,
                        fresh.st_uid,
                        fresh.st_size,
                        fresh.st_mtime_ns,
                        fresh.st_ctime_ns,
                    ) != (
                        info.st_dev,
                        info.st_ino,
                        info.st_mode,
                        info.st_uid,
                        info.st_size,
                        info.st_mtime_ns,
                        info.st_ctime_ns,
                    ):
                        raise
                    item["digest_skipped_unreadable"] = True
                    skipped += 1
            else:
                item["digest_skipped_size"] = True
                skipped += 1
        elif stat.S_ISLNK(info.st_mode):
            item |= {"type": "symlink", "target": os.readlink(node)}
        elif allow_endpoints and (stat.S_ISSOCK(info.st_mode) or stat.S_ISFIFO(info.st_mode)):
            item["type"] = "socket" if stat.S_ISSOCK(info.st_mode) else "fifo"
        else:
            raise OSError(f"{relative} is not a file, directory or symlink")
        nodes.append(item)
    nodes.sort(key=lambda item: item["path"])
    return {
        "total_bytes": total,
        "file_count": files,
        "newest_mtime": utc_iso(newest_m),
        "newest_ctime": utc_iso(newest_c),
        "digest_limit_bytes": digest_limit,
        "digest_skipped_files": skipped,
        "manifest": nodes,
    }


def manifest_mismatches(recorded: list[dict[str, Any]], current: list[dict[str, Any]]) -> list[str]:
    """Relative paths whose node differs, is missing or is new; empty when the trees match exactly."""
    before = {item["path"]: item for item in recorded}
    after = {item["path"]: item for item in current}
    return sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))


def digest_unverified(recorded: list[dict[str, Any]], mismatches: list[str]) -> list[str]:
    """Recorded files without a SHA-256 (above the digest limit or owner-unreadable) that matched only by metadata."""
    changed = set(mismatches)
    return [
        item["path"]
        for item in recorded
        if (item.get("digest_skipped_size") or item.get("digest_skipped_unreadable")) and item["path"] not in changed
    ]


def unproven_nodes(recorded: list[dict[str, Any]], current: list[dict[str, Any]], *, changed_by: float) -> list[str]:
    """Nodes not provably as recorded: missing, new, different, or changed after ``changed_by`` (epoch seconds).

    ``current`` comes from ``build_manifest(..., ctime=True)``. A deletion
    that stopped part-way removed nodes and so changed their directories;
    no attempt is made to tell those changes from any other, so such a tree
    is never proven and its survivors are kept.
    """
    after = {item["path"]: item["ctime_ns"] for item in current}
    stripped = [{key: value for key, value in item.items() if key != "ctime_ns"} for item in current]
    late = {path for path, ctime_ns in after.items() if ctime_ns / 1e9 > changed_by}
    return sorted(set(manifest_mismatches(recorded, stripped)) | late)

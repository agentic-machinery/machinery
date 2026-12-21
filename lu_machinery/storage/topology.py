"""Deterministic storage topology resolver for bulk sources and active SQLite.

Contract (storage topology v1):

- Active ``data/sources.db`` is always repository-local and never opened from
  SMB / network filesystems.
- Bulk raw-source root prefers a marker-valid Windows ``UkrainianData`` SMB
  mirror, then a marker-valid Google Drive File Provider path.
- Ambiguous or missing roots yield a structured unavailable state (no guessing).
- Status / cache reporting is read-only and never materializes cloud-only files.
"""

from __future__ import annotations

import contextlib
import functools
import os
import platform
import re
import select
import stat
import threading
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any, Literal

from lu_machinery.common.repo_root import main_checkout_root, product_root

# Required top-level directories that identify a learn-ukrainian bulk root.
# Both rebuild consumers and the Windows mirror use these as presence markers.
REQUIRED_BULK_MARKERS: tuple[str, ...] = ("literary_texts", "textbook_chunks")

# Conventional share / folder names from the approved topology (not host/IP).
SMB_SHARE_NAME = "UkrainianData"
BULK_LEAF_NAME = "learn-ukrainian-data"
BULK_RELATIVE_UNDER_SHARE = Path("raw-sources") / BULK_LEAF_NAME
DRIVE_RELATIVE = Path("My Drive") / "Projects" / BULK_LEAF_NAME

ENV_BULK_ROOT = "LU_BULK_ROOT"
ENV_SMB_BULK_ROOT = "LU_SMB_BULK_ROOT"
ENV_GDRIVE_DATA = "LU_GDRIVE_DATA"
ENV_SOURCES_DB = "LU_SOURCES_DB"
ENV_VESUM_DB = "LU_VESUM_DB"
ENV_LEXDATA_DB = "LU_LEXDATA_DB"

# macOS UF_DATALESS — cloud-only / File Provider stub (never open to inspect).
_UF_DATALESS = 0x40000000

_NETWORK_FS_TYPES = frozenset(
    {
        "smbfs",
        "nfs",
        "afpfs",
        "cifs",
        "webdav",
        "fuse",
        "osxfusefs",
        "macfuse",
        "sshfs",
    }
)


@dataclass(frozen=True)
class CandidateReport:
    """One probed bulk-root candidate."""

    kind: str
    path: str | None
    present: bool
    marker_valid: bool
    reason: str
    missing_markers: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BulkRootResolution:
    """Result of bulk raw-source root resolution."""

    available: bool
    path: Path | None
    source: str
    reason: str
    candidates: tuple[CandidateReport, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "path": None if self.path is None else str(self.path),
            "source": self.source,
            "reason": self.reason,
            "candidates": [c.to_dict() for c in self.candidates],
        }


@dataclass(frozen=True)
class ActiveDatabaseResolution:
    """Repository-local active sources.db (never network/SMB)."""

    path: Path
    exists: bool
    is_local: bool
    refused_network: bool
    reason: str
    size_bytes: int | None = None
    journal_mode: str | None = None
    wal_bytes: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "exists": self.exists,
            "is_local": self.is_local,
            "refused_network": self.refused_network,
            "reason": self.reason,
            "size_bytes": self.size_bytes,
            "journal_mode": self.journal_mode,
            "wal_bytes": self.wal_bytes,
        }


def _sqlite_header_journal_mode(path: Path) -> str | None:
    """Read-only journal-mode probe from SQLite header bytes 18-19 (2,2 = WAL; 1,1 = rollback journal)."""
    try:
        with path.open("rb") as stream:
            header = stream.read(20)
    except OSError:
        return None
    if len(header) < 20 or header[:16] != b"SQLite format 3\x00":
        return None
    if header[18] == 2 and header[19] == 2:
        return "wal"
    if header[18] == 1 and header[19] == 1:
        return "delete"
    return "unknown"


def _database_facts(path: Path) -> dict[str, Any]:
    """Size, journal mode, and WAL sidecar size of an on-disk SQLite file (never opens a connection)."""
    if not path.is_file():
        return {"size_bytes": None, "journal_mode": None, "wal_bytes": None}
    # A selector's sidecars sit next to the generation it selects.
    path = path.resolve()
    wal = path.with_name(f"{path.name}-wal")
    return {
        "size_bytes": path.stat().st_size,
        "journal_mode": _sqlite_header_journal_mode(path),
        "wal_bytes": wal.stat().st_size if wal.is_file() else 0,
    }


@dataclass(frozen=True)
class MacCacheReport:
    """Read-only Mac File Provider / dataless cache summary.

    Never opens file contents and never triggers materialization.
    """

    applicable: bool
    bulk_source: str
    sampled_entries: int
    local_or_unknown: int
    dataless_or_cloud_only: int
    reason: str
    remove_download_instruction: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TopologyStatus:
    """Full read-only topology status payload."""

    schema: str
    repository_root: str
    active_database: ActiveDatabaseResolution
    bulk_root: BulkRootResolution
    mac_cache: MacCacheReport
    notes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "repository_root": self.repository_root,
            "active_database": self.active_database.to_dict(),
            "bulk_root": self.bulk_root.to_dict(),
            "mac_cache": self.mac_cache.to_dict(),
            "notes": list(self.notes),
        }


class ActiveDatabaseNetworkError(ValueError):
    """Raised when a caller tries to use a network path as active sources.db."""


def default_repository_root(start: Path | None = None) -> Path:
    """Resolve the explicitly selected product checkout."""
    return product_root(start)


def _is_marker_valid(root: Path, markers: Sequence[str] = REQUIRED_BULK_MARKERS) -> tuple[bool, tuple[str, ...]]:
    if not root.is_dir():
        return False, tuple(markers)
    missing = tuple(m for m in markers if not (root / m).is_dir())
    return (not missing, missing)


def _candidate(
    kind: str,
    path: Path | None,
    *,
    reason: str,
    markers: Sequence[str] = REQUIRED_BULK_MARKERS,
) -> CandidateReport:
    if path is None:
        return CandidateReport(
            kind=kind,
            path=None,
            present=False,
            marker_valid=False,
            reason=reason,
            missing_markers=tuple(markers),
        )
    present = path.is_dir()
    if not present:
        return CandidateReport(
            kind=kind,
            path=str(path),
            present=False,
            marker_valid=False,
            reason=reason,
            missing_markers=tuple(markers),
        )
    valid, missing = _is_marker_valid(path, markers)
    return CandidateReport(
        kind=kind,
        path=str(path),
        present=True,
        marker_valid=valid,
        reason="marker_valid" if valid else "missing_markers",
        missing_markers=missing,
    )


def discover_smb_bulk_candidates(
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> list[Path]:
    """Return ordered SMB bulk-root candidates without validating markers."""
    del home  # reserved for future user-level mounts; avoid unused-arg noise
    environ = os.environ if env is None else env
    out: list[Path] = []
    seen: set[str] = set()

    def _add(path: Path) -> None:
        key = str(path)
        if key not in seen:
            seen.add(key)
            out.append(path)

    explicit = environ.get(ENV_SMB_BULK_ROOT)
    if explicit:
        _add(Path(explicit).expanduser())

    # Conventional volume mount of the UkrainianData share (share name only).
    _add(Path("/Volumes") / SMB_SHARE_NAME / BULK_RELATIVE_UNDER_SHARE)
    if platform.system() == "Linux":
        _add(Path("/mnt") / SMB_SHARE_NAME / BULK_RELATIVE_UNDER_SHARE)
        _add(Path("/media") / SMB_SHARE_NAME / BULK_RELATIVE_UNDER_SHARE)

    return out


def discover_drive_bulk_candidates(
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> list[Path]:
    """Return ordered Google Drive File Provider bulk-root candidates."""
    environ = os.environ if env is None else env
    home_path = Path.home() if home is None else home
    out: list[Path] = []
    seen: set[str] = set()

    def _add(path: Path) -> None:
        key = str(path)
        if key not in seen:
            seen.add(key)
            out.append(path)

    explicit = environ.get(ENV_GDRIVE_DATA)
    if explicit:
        _add(Path(explicit).expanduser())
        return out

    cloudstorage = home_path / "Library" / "CloudStorage"
    if cloudstorage.is_dir():
        for mount in sorted(cloudstorage.glob("GoogleDrive-*")):
            _add(mount / DRIVE_RELATIVE)

    return out


def resolve_bulk_root(
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    smb_candidates: Iterable[Path] | None = None,
    drive_candidates: Iterable[Path] | None = None,
) -> BulkRootResolution:
    """Resolve the bulk raw-source root.

    Precedence (fail-closed at each override step):

    1. ``LU_BULK_ROOT`` — must be marker-valid or bulk is unavailable
    2. Marker-valid SMB candidates (caller list or discovery)
    3. ``LU_GDRIVE_DATA`` — env path is authoritative over caller
       ``drive_candidates``; invalid/missing markers fail closed (no silent
       fallback to auto-discovered Drive roots)
    4. Auto / caller Drive candidates when the env override is unset
    5. Unavailable
    """
    environ = os.environ if env is None else env
    reports: list[CandidateReport] = []

    explicit = environ.get(ENV_BULK_ROOT)
    if explicit:
        path = Path(explicit).expanduser()
        report = _candidate("override", path, reason="LU_BULK_ROOT")
        reports.append(report)
        if report.marker_valid:
            return BulkRootResolution(
                available=True,
                path=path,
                source="override",
                reason="LU_BULK_ROOT marker-valid",
                candidates=tuple(reports),
            )
        return BulkRootResolution(
            available=False,
            path=None,
            source="unavailable",
            reason="override_not_marker_valid",
            candidates=tuple(reports),
        )

    smb_list = (
        list(smb_candidates)
        if smb_candidates is not None
        else discover_smb_bulk_candidates(env=environ, home=home)
    )
    valid_smb: list[Path] = []
    for cand in smb_list:
        report = _candidate("smb", cand, reason="smb_probe")
        reports.append(report)
        if report.marker_valid:
            valid_smb.append(cand)

    if len(valid_smb) == 1:
        return BulkRootResolution(
            available=True,
            path=valid_smb[0],
            source="smb",
            reason="marker_valid_smb_mirror",
            candidates=tuple(reports),
        )
    if len(valid_smb) > 1:
        return BulkRootResolution(
            available=False,
            path=None,
            source="unavailable",
            reason="ambiguous_smb_roots",
            candidates=tuple(reports),
        )

    # Explicit LU_GDRIVE_DATA always wins over caller/auto drive candidates.
    # Invalid override is fail-closed (do not fall through to other Drive roots).
    explicit_drive = environ.get(ENV_GDRIVE_DATA)
    if explicit_drive:
        path = Path(explicit_drive).expanduser()
        report = _candidate("gdrive", path, reason="LU_GDRIVE_DATA")
        reports.append(report)
        if report.marker_valid:
            return BulkRootResolution(
                available=True,
                path=path,
                source="gdrive",
                reason="LU_GDRIVE_DATA marker-valid",
                candidates=tuple(reports),
            )
        return BulkRootResolution(
            available=False,
            path=None,
            source="unavailable",
            reason="drive_override_not_marker_valid",
            candidates=tuple(reports),
        )

    drive_list = (
        list(drive_candidates)
        if drive_candidates is not None
        else discover_drive_bulk_candidates(env=environ, home=home)
    )

    valid_drive: list[Path] = []
    for cand in drive_list:
        report = _candidate("gdrive", cand, reason="gdrive_probe")
        reports.append(report)
        if report.marker_valid:
            valid_drive.append(cand)

    if len(valid_drive) == 1:
        return BulkRootResolution(
            available=True,
            path=valid_drive[0],
            source="gdrive",
            reason="marker_valid_gdrive_fallback",
            candidates=tuple(reports),
        )
    if len(valid_drive) > 1:
        return BulkRootResolution(
            available=False,
            path=None,
            source="unavailable",
            reason="ambiguous_gdrive_roots",
            candidates=tuple(reports),
        )

    return BulkRootResolution(
        available=False,
        path=None,
        source="unavailable",
        reason="no_marker_valid_bulk_root",
        candidates=tuple(reports),
    )


def _path_looks_like_network(path: Path) -> bool:
    """Best-effort network/SMB detection without mounting or reading content."""
    resolved = str(path.expanduser())
    if resolved.startswith("//") or resolved.startswith("\\\\"):
        return True
    lower = resolved.lower()
    if "/volumes/ukrainiandata" in lower or "\\ukrainiandata\\" in lower:
        return True
    # UNC-style /Volumes/server/share is network when share is UkrainianData.
    parts = Path(resolved).parts
    return len(parts) >= 3 and parts[1] == "Volumes" and parts[2] == SMB_SHARE_NAME


# Filesystem types of regular files, keyed by resolved path and mtime_ns, valid
# while the mount table is unchanged. Scanning the mount table cost most of a
# dictionary lookup (#3072). On Linux, /proc/self/mounts reports POLLPRI after
# any mount or unmount in this mount namespace, and each poll resets the mark.
# Mount entries are read directly from that same watched descriptor so the
# watch and the read cannot disagree. Any change clears the cache, and a scan
# that overlapped a change is not kept. Where the table cannot be watched,
# nothing is cached and lookups fall back to psutil.disk_partitions().
# Cleared when full.
_FILE_FS_TYPES: dict[tuple[str, int], tuple[int, str]] = {}
_FILE_FS_TYPES_MAX = 64
_MOUNTS_SCAN_MAX_ATTEMPTS = 3
_MOUNTS_LOCK = threading.Lock()
_LOCAL_FS_TYPES = frozenset({
    "ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "apfs", "hfs", "hfs+",
    "overlay", "tmpfs", "ramfs", "ntfs", "vfat", "exfat", "ufs",
})
# Distinct sentinel returned when mount-table locality cannot be verified (retry
# exhaustion under continuous churn, or conflicting stacked mounts without mount
# identity): _store_locality reports "unknown" while is_network_filesystem_path
# fails closed as True.
_UNVERIFIED_MOUNTS_FS_TYPE = "__unverified_mounts__"
_PROC_MOUNTS_PATH = "/proc/self/mounts"
_PROC_MOUNTS_ESCAPE_RE = re.compile(rb"\\([0-3][0-7]{2})")
_PROC_MOUNTS_WS_RE = re.compile(rb"[ \t]+")
_mounts_watch: int | None = None  # descriptor of /proc/self/mounts
_mounts_generation = 0


def _close_mounts_watch() -> None:
    global _mounts_watch
    if _mounts_watch is not None:
        with contextlib.suppress(OSError):
            os.close(_mounts_watch)
    _mounts_watch = None


def _mount_table_changed() -> bool | None:
    """Whether the mount table changed since the previous call; ``None`` if it cannot be watched."""
    global _mounts_watch
    if platform.system() != "Linux" or not hasattr(select, "poll"):
        _close_mounts_watch()
        return None
    if _mounts_watch is None:
        try:
            _mounts_watch = os.open(_PROC_MOUNTS_PATH, os.O_RDONLY | os.O_CLOEXEC)
        except (OSError, AttributeError):
            return None
        return True  # a new watch has seen nothing before now
    try:
        poller = select.poll()
        poller.register(_mounts_watch, select.POLLPRI | select.POLLERR)
        events = [mask for _, mask in poller.poll(0)]
    except (OSError, ValueError, AttributeError):
        events = [select.POLLNVAL]
    if any(mask & select.POLLNVAL for mask in events):
        _close_mounts_watch()
        return None
    return any(mask & (select.POLLPRI | select.POLLERR) for mask in events)


def _reset_mounts_watch_in_child() -> None:
    # A forked child shares the parent's open description, and so its poll resets.
    global _MOUNTS_LOCK
    _MOUNTS_LOCK = threading.Lock()
    _close_mounts_watch()
    _FILE_FS_TYPES.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_mounts_watch_in_child)


def _mounts_generation_now() -> int | None:
    """The current mount-table generation, clearing the cache on a change; call under the lock."""
    global _mounts_generation
    changed = _mount_table_changed()
    if changed is None:
        _FILE_FS_TYPES.clear()
        return None
    if changed:
        _mounts_generation += 1
        _FILE_FS_TYPES.clear()
    return _mounts_generation


def _read_mounts_fd(watch_fd: int) -> bytes:
    """Read the full mount table from the already-open watched descriptor."""
    os.lseek(watch_fd, 0, os.SEEK_SET)
    chunks: list[bytes] = []
    while True:
        chunk = os.read(watch_fd, 65536)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _unescape_proc_mount_field(raw: bytes) -> str:
    """Decode Linux procfs mount-table octal escapes (single pass) into a filesystem string."""
    unescaped = _PROC_MOUNTS_ESCAPE_RE.sub(
        lambda match: bytes([int(match.group(1), 8)]),
        raw,
    )
    return os.fsdecode(unescaped)


def _parse_proc_mounts(raw: bytes) -> list[tuple[str, str]]:
    """Parse ``(mountpoint, fstype)`` pairs from Linux ``/proc/self/mounts`` bytes."""
    entries: list[tuple[str, str]] = []
    for line in raw.split(b"\n"):
        stripped = line.strip(b" \t")
        if not stripped or stripped.startswith(b"#"):
            continue
        fields = _PROC_MOUNTS_WS_RE.split(stripped, maxsplit=3)
        if len(fields) < 3:
            continue
        entries.append((
            _unescape_proc_mount_field(fields[1]),
            _unescape_proc_mount_field(fields[2]),
        ))
    return entries


def _read_psutil_mounts() -> list[tuple[str, str]] | None:
    """Fallback mount scan via ``psutil`` when the mount table cannot be watched."""
    try:
        import psutil  # type: ignore
    except ImportError:
        return None
    try:
        parts = psutil.disk_partitions(all=True)
    except Exception:
        return None
    return [(part.mountpoint, part.fstype or "") for part in parts]


def _stat_regular_file(path: Path) -> tuple[tuple[str, int], int] | None:
    """Return ``((resolved_path, mtime_ns), st_dev)`` for a regular file, else ``None``."""
    try:
        path_s = str(path.resolve()) if path.exists() else str(path)
        info = os.stat(path_s)
        if stat.S_ISREG(info.st_mode):
            return (path_s, info.st_mtime_ns), info.st_dev
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def _is_network_fs_type(fs_type: str) -> bool:
    return (
        fs_type in _NETWORK_FS_TYPES
        or any(token in fs_type for token in ("smb", "cifs", "nfs"))
    )


def _match_mount_fs_type(path: Path, entries: Iterable[tuple[str, str]]) -> tuple[str, str | None]:
    """Return ``(resolved_path, fstype)`` for the mount covering *path* in *entries*.

    Linux ``/proc/self/mounts`` enumerates rows in mount-ID order rather than stack
    order, so row order cannot identify which mount is visible when multiple rows
    share the longest matching pathname. Fail closed when stacked rows disagree on
    locality unless all rows are positively local or all rows are network mounts.
    """
    best_types: list[str] = []
    best_len = -1
    path_s = str(path.resolve()) if path.exists() else str(path)
    for mountpoint, fstype in entries:
        mount = mountpoint.rstrip("/") or mountpoint
        if not mount:
            continue
        if path_s == mount or path_s.startswith(mount.rstrip("/") + "/"):
            fs = fstype.lower()
            if len(mount) > best_len:
                best_types = [fs]
                best_len = len(mount)
            elif len(mount) == best_len:
                best_types.append(fs)
    if not best_types:
        return path_s, None
    unique = set(best_types)
    if len(unique) == 1:
        return path_s, best_types[0]
    if all(fs in _LOCAL_FS_TYPES for fs in unique):
        return path_s, best_types[-1]
    if all(_is_network_fs_type(fs) for fs in unique):
        return path_s, best_types[-1]
    return path_s, _UNVERIFIED_MOUNTS_FS_TYPE


def _fs_type_for_path(path: Path) -> str | None:
    """Return filesystem type for *path* from ``/proc/self/mounts`` or ``psutil``."""
    for _ in range(_MOUNTS_SCAN_MAX_ATTEMPTS):
        generation: int | None = None
        raw_mounts: bytes | None = None
        key: tuple[str, int] | None = None
        file_dev: int | None = None
        with _MOUNTS_LOCK:
            generation = _mounts_generation_now()
            file_meta = _stat_regular_file(path)
            if file_meta is not None:
                key, file_dev = file_meta
            if key is not None and file_dev is not None and generation is not None:
                cached = _FILE_FS_TYPES.get(key)
                if cached is not None and cached[0] == file_dev:
                    return cached[1]
            if generation is not None:
                if _mounts_watch is None:
                    _FILE_FS_TYPES.clear()
                    generation = None
                else:
                    try:
                        raw_mounts = _read_mounts_fd(_mounts_watch)
                    except OSError:
                        _close_mounts_watch()
                        _FILE_FS_TYPES.clear()
                        generation = None

        if raw_mounts is None:
            psutil_entries = _read_psutil_mounts()
            if psutil_entries is None:
                return None
            _, best = _match_mount_fs_type(path, psutil_entries)
            return best

        entries = _parse_proc_mounts(raw_mounts)
        path_s, best = _match_mount_fs_type(path, entries)
        with _MOUNTS_LOCK:
            if _mounts_generation_now() != generation:
                continue  # Mount table changed during scan; discard and retry.
            post_meta = _stat_regular_file(path) if key is not None else None
            if key is not None and (post_meta != (key, file_dev) or key[0] != path_s):
                continue  # File or mount identity changed during scan; discard and retry.
            if (
                key is not None
                and file_dev is not None
                and best
                and best != _UNVERIFIED_MOUNTS_FS_TYPE
            ):
                if len(_FILE_FS_TYPES) >= _FILE_FS_TYPES_MAX:
                    _FILE_FS_TYPES.clear()
                _FILE_FS_TYPES[key] = (file_dev, best)
        return best
    return _UNVERIFIED_MOUNTS_FS_TYPE


def is_network_filesystem_path(path: Path) -> bool:
    """True when *path* is on SMB/network storage or a conventional share path."""
    if _path_looks_like_network(path):
        return True
    fs_type = _fs_type_for_path(path)
    if fs_type is None:
        return False
    if fs_type == _UNVERIFIED_MOUNTS_FS_TYPE:
        return True
    return _is_network_fs_type(fs_type)


StoreId = Literal["sources", "vesum", "lexdata"]

# Logical store -> (filename under the primary checkout's data/, env override).
# The one mapping every admitted store comes from; lexdata is the derived
# lexical store written only by scripts/lexdata/build_store.py.
STORE_FILES: Mapping[str, tuple[str, str]] = MappingProxyType({
    "sources": ("sources.db", ENV_SOURCES_DB),
    "vesum": ("vesum.db", ENV_VESUM_DB),
    "lexdata": ("lexdata.db", ENV_LEXDATA_DB),
})


@dataclass(frozen=True)
class StoreBinding:
    """Validated local read input; open with readonly_sqlite.open_readonly."""

    store: StoreId
    path: Path
    access_mode: Literal["read"] = "read"
    provenance: str = "injected"


@dataclass(frozen=True)
class StoreRefusal:
    """Unavailable input. Deliberately carries no path, even for diagnostics."""

    store: StoreId
    reason: str


@dataclass(frozen=True)
class ExplicitStoreWriteTarget:
    """Unvalidated input, never a read binding or permission to mutate a store."""

    location: str | Path
    role: Literal["active", "staging", "shadow"] = "active"


@dataclass(frozen=True)
class _PreparedStoreWriteTarget(ExplicitStoreWriteTarget):
    provenance: str = "explicit"
    environment: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class WriteStoreBinding:
    """A write location; a live Sources binding is valid only during its lock."""

    store: StoreId
    path: Path
    intent: Literal["update", "create"]
    operation: Literal["sqlite", "replace"]
    role: Literal["active", "staging", "shadow"]
    provenance: str
    sqlite_uri: str | None
    access_mode: Literal["write"] = "write"


def unavailable_store_path(store: StoreId) -> Path:
    """Import-safe compatibility value, refused by both store boundaries."""
    if store not in STORE_FILES:
        raise ValueError("unsupported logical store")
    return Path("/__learn_ukrainian_unavailable_store__") / store


def _store_locality(path: Path) -> Literal["local", "network", "unknown"]:
    """Require filesystem evidence; legacy best-effort detection is unchanged."""
    if _path_looks_like_network(path):
        return "network"
    fs_type = _fs_type_for_path(path)
    if not fs_type or fs_type == _UNVERIFIED_MOUNTS_FS_TYPE:
        return "unknown"
    if _is_network_fs_type(fs_type):
        return "network"
    # Only positively identified local filesystems qualify. Unrecognized FUSE,
    # distributed, or provider filesystems remain unknown.
    if fs_type in _LOCAL_FS_TYPES:
        return "local"
    return "unknown"


def store_locality(path: Path) -> Literal["local", "network", "unknown"]:
    """Public locality check for store writers; only ``"local"`` is admissible."""
    return _store_locality(path)


# --- Sources store selector (generations are published by lu_machinery/storage/generations.py) ---

GENERATIONS_DIRNAME = "sources-generations"
SELECTOR_NAME = "sources.db"
STAGING_NAME_PREFIX = ".sources-staging."
_GENERATION_NAME = re.compile(r"sources\.\d{8}T\d{6}Z-[0-9a-f]{12}\.db")
_STAGE_NAME = re.compile(r"\.sources-staging\.[0-9a-f]{16}\.db")

StoreKind = Literal["selector", "generation", "stage", "legacy_live", "alias", "other"]
Layout = Literal["selector", "legacy_file", "missing"]


def is_generation_name(name: str) -> bool:
    return bool(_GENERATION_NAME.fullmatch(name))


def is_stage_name(name: str) -> bool:
    return bool(_STAGE_NAME.fullmatch(name))


@dataclass(frozen=True)
class SelectorState:
    """What a selector path is right now; ``generation`` is the file it selects."""

    layout: Layout | Literal["invalid"]
    reason: str
    generation: Path | None = None


def inspect_selector(selector: Path) -> SelectorState:
    """Classify the selector without following anything outside the generation directory."""
    try:
        info = selector.lstat()
    except FileNotFoundError:
        return SelectorState("missing", "selector_missing")
    if stat.S_ISREG(info.st_mode):
        return SelectorState("legacy_file", "regular_file", selector)
    if not stat.S_ISLNK(info.st_mode):
        return SelectorState("invalid", "selector_not_file_or_link")
    # The link text itself must be exact: no "./", doubled or trailing slashes.
    text = os.readlink(selector)
    prefix = f"{GENERATIONS_DIRNAME}/"
    name = text[len(prefix):] if text.startswith(prefix) else ""
    if not is_generation_name(name):
        return SelectorState("invalid", "selector_target_outside_generations")
    directory = selector.parent / GENERATIONS_DIRNAME
    try:
        if not stat.S_ISDIR(directory.lstat().st_mode):
            return SelectorState("invalid", "generations_dir_not_real_directory")
        target_info = (directory / name).lstat()
    except FileNotFoundError:
        return SelectorState("invalid", "selected_generation_missing")
    if not stat.S_ISREG(target_info.st_mode):
        return SelectorState("invalid", "selected_generation_not_regular_file")
    return SelectorState("selector", "selector", directory / name)


# Machinery binds one product per process (#100 R5): this cache keeps the first product_root().
@functools.cache
def live_store_path() -> Path:
    """The primary checkout's store path (selector, or the regular file before the bootstrap)."""
    return main_checkout_root(product_root()) / "data" / SELECTOR_NAME


@dataclass(frozen=True)
class StoreRef:
    """Whether a path names the Sources store; ``lock_dir`` holds its writer lock."""

    kind: StoreKind
    selector: Path | None = None
    lock_dir: Path | None = None


def store_kind(path: str | os.PathLike[str]) -> StoreRef:
    """Say whether ``path`` names the Sources store.

    A selector is a link named ``sources.db`` whose text starts with the
    generation directory. A generation is any path that resolves into a
    generation directory (a differently named link to one included). A stage is
    a ``.sources-staging.<16 hex>.db`` file whose sibling ``sources.db`` is a
    selector. Before the bootstrap the store is the primary checkout's regular
    ``data/sources.db``.

    A hard link is another name of the same file, which no name check can see.
    A regular file with more than one link takes the kind of the store file
    that shares its inode in a known store (the path's own directory, the
    primary checkout's store, or the ``LU_SOURCES_DB`` one). Another store's
    files cannot be enumerated from the alias, so an unmatched multiply linked
    file is ``alias``: no write boundary accepts it. Every other path
    (fixtures, temporary builds) is ``other``.
    """
    raw = Path(os.path.abspath(os.fspath(path)))
    try:
        if raw.name == SELECTOR_NAME and raw.is_symlink():
            parts = PurePosixPath(os.readlink(raw)).parts
            if parts and parts[0] == GENERATIONS_DIRNAME:
                return StoreRef("selector", raw, raw.parent)
        resolved = raw.resolve()
    except (OSError, RuntimeError, ValueError):
        return StoreRef("other")
    if resolved.parent.name == GENERATIONS_DIRNAME and is_generation_name(resolved.name):
        return StoreRef("generation", None, resolved.parent.parent)
    if is_stage_name(resolved.name):
        sibling = raw.parent / SELECTOR_NAME if is_stage_name(raw.name) and not raw.is_symlink() else resolved.parent / SELECTOR_NAME
        if _names_selector(sibling):
            return StoreRef("stage", sibling, sibling.parent)
    live: Path | None = None
    try:
        live = live_store_path()
        if resolved == live.resolve() and live.is_file() and not live.is_symlink():
            return StoreRef("legacy_live", live, live.parent)
    except (OSError, RuntimeError, ValueError):
        live = None
    try:
        return _linked_store_ref(raw, resolved, live) or StoreRef("other")
    except (OSError, RuntimeError, ValueError):
        # A multiply linked file whose link count or peers cannot be read is not admitted.
        return StoreRef("alias")


def _linked_store_ref(raw: Path, resolved: Path, live: Path | None) -> StoreRef | None:
    """For a multiply linked regular file, the store file sharing its inode, else ``alias``.

    ``None`` for a missing path, a non-regular file or a file with one link.
    """
    try:
        info = resolved.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink < 2:
        return None
    identity = (info.st_dev, info.st_ino)

    def same(entry: os.DirEntry[str]) -> bool:
        if entry.inode() != info.st_ino:
            return False
        peer = entry.stat(follow_symlinks=False)
        return stat.S_ISREG(peer.st_mode) and (peer.st_dev, peer.st_ino) == identity

    if live is not None and os.path.lexists(live):
        peer = live.lstat()
        if stat.S_ISREG(peer.st_mode) and (peer.st_dev, peer.st_ino) == identity:
            return StoreRef("legacy_live", live, live.parent)
    data_dirs = [raw.parent, resolved.parent]
    if live is not None:
        data_dirs.append(live.parent)
    configured = os.environ.get(ENV_SOURCES_DB, "")
    if os.path.isabs(configured):
        data_dirs.append(Path(configured).parent)
    for data_dir in dict.fromkeys(data_dirs):
        generations = data_dir / GENERATIONS_DIRNAME
        if generations.is_dir():
            with os.scandir(generations) as entries:
                if any(is_generation_name(entry.name) and same(entry) for entry in entries):
                    return StoreRef("generation", None, data_dir)
        selector = data_dir / SELECTOR_NAME
        if _names_selector(selector):
            with os.scandir(data_dir) as entries:
                if any(is_stage_name(entry.name) and same(entry) for entry in entries):
                    return StoreRef("stage", selector, data_dir)
    return StoreRef("alias")


def store_data_dir(path: str | os.PathLike[str]) -> Path:
    """The directory that holds the Sources store ``path`` names.

    The live store is a selector link into ``sources-generations/``, and callers
    often hold the already-followed generation path. Either way the store's
    directory is the selector's, never the generation directory, so nothing derived
    from it (a cache, a lock, a backup, a repository root) lands inside the
    generations. Any other path (a fixture or staged copy) keeps its own parent.
    """
    ref = store_kind(path)
    if ref.lock_dir is not None:
        return ref.lock_dir.resolve()
    return Path(path).resolve().parent


def _names_selector(path: Path) -> bool:
    """True for a symlink whose text points into a Sources generation directory."""
    if not path.is_symlink():
        return False
    parts = PurePosixPath(os.readlink(path)).parts
    return bool(parts) and parts[0] == GENERATIONS_DIRNAME


def resolve_store(
    store: StoreId,
    repository_root: Path | None = None,
    *,
    binding: StoreBinding | None = None,
    env: Mapping[str, str] | None = None,
) -> StoreBinding | StoreRefusal:
    """Resolve at call time: injected read binding, override, primary store.

    Invalid explicit inputs never fall back. A store in the calling linked
    worktree is refused even if an explicit input would otherwise be usable.
    No connections, files, or directories are created by resolution.
    """
    if store not in STORE_FILES:
        raise ValueError("unsupported logical store")
    try:
        root = default_repository_root(repository_root).resolve()
        primary = main_checkout_root(root).resolve()
        filename, key = STORE_FILES[store]
        own = root / "data" / filename
        if root != primary and (own.exists() or own.is_symlink()):
            return StoreRefusal(store, "worktree_local_store")
        environ = os.environ if env is None else env
        if binding is not None:
            if binding.store != store or binding.access_mode != "read":
                return StoreRefusal(store, "invalid_binding")
            raw = str(binding.path)
            provenance = "injected"
        elif key in environ:
            raw = environ[key]
            provenance = key
        else:
            raw = str(primary / "data" / filename)
            provenance = "primary_checkout"
        if not raw.strip():
            return StoreRefusal(store, "empty_override")
        if raw.lower().startswith("file:"):
            return StoreRefusal(store, "uri_override")
        path = Path(raw)
        if not path.is_absolute():
            return StoreRefusal(store, "relative_override")
        if store == "sources" and (provenance == "primary_checkout" or _names_selector(path)):
            # The primary store is a regular file (before the bootstrap) or a
            # selector confined to its generation directory, never another link.
            state = inspect_selector(path)
            if state.layout == "missing":
                return StoreRefusal(store, "store_missing")
            if state.layout == "invalid":
                return StoreRefusal(store, state.reason)
        path = path.resolve(strict=True)
        if not path.is_file():
            return StoreRefusal(store, "not_a_file")
        locality = _store_locality(path)
        if locality != "local":
            return StoreRefusal(store, f"locality_{locality}")
        return StoreBinding(store, path, provenance=provenance)
    except FileNotFoundError:
        return StoreRefusal(store, "store_missing")
    except (OSError, RuntimeError, ValueError):
        return StoreRefusal(store, "store_unavailable")


def _is_worktree_store_slot(path: Path, primary: Path) -> bool:
    if path.name not in {STORE_FILES["sources"][0], STORE_FILES["vesum"][0]} or path.parent.name != "data":
        return False
    root = path.parent.parent
    return root != primary and os.path.lexists(root / ".git")


def _validate_write_candidate(
    store: StoreId, path: Path, primary: Path, role: str, intent: str, operation: str,
    environment: Mapping[str, str], *, final: bool,
) -> Path | StoreRefusal:
    """Validate an already constructed candidate; never open or modify it."""
    def refuse(reason: str) -> StoreRefusal:
        return StoreRefusal(store, reason)
    if path == unavailable_store_path(store):
        return refuse("store_missing")
    if _is_worktree_store_slot(path, primary):
        return refuse("worktree_local_store")
    if operation == "replace" and path.is_symlink():
        return refuse("symlink_replace_target")
    parent = path.parent.resolve(strict=True)
    if not parent.is_dir():
        return refuse("parent_missing")
    resolved = parent / path.name
    if _is_worktree_store_slot(resolved, primary):
        return refuse("worktree_local_store")
    locality = _store_locality(parent)
    if locality != "local":
        return refuse(f"locality_{locality}")
    if role != "active":
        # Include absent slots, invalid selectors, configured stores and historical
        # generations. Changing a role cannot turn a live store into an output.
        for filename, key in (STORE_FILES["sources"], STORE_FILES["vesum"]):
            canonical = primary / "data" / filename
            active = [canonical]
            if key in environment:
                raw = environment[key]
                if not raw.strip():
                    return refuse("empty_override")
                if raw.lower().startswith("file:"):
                    return refuse("uri_override")
                configured = Path(raw)
                if not configured.is_absolute():
                    return refuse("relative_override")
                if not configured.exists():
                    return refuse("store_missing")
                if not configured.is_file():
                    return refuse("not_a_file")
                if key == ENV_SOURCES_DB and _names_selector(configured):
                    state = inspect_selector(configured)
                    if state.layout != "selector":
                        return refuse(state.reason)
                active.append(configured)
            for live in active:
                if path == live or resolved == live or path.resolve() == live.resolve():
                    return refuse("target_is_active_store")
                if live.exists() and path.exists() and path.samefile(live):
                    return refuse("target_is_active_store")
                if filename == STORE_FILES["sources"][0] and path.exists():
                    live_target = live.resolve()
                    generation_dirs = [live.parent / GENERATIONS_DIRNAME]
                    if is_generation_name(live.name):
                        generation_dirs.append(live.parent)
                    if is_generation_name(live_target.name):
                        generation_dirs.append(live_target.parent)
                    for generation_dir in dict.fromkeys(generation_dirs):
                        try:
                            generations = tuple(generation_dir.iterdir())
                        except FileNotFoundError:
                            continue
                        for generation in generations:
                            if is_generation_name(generation.name) and path.samefile(generation):
                                return refuse("target_is_active_store")
                    try:
                        siblings = tuple(live.parent.iterdir())
                    except FileNotFoundError:
                        siblings = ()
                    for entry in siblings:
                        if is_stage_name(entry.name) and path.samefile(entry):
                            return refuse("target_is_active_store")
                if live.exists() and _store_locality(live.resolve()) != "local":
                    return refuse("locality_" + _store_locality(live.resolve()))
        if (
            GENERATIONS_DIRNAME in resolved.parts
            or GENERATIONS_DIRNAME in path.resolve().parts
            or is_stage_name(resolved.name)
            or is_stage_name(path.resolve().name)
        ):
            return refuse("target_is_active_store")
    if path.is_symlink() and not path.exists():
        return refuse("store_missing")
    if not path.exists():
        return resolved if intent == "create" else refuse("store_missing")
    # Preflight does not select a generation for the caller. That decision is
    # made only by resolve_store_for_write, after store_writer has acquired it.
    if not final and store == "sources" and _names_selector(path):
        locality = _store_locality(path)
        if locality != "local":
            return refuse(f"locality_{locality}")
        return path
    resolved = path.resolve(strict=True)
    if _is_worktree_store_slot(resolved, primary):
        return refuse("worktree_local_store")
    if not resolved.is_file():
        return refuse("not_a_file")
    locality = _store_locality(resolved)
    if locality != "local":
        return refuse(f"locality_{locality}")
    return resolved


def _prepare_store_write_target(
    store: StoreId, repository_root: Path | None = None, *,
    intent: Literal["update", "create"], operation: Literal["sqlite", "replace"] = "sqlite",
    target: ExplicitStoreWriteTarget | None = None, env: Mapping[str, str] | None = None,
) -> ExplicitStoreWriteTarget | StoreRefusal:
    """Freeze selection and provenance before locking, without selecting a generation."""
    if store not in STORE_FILES:
        raise ValueError("unsupported logical store")
    if store == "lexdata":
        return StoreRefusal(store, "unsupported_write_store")
    if target is not None and not isinstance(target, ExplicitStoreWriteTarget):
        return StoreRefusal(store, "invalid_binding" if isinstance(target, (StoreBinding, WriteStoreBinding))
                            else "invalid_target")
    if intent not in {"update", "create"} or operation not in {"sqlite", "replace"}:
        return StoreRefusal(store, "invalid_target")
    role = target.role if target is not None else "active"
    if role not in {"active", "staging", "shadow"}:
        return StoreRefusal(store, "invalid_target")
    if store == "sources" and operation == "replace":
        return StoreRefusal(store, "sources_replace_forbidden")
    if role == "staging" and operation == "replace":
        return StoreRefusal(store, "invalid_target")
    try:
        root = default_repository_root(repository_root).resolve()
        primary = main_checkout_root(root).resolve()
        filename, key = STORE_FILES[store]
        own = root / "data" / filename
        if root != primary and os.path.lexists(own):
            return StoreRefusal(store, "worktree_local_store")
        if isinstance(target, _PreparedStoreWriteTarget):
            environment = dict(target.environment)
            raw, provenance = str(target.location), target.provenance
        else:
            environment = dict(os.environ if env is None else env)
            if target is not None:
                raw, provenance = str(target.location), "explicit"
            elif key in environment:
                raw, provenance = environment[key], key
            else:
                raw, provenance = str(primary / "data" / filename), "primary_checkout"
        if not raw.strip():
            return StoreRefusal(store, "empty_override")
        if raw.lower().startswith("file:"):
            return StoreRefusal(store, "uri_override")
        path = Path(raw)
        if ".." in path.parts:
            return StoreRefusal(store, "invalid_target")
        if not path.is_absolute():
            if role == "active" or provenance != "explicit":
                return StoreRefusal(store, "relative_override")
            path = root / path
        if _is_worktree_store_slot(path, primary) or _is_worktree_store_slot(path.parent.resolve() / path.name, primary):
            return StoreRefusal(store, "worktree_local_store")
        if role == "active" and intent == "create":
            return StoreRefusal(store, f"active_{store}_create_forbidden")
        checked = _validate_write_candidate(store, path, primary, role, intent, operation, environment, final=False)
        if isinstance(checked, StoreRefusal):
            return checked
        return _PreparedStoreWriteTarget(path, role, provenance,
                                         tuple((key, environment[key]) for _, key in STORE_FILES.values()
                                               if key in environment))
    except FileNotFoundError:
        return StoreRefusal(store, "parent_missing")
    except (OSError, RuntimeError, ValueError):
        return StoreRefusal(store, "store_unavailable")


def resolve_store_for_write(
    store: StoreId, repository_root: Path | None = None, *,
    intent: Literal["update", "create"], operation: Literal["sqlite", "replace"] = "sqlite",
    target: ExplicitStoreWriteTarget | None = None, env: Mapping[str, str] | None = None,
) -> WriteStoreBinding | StoreRefusal:
    """Resolve a write location without connection or mutation; Sources needs its owner's lock."""
    prepared = _prepare_store_write_target(store, repository_root, intent=intent, operation=operation,
                                          target=target, env=env)
    if isinstance(prepared, StoreRefusal):
        return prepared
    assert isinstance(prepared, _PreparedStoreWriteTarget)
    try:
        path = Path(prepared.location)
        primary = main_checkout_root(default_repository_root(repository_root).resolve()).resolve()
        if store != "sources":
            # Another store's target is never a Sources store file, under any name.
            other_ref = store_kind(path)
            if other_ref.kind == "alias":
                return StoreRefusal(store, "store_alias")
            if other_ref.kind != "other":
                return StoreRefusal(store, "target_is_active_store")
        if store == "sources":
            from lu_machinery.lib.readonly_sqlite import (
                inherited_store_writer,
                registered_store_writer,
                writable_store_refusal,
            )

            ref = store_kind(path)
            requires_lock = (prepared.provenance == "primary_checkout"
                             or path == primary / "data" / STORE_FILES["sources"][0]
                             or _names_selector(path))
            if requires_lock and (ref.kind not in {"selector", "legacy_live"}
                                  or ref.selector != path or ref.lock_dir != path.parent):
                return StoreRefusal(store, "store_unavailable")
            if ref.kind == "generation":
                return StoreRefusal(store, "generation_named_directly")
            if ref.kind == "alias":
                return StoreRefusal(store, "store_alias")
            if requires_lock or ref.kind in {"selector", "legacy_live", "stage"}:
                if ref.lock_dir is None:
                    return StoreRefusal(store, "writer_lock_not_held")
                registered = registered_store_writer(ref.lock_dir)
                if registered is not None:
                    selector = registered.selector
                    stage = registered.stage
                else:
                    inherited = inherited_store_writer(ref.lock_dir)
                    if inherited is None:
                        return StoreRefusal(store, "writer_lock_not_held")
                    selector = inherited.selector
                    stage = inherited.stage
                if ref.kind == "stage":
                    if reason := writable_store_refusal(path):
                        return StoreRefusal(store, reason)
                else:
                    if Path(os.path.abspath(selector)) != Path(os.path.abspath(path)):
                        return StoreRefusal(store, "not_selected_generation")
                    state = inspect_selector(path)
                    if state.layout not in {"selector", "legacy_file"}:
                        return StoreRefusal(store, state.reason)
                    if stage is None:
                        return StoreRefusal(store, "selected_generation_immutable")
                    if reason := writable_store_refusal(stage):
                        return StoreRefusal(store, reason)
                    path = stage
        checked = _validate_write_candidate(store, path, primary, prepared.role, intent, operation,
                                            dict(prepared.environment), final=True)
        if isinstance(checked, StoreRefusal):
            return checked
        uri = checked.as_uri() + ("?mode=rwc" if intent == "create" else "?mode=rw")
        return WriteStoreBinding(store, checked, intent, operation, prepared.role, prepared.provenance,
                                 uri if operation == "sqlite" else None)
    except FileNotFoundError:
        return StoreRefusal(store, "store_missing")
    except (OSError, RuntimeError, ValueError):
        return StoreRefusal(store, "store_unavailable")


def resolve_active_sources_db(
    repository_root: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    refuse_network: bool = True,
) -> ActiveDatabaseResolution:
    """Resolve the active sources.db path; refuse network/SMB locations."""
    environ = os.environ if env is None else env
    root = default_repository_root(repository_root)
    override = environ.get(ENV_SOURCES_DB)
    if override:
        path = Path(override).expanduser()
        if refuse_network and is_network_filesystem_path(path):
            local = root / "data" / "sources.db"
            return ActiveDatabaseResolution(
                path=local,
                exists=local.is_file(),
                is_local=True,
                refused_network=True,
                reason="refused_network_sources_db_override",
            )
        return ActiveDatabaseResolution(
            path=path,
            exists=path.is_file(),
            is_local=not is_network_filesystem_path(path),
            refused_network=False,
            reason="LU_SOURCES_DB",
            **_database_facts(path),
        )

    path = root / "data" / "sources.db"
    network = is_network_filesystem_path(path)
    if refuse_network and network:
        return ActiveDatabaseResolution(
            path=path,
            exists=False,
            is_local=False,
            refused_network=True,
            reason="repository_data_on_network_filesystem",
        )
    return ActiveDatabaseResolution(
        path=path,
        exists=path.is_file(),
        is_local=not network,
        refused_network=False,
        reason="repository_local_data_sources_db",
        **_database_facts(path),
    )


def require_local_active_sources_db(
    repository_root: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Return the active DB path or raise if a network location was requested."""
    result = resolve_active_sources_db(repository_root, env=env, refuse_network=True)
    if result.refused_network:
        raise ActiveDatabaseNetworkError(
            "Active sources.db must remain on local storage; "
            f"refused network path ({result.reason}). Use repository data/sources.db."
        )
    return result.path


def _entry_is_dataless(path: Path) -> bool | None:
    """Return True/False when dataless state is known; None when unknown.

    Uses ``st_flags & UF_DATALESS`` on macOS when available. Never opens the
    file for reading (which could trigger File Provider materialization).
    """
    try:
        st = path.lstat()
    except OSError:
        return None
    flags = getattr(st, "st_flags", None)
    if flags is None:
        return None
    return bool(flags & _UF_DATALESS)


def report_mac_cache(
    bulk: BulkRootResolution,
    *,
    max_entries: int = 200,
) -> MacCacheReport:
    """Report materialized vs dataless state without materializing files."""
    instruction = (
        "In Finder, select cloud-only items under the Drive project folder, "
        "then File → Remove Download. Do not run unsupported eviction CLIs; "
        "do not delete cloud objects or the SMB mirror."
    )
    if not bulk.available or bulk.path is None:
        return MacCacheReport(
            applicable=False,
            bulk_source=bulk.source,
            sampled_entries=0,
            local_or_unknown=0,
            dataless_or_cloud_only=0,
            reason="bulk_root_unavailable",
            remove_download_instruction=instruction,
        )
    if bulk.source not in {"gdrive", "override"}:
        return MacCacheReport(
            applicable=False,
            bulk_source=bulk.source,
            sampled_entries=0,
            local_or_unknown=0,
            dataless_or_cloud_only=0,
            reason="cache_report_applies_to_gdrive_file_provider_paths",
            remove_download_instruction=instruction,
        )

    sampled = 0
    localish = 0
    dataless = 0
    root = bulk.path
    try:
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            # Do not descend into huge trees beyond the sample budget.
            dirnames.sort()
            filenames.sort()
            for name in filenames:
                if sampled >= max_entries:
                    break
                entry = Path(dirpath) / name
                sampled += 1
                state = _entry_is_dataless(entry)
                if state is True:
                    dataless += 1
                else:
                    # False or unknown — report as local_or_unknown (never open).
                    localish += 1
            if sampled >= max_entries:
                break
    except OSError as exc:
        return MacCacheReport(
            applicable=True,
            bulk_source=bulk.source,
            sampled_entries=sampled,
            local_or_unknown=localish,
            dataless_or_cloud_only=dataless,
            reason=f"walk_error:{exc.__class__.__name__}",
            remove_download_instruction=instruction,
        )

    return MacCacheReport(
        applicable=True,
        bulk_source=bulk.source,
        sampled_entries=sampled,
        local_or_unknown=localish,
        dataless_or_cloud_only=dataless,
        reason="read_only_dataless_flag_sample",
        remove_download_instruction=instruction,
    )


def resolve_topology(
    repository_root: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    smb_candidates: Iterable[Path] | None = None,
    drive_candidates: Iterable[Path] | None = None,
) -> TopologyStatus:
    """Build a full read-only topology status object."""
    root = default_repository_root(repository_root)
    active = resolve_active_sources_db(root, env=env)
    bulk = resolve_bulk_root(
        env=env,
        home=home,
        smb_candidates=smb_candidates,
        drive_candidates=drive_candidates,
    )
    cache = report_mac_cache(bulk)
    notes = [
        "Active SQLite remains repository-local; Sources MCP is unaffected by SMB outage.",
        "Bulk consumers prefer marker-valid SMB, then marker-valid Google Drive.",
        "Windows maintenance uses rclone copy (never sync) on local NTFS only.",
        "Mac cache is report-only; use Finder Remove Download for eviction.",
    ]
    return TopologyStatus(
        schema="storage-topology.status.v1",
        repository_root=str(root),
        active_database=active,
        bulk_root=bulk,
        mac_cache=cache,
        notes=tuple(notes),
    )


def unresolved_bulk_placeholder() -> Path:
    """Non-existent placeholder path for import-safe GDRIVE_DATA fallbacks."""
    return (
        Path.home()
        / "Library"
        / "CloudStorage"
        / "GoogleDrive-UNSET"
        / "My Drive"
        / "Projects"
        / BULK_LEAF_NAME
    )

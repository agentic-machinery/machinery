"""Task-record persistence and where legacy records live: the hot directory and its archive (#8625).

``batch_state/tasks/*.json`` is the hot directory. Dispatch, the worktree claim
scan, reapers and every active view read it. ``scripts/orchestration/
stale_task_records.py archive`` moves old terminal records, with their
``.result`` and ``.snapshots`` sidecars, into ``batch_state/tasks/archive/``.

Readers pick one of three contracts:

* **active** views (running, queued, ``needs_finalize``, claims) read the hot
  directory only: an archived record is terminal and claims nothing;
* **by-id** readers use :func:`locate_task_record`, which falls back to the
  archive when the hot record is missing;
* **historical** readers (listings, totals, metrics, lookback reports) call
  :func:`iter_task_records` with ``include_archive=True``, or state in their
  output that their history is bounded to the hot directory.

Readers remain stdlib-only; writers load cause and dispatcher support lazily.
"""

from __future__ import annotations

import atexit
import errno
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import stat
import threading
import time
import uuid
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.common.task_store_paths import NonRegularTaskFile, collector_task_batch

# Deepest JSON this module reads (json_depth): dispatcher task records.
_JSON_MAX_DEPTH = 128
# The stdlib decoder's own constant values: it reuses one NaN object, so an unchanged record that
# holds NaN still compares equal across reads (a fresh float("nan") never equals itself).
_JSON_CONSTANTS: dict[str, Any] = {
    token: json_depth.loads(token, max_depth=1) for token in ("NaN", "Infinity", "-Infinity")
}

ARCHIVE_DIR_NAME = "archive"
REVIEW_TASK_FLAG_FIELDS = (
    "pr", "review_attempt", "require_review_verdict", "review_profile", "review_author_model", "review_risk",
)
# Lock-file inodes each thread holds through task_state_lock.
_HELD_TASK_LOCKS = threading.local()
_REDISPATCH_ARCHIVED_STEM_RE = re.compile(r"^(?P<base>.+)\.(?P<tag>\d{8}T\d{6}\d*Z(?:\.\d+)?)\.archived$")
# The task-id grammar dispatch enforces when it names a v2 record (scripts/dispatcher/store.record_path).
_V2_TASK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_LOG = logging.getLogger(__name__)
# Foreign-file fingerprints this process has already reported; scans repeat, the warning does not.
_ForeignFingerprint = tuple[str, int, int]
_REPORTED_FOREIGN: set[_ForeignFingerprint] = set()
_REPORTED_FOREIGN_LIMIT = 65536
# Paths buffered until the directory scan that read them finishes, then one warning.
# Each path keeps every fingerprint seen before that warning, and is counted once.
_PendingForeign = tuple[bool, list[_ForeignFingerprint]]
_PENDING_FOREIGN: dict[str, _PendingForeign] = {}
_FOREIGN_LOCK = threading.Lock()
# How many iter_task_records scans are open. Zero means a single-file read, which warns immediately.
_SCAN_DEPTH = 0
# Example names in the one summary line. Names outside the families below are chosen first.
_FOREIGN_EXAMPLE_LIMIT = 3
# A known routing or closeout-state name is that word, then .json, or one
# hyphen and an ASCII word, then .json. A longer, dotted or continued suffix
# is a different kind and stays in the sample.
_FOREIGN_HYPHEN_TAIL = r"(?:-[A-Za-z0-9]+)?\.json\Z"
# Families short-lived readers already find beside task records (review-loop and closeout state).
# A name that matches none of these is unexpected: the summary names it ahead of the families.
_ROUTINE_FOREIGN_KINDS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("review-state", re.compile(r".*\.review-state\.json\Z")),
    ("resolver", re.compile(r".*\.resolver\.json\Z")),
    ("routing", re.compile(r".*\.routing" + _FOREIGN_HYPHEN_TAIL)),
    ("ac-policy", re.compile(r".*\.ac-policy\.json\Z")),
    ("closeout-state", re.compile(r".*\.closeout-state" + _FOREIGN_HYPHEN_TAIL)),
)
# Literal suffixes of files and directories the dispatcher writes beside ``<task_id>.json``.
# Each string is the suffix that writer passes to ``Path.with_suffix`` or appends to the task id,
# not a pattern. A record name ``<task_id>.json`` matches one only when the id itself ends in
# ``.write-boundary``, ``.sandbox`` or ``.tool-results``, which is another task's receipt name.
_DISPATCHER_SIDECAR_SUFFIXES = (
    ".write-boundary.json",  # dispatcher/write_boundary.py RECEIPT_SUFFIX
    ".sandbox.json",  # dispatcher/agy_sandbox.py RECEIPT_SUFFIX
    ".tool-results.json",  # dispatcher/agy_sandbox.py tool_results_file
    ".prompt",  # dispatcher/cli.py prompt path
    ".result",  # dispatcher/cli.py final_file
    ".json.lock",  # task_state_lock: path.suffix + ".lock"
    ".rules-core",  # dispatcher/runtime_context.py
    ".launch-prompt",  # dispatcher/runtime_context.py
    ".log",  # dispatcher/worker.py, write_boundary.py and providers/agy.py on final_file
    ".diag.prev",  # orchestration/task_record_causes.py rotated diagnostic
    ".diag",  # orchestration/task_record_causes.py
    ".snapshots",  # orchestration/stale_task_records.py _SNAPSHOT_SUFFIX
    ".inputs",  # dispatcher/runtime_context.py _OWN_RECORDS
    ".artifacts",  # dispatcher/worker.py cache directory
    ".evidence",  # dispatcher/worker.py cache directory
)


_JSON_SIDECAR_SUFFIXES = tuple(s for s in _DISPATCHER_SIDECAR_SUFFIXES if s.endswith(".json"))


def _is_dispatcher_sidecar(path: Path) -> bool:
    """Whether ``path`` is a sidecar the dispatcher writes beside a task record."""
    return path.name.endswith(_DISPATCHER_SIDECAR_SUFFIXES)


def _routine_kind(name: str) -> str | None:
    """The known sidecar family of ``name``, or None when the name is a different kind."""
    for kind, pattern in _ROUTINE_FOREIGN_KINDS:
        if pattern.fullmatch(name):
            return kind
    return None


def _foreign_kind(path: str) -> str:
    """Group example names so one family cannot fill every slot.

    Dotted suffixes use their last word, so ``AC-01.test-evidence`` and
    ``AC-02.test-evidence`` are one kind. A name with no dot uses the known
    family token when it ends in one (``*-ac-policy``), otherwise its last
    hyphen word. A different suffix still gets a slot.
    """
    name = Path(path).name
    routine = _routine_kind(name)
    if routine is not None:
        return routine
    if not name.endswith(".json"):
        return name
    stem = name[:-5]
    dot = stem.find(".")
    if dot == -1:
        for kind in sorted((item[0] for item in _ROUTINE_FOREIGN_KINDS), key=len, reverse=True):
            if stem == kind or stem.endswith("-" + kind):
                return kind
        return _foreign_stem_kind(stem, last_hyphen_word=True)
    tail = stem[dot + 1:]
    if "." in tail:
        tail = tail.rsplit(".", 1)[-1]
    return _foreign_stem_kind(tail, last_hyphen_word=False)


def _foreign_stem_kind(stem: str, *, last_hyphen_word: bool) -> str:
    """Drop a trailing number so ``loose-0`` and ``loose-1`` share one sample slot.

    A dotted suffix keeps the rest of its last word (``custom-tail``). A name
    with no dot still groups by its last hyphen word, as before.
    """
    while "-" in stem:
        head, _, word = stem.rpartition("-")
        if not word.isdigit() or not head:
            break
        stem = head
    if last_hyphen_word:
        return stem.rsplit("-", 1)[-1]
    return stem


def _foreign_summary(items: list[tuple[str, _PendingForeign]]) -> str:
    """One line: how many foreign files, how many are an unexpected kind, and a few names."""
    unexpected_n = sum(1 for _, (unexpected, _) in items if unexpected)
    ranked = sorted(
        ((not unexpected, _foreign_kind(path), path) for path, (unexpected, _) in items),
    )
    chosen: list[str] = []
    seen: set[str] = set()
    for _, kind, path in ranked:
        if kind in seen:
            continue
        seen.add(kind)
        chosen.append(path)
        if len(chosen) == _FOREIGN_EXAMPLE_LIMIT:
            break
    count = len(items)
    noun = "file" if count == 1 else "files"
    clause = f", {unexpected_n} unexpected" if unexpected_n else ""
    shown = ", ".join(repr(path) for path in chosen)
    return f"{count} non-record {noun}{clause}; examples: {shown}"


def _flush_foreign_reports(*, force: bool = False) -> None:
    """Emit at most one summary for foreign files buffered since the previous summary.

    A directory scan holds the buffer until it finishes, so one scan is one line.
    ``force`` is the process-exit backstop: a scan that is still open must not drop its line.
    """
    with _FOREIGN_LOCK:
        if not _PENDING_FOREIGN or (_SCAN_DEPTH != 0 and not force):
            return
        items = list(_PENDING_FOREIGN.items())
        _PENDING_FOREIGN.clear()
        for _, (_, fingerprints) in items:
            for fingerprint in fingerprints:
                if len(_REPORTED_FOREIGN) >= _REPORTED_FOREIGN_LIMIT:
                    _REPORTED_FOREIGN.clear()
                _REPORTED_FOREIGN.add(fingerprint)
        summary = _foreign_summary(items)
    # The summary is one logging argument, so a name cannot be read as a format string.
    _LOG.warning("NON_RECORD_FILE: %s", summary)


def _report_foreign(path: Path, raw: bytes) -> None:
    """Buffer one foreign file. A directory scan emits one summary when it finishes.

    Dispatcher sidecars are not foreign. A rewritten file is reported again. Every
    version of a path seen before the summary is remembered, so bytes the summary
    already covered do not warn a second time. Names that match no known sidecar
    family are unexpected and are listed first, so a new kind stays in the sample.
    Reads outside a scan are included in the next summary, or in the one line
    emitted at process exit.
    """
    if _is_dispatcher_sidecar(path):
        return
    fingerprint = (str(path), len(raw), hash(raw))
    with _FOREIGN_LOCK:
        if fingerprint in _REPORTED_FOREIGN:
            return
        current = _PENDING_FOREIGN.get(fingerprint[0])
        if current is None:
            _PENDING_FOREIGN[fingerprint[0]] = (_routine_kind(path.name) is None, [fingerprint])
            return
        if fingerprint in current[1]:
            return
        current[1].append(fingerprint)
    # A directory scan flushes when it ends. A read outside a scan stays buffered
    # until the next scan ends or the process exits, so a loop of single-file
    # reads is one line, not one line per file.


atexit.register(_flush_foreign_reports, force=True)


def parse_task_record(path: Path, raw: bytes, *, display_unknown_schema: bool = False) -> dict[str, Any] | None:
    """Distinguish records from sidecars without hiding damaged record claims.

    Only a strict JSON object or exactly ``[]`` can be foreign (``None``): the
    object classification below decides whether an object claims a run. Every
    other input raises ``ValueError``, so no reader can skip a file that may
    hold a record: text that is not JSON (bare record members, a truncated
    object), an empty, whitespace, BOM or NUL-only file (a crash can leave a
    record zero-filled), any other array or scalar (an array can hold a
    record), and an object that would be foreign but holds ``NaN`` or
    ``Infinity`` (not strict JSON). A record object holding one still parses:
    the dispatcher's writer can emit them, so refusing them here first would
    turn a writer quirk into a store-wide refusal (#1440).

    Dispatch writes an integer schema version and a task-id basename; legacy
    records may identify a run by filename and lifecycle fields alone. The v2
    basename and archive collision stamps follow the by-id naming contract.
    """
    constants: list[str] = []

    def constant(token: str) -> Any:
        constants.append(token)
        return _JSON_CONSTANTS[token]

    try:
        decoded = raw.decode("utf-8")
        record = json_depth.loads(decoded, max_depth=_JSON_MAX_DEPTH, parse_constant=constant)
    except RecursionError as exc:
        raise ValueError(f"task record {path} exceeds JSON parser nesting") from exc
    except ValueError as exc:
        if not isinstance(exc, UnicodeDecodeError) and all(ch.isspace() or ch in "\ufeff\x00" for ch in decoded):
            raise ValueError(f"task record {path} is empty") from None
        raise
    if not isinstance(record, dict):
        if record != []:
            raise ValueError(f"task record {path} is not a JSON object")
        _report_foreign(path, raw)
        return None
    parsed = classify_task_object(path, record, display_unknown_schema=display_unknown_schema)
    if parsed is None:
        if constants:
            raise ValueError(f"task record {path} holds non-JSON constant {constants[0]}")
        _report_foreign(path, raw)
    return parsed


def classify_task_object(
    path: Path, record: dict[str, Any], *, display_unknown_schema: bool = False
) -> dict[str, Any] | None:
    """Classify an already decoded JSON object read from ``path``, as :func:`parse_task_record` does.

    Returns the record, ``None`` for an object that makes no record claim, or raises the
    parser's refusals. It reports nothing: a reader that holds file bytes calls
    :func:`parse_task_record`, which also refuses text that is not strict JSON.
    """
    task_id = record.get("task_id")
    review_flagged = (any(record.get(name) not in (None, False, "", []) for name in REVIEW_TASK_FLAG_FIELDS)
                      or bool(record.get("review_mode") or record.get("type") == "review"))
    record_markers = (
        any(key in record for key in (
            "run_nonce", "worktree_path", "cwd", "acp_runtime_paths", "worktree_prep",
            "review_attempt", "review_contract", "worktree_branch", "branch", "authoring_review_admission",
            "parent_task_id", "parent_run_nonce",
        )) or ("agent" in record and "status" in record)
        # Review flags alone (a PR number, review mode or profile) also mark review tools' receipts:
        # closeout, landing-report, resolver and scope output. A legacy record that lacks a task_id
        # still names its repository, status or agent, as every run record does.
        or (review_flagged and any(key in record for key in ("task_id", "repository", "status", "agent")))
    )
    legacy = "schema_version" not in record and record_markers
    receipt = ("schema" in record and "schema_version" not in record
               and isinstance(task_id, str) and not candidate_task_record_names(task_id, (path.name,)))
    if (receipt and not legacy) or not (
        "task_id" in record or isinstance(record.get("schema_version"), int) or record_markers
    ):
        return None
    if "schema_version" in record and (type(record["schema_version"]) is not int
                                       or record["schema_version"] not in {1, 2}):
        if display_unknown_schema and type(record["schema_version"]) is int and record["schema_version"] > 2:
            # API visibility only: no unknown field can claim a live worker,
            # reviewer, repository, process, grant or result.
            return {"schema_version": record["schema_version"]}
        raise ValueError(f"task record {path} has invalid schema_version")
    if (("task_id" in record and (not isinstance(task_id, str) or not task_id))
            or (record.get("schema_version") == 2 and not isinstance(task_id, str))):
        raise ValueError(f"task record {path} has invalid task identity")
    if (record.get("schema_version") == 2 and isinstance(task_id, str)
            and not candidate_task_record_names(task_id, (path.name,))):
        raise TaskIdentityMismatch(path, record)
    return record


class TaskIdentityMismatch(ValueError):
    """A v2 record under a name dispatch never gives its task_id: a copy, or a renamed record.

    ``record`` is the decoded content, so a reader can tell a copy (its correctly named
    record exists) from a renamed or orphaned one. It is a ValueError, so every reader
    that does not ask refuses it exactly as before.
    """

    def __init__(self, path: Path, record: dict[str, Any]) -> None:
        super().__init__(f"task record {path} has invalid task identity")
        self.path = path
        self.record = record


def is_identical_copy(mismatch: TaskIdentityMismatch) -> bool:
    """Whether a misnamed record is exactly the record dispatch names for its task, in the same directory.

    True only when the correctly named record in that directory decodes to the same JSON as the
    misnamed file, key order aside; true and false never equal 1 and 0. A saved copy then adds no claim
    any reader scans for. There is no tolerance for a null, omitted or earlier field, so a copy saved
    mid-run, a forged or edited one, an orphan and a renamed record are all False and their reader
    refuses them.
    """
    record = mismatch.record
    named = task_record_path(mismatch.path.parent, record["task_id"])
    if named == mismatch.path:
        return False
    try:
        other = parse_task_record(named, read_regular_bytes(named))  # a FIFO at the name never blocks the scan
    except (OSError, ValueError):
        return False
    # Compare the JSON texts: dict equality would equate true with 1 and false with 0.
    return isinstance(other, dict) and json.dumps(other, sort_keys=True) == json.dumps(record, sort_keys=True)


def misnamed_record_refusal(path: Path) -> str:
    """Name a refused misnamed task file and say how to clear it."""
    return (
        f"misnamed file {path} in the task directory is not an exact copy of its named record; "
        "move it out of the task directory (for example into <task-id>.artifacts/)"
    )


def read_task_record(path: Path) -> dict[str, Any] | None:
    """Read a scan candidate; foreign files are reported, damaged records raise."""
    return parse_task_record(path, read_regular_bytes(path))


def read_regular_bytes(path: Path) -> bytes:
    """``path``'s bytes, opened without blocking.

    An entry that is not a regular file (a FIFO, a directory, a device) raises
    ``OSError`` before any byte is read (``IsADirectoryError`` for a directory,
    as ``open()`` reports it), so a reader neither blocks on it nor reads it as a record.
    """
    return _read_regular(path)


def _read_regular_with_stat(path: Path, identity: os.stat_result | None = None) -> tuple[bytes, os.stat_result]:
    """``read_regular_bytes`` paired with the opened descriptor's ``fstat``."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode):
            raise OSError(errno.EISDIR if stat.S_ISDIR(opened.st_mode) else errno.EINVAL, "not a regular file", str(path))
        if identity is not None and not os.path.samestat(identity, opened):
            raise FileNotFoundError(errno.ENOENT, "not the observed record file", str(path))
        chunks = []
        while chunk := os.read(descriptor, 1 << 16):
            chunks.append(chunk)
    finally:
        os.close(descriptor)
    return b"".join(chunks), opened


def _read_regular(path: Path, identity: os.stat_result | None = None) -> bytes:
    """``read_regular_bytes``; with ``identity``, an opened file that is not that same file raises ``FileNotFoundError``."""
    return _read_regular_with_stat(path, identity)[0]


def written_before(path: Path, cutoff: float | None) -> bool:
    """Whether ``path`` is a regular file whose content is older than ``cutoff`` (epoch seconds).

    Such a file names nothing that began at ``cutoff`` or later, whatever it holds: a reader looking for that
    need not open it. In the hot directory ``st_ctime`` proves it: the kernel sets it on every write, link and
    rename, and no call can set it back. The archiver's move renews it for a whole batch of old records but keeps
    their content and ``st_mtime``, the time of the last write, so that time decides in the archive. That holds
    because the archiver moves only readable, finished records and no writer of this package sets ``st_mtime``
    back; every later write or damage renews it. A link, a non-regular entry, an entry that cannot be examined and
    a missing ``cutoff`` prove nothing.
    """
    if cutoff is None:
        return False
    try:
        info = os.lstat(path)
    except OSError:
        return False
    written = info.st_mtime if path.parent.name == ARCHIVE_DIR_NAME else info.st_ctime
    return stat.S_ISREG(info.st_mode) and written < cutoff


def task_record_path(tasks_dir: Path, task_id: str) -> Path:
    """Return the task record path dispatch writes for ``task_id``."""
    safe = task_id.replace("/", "_").replace("\\", "_")
    return tasks_dir / f"{safe}.json"


def candidate_task_record_names(task_id: str, names: Iterable[str]) -> tuple[str, ...]:
    """Filter enumerated basenames using dispatch's recursive collision grammar.

    Names are locators only. The caller must check every matching file and its
    embedded identity; neither a safe stem nor its location proves a run.
    """
    target = task_record_path(Path(), task_id).stem
    result = []
    for name in names:
        if not name.endswith(".json"):
            continue
        stem = name[:-5]
        while True:
            if stem == target:
                result.append(name)
                break
            match = _REDISPATCH_ARCHIVED_STEM_RE.fullmatch(stem)
            if match is None:
                break
            stem = match["base"]
    return tuple(sorted(result))


def archived_task_record_path(tasks_dir: Path, task_id: str) -> Path:
    """Return where ``stale_task_records archive`` keeps ``task_id``'s record."""
    return task_record_path(tasks_dir / ARCHIVE_DIR_NAME, task_id)


def locate_task_record(tasks_dir: Path, task_id: str) -> Path | None:
    """Return ``task_id``'s record in the hot directory, else in the archive, else ``None``."""
    for path in (task_record_path(tasks_dir, task_id), archived_task_record_path(tasks_dir, task_id)):
        if path.is_file():
            return path
    return None


def read_task_record_bytes(path: Path, *, tasks_dir: Path) -> tuple[Path, bytes]:
    """Follow the observed file to its exact counterpart if an archive move removes its name."""
    observed = path.stat()
    try:
        return path, read_regular_bytes(path)
    except FileNotFoundError:
        archive = tasks_dir / ARCHIVE_DIR_NAME
        if path.parent == tasks_dir:
            counterpart = archive / path.name
        elif path.parent == archive:
            counterpart = tasks_dir / path.name
        else:
            raise
        with task_archive_lock(tasks_dir):
            return counterpart, _read_regular(counterpart, observed)


def read_task_record_bytes_with_stat(
    path: Path, *, tasks_dir: Path, observed: os.stat_result | None = None,
) -> tuple[Path, bytes, os.stat_result]:
    """Follow the observed file across an archive move and return its path, bytes and opened ``fstat``."""
    if observed is None:
        observed = path.stat()
    try:
        raw, opened = _read_regular_with_stat(path)
        return path, raw, opened
    except FileNotFoundError:
        archive = tasks_dir / ARCHIVE_DIR_NAME
        if path.parent == tasks_dir:
            counterpart = archive / path.name
        elif path.parent == archive:
            counterpart = tasks_dir / path.name
        else:
            raise
        with task_archive_lock(tasks_dir):
            raw, opened = _read_regular_with_stat(counterpart, observed)
            return counterpart, raw, opened


# An ISO-8601 UTC date-time as now() (+00:00) or Monitor (Z) writes it: ASCII digits, a T separator, at most
# microseconds. datetime.fromisoformat alone also accepts other separators and forms.
_UTC_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)")


def parse_utc_timestamp(value: object) -> datetime | None:
    """``value`` as an aware UTC datetime when it is exactly such a timestamp, else None."""
    if not isinstance(value, str) or not _UTC_TIMESTAMP.fullmatch(value):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:  # a field out of range, such as month 13
        return None


REFUSAL_STATUSES = frozenset({"failed", "rate_limited", "crashed"})


def display_status(record: Mapping[str, Any]) -> str | None:
    """Project a typed start refusal for reports only. Control decisions use the stored status."""
    status = record.get("status")
    if not isinstance(status, str) or status == "never_started":
        return None  # The display label alone is not a valid stored status.
    reason = record.get("never_started_reason")
    if status in REFUSAL_STATUSES and isinstance(reason, str):
        from lu_machinery.dispatcher.types import NEVER_STARTED, StartRefusal

        if reason in StartRefusal:
            return NEVER_STARTED
    return status


def with_display_status(record: dict[str, Any]) -> dict[str, Any]:
    """Status and wait replies retain the control status that existing clients retry on."""
    status = display_status(record)
    if status is not None and status != record.get("status"):
        return {**record, "display_status": status}
    return record


_TASK_INDEX_HEADER = "# task-index-v1"
_TASK_INDEX_DIR_NAME = "dispatcher-cache"
_TASK_INDEX_SETTLE_S = 2.0  # not-a-parameter: filesystem timestamp settle guard matching dispatch_admission
_TASK_INDEX_MIN_FILES = 64  # not-a-parameter: internal directory-size threshold for maintaining the index file
_TASK_INDEX_BAD_CHARS = re.compile(r"[\t\n\r\x00\ud800-\udfff]")
_TASK_INDEX_ACTIVE = frozenset({"spawning", "running"})
_TASK_INDEX_OPTIONAL_STR_FIELDS = (
    "mode",
    "repo",
    "repository",
    "repository_id",
    "worktree_branch",
    "publish_branch",
    "pinned_head",
    "started_at",
    "finished_at",
    "agent",
    "worktree_path",
)


@dataclass(frozen=True, slots=True)
class TaskIndexRow:
    """Stat-validated metadata for one settled, non-active regular task record."""

    name: str
    status: str
    task_id: str
    pr: int | None
    mode: str
    repo: str
    repository: str
    repository_id: str
    worktree_branch: str
    publish_branch: str
    pinned_head: str
    started_at: str
    finished_at: str
    agent: str
    worktree_path: str


def _stat_sig(st: os.stat_result) -> str:
    return f"{st.st_dev}:{st.st_ino}:{st.st_ctime_ns}:{st.st_mtime_ns}:{st.st_size}"


def _task_index_path(tasks_dir: Path, *, is_archive: bool) -> Path:
    """Stat-validated sorted index outside ``tasks_dir`` (never a ``*.json`` record)."""
    digest = hashlib.sha256(str(tasks_dir.resolve()).encode("utf-8")).hexdigest()[:16]
    scope = "archive" if is_archive else "hot"
    return tasks_dir.parent / _TASK_INDEX_DIR_NAME / f"task-index-v1-{scope}-{digest}.tsv"


def _has_bad_index_char(value: str) -> bool:
    return _TASK_INDEX_BAD_CHARS.search(value) is not None


def _encode_task_index_row(name: str, stat_sig: str, record: dict[str, Any]) -> str | None:
    """Encode a verified settled non-active task record; return None to keep a file uncached."""
    status = record.get("status")
    task_id = record.get("task_id")
    if (not isinstance(status, str) or not status or status in _TASK_INDEX_ACTIVE
            or not isinstance(task_id, str) or not task_id
            or _has_bad_index_char(name) or _has_bad_index_char(status) or _has_bad_index_char(task_id)):
        return None
    verdict = record.get("verdict_record")
    if isinstance(verdict, dict) and (verdict.get("state") == "pending" or verdict.get("told") is None):
        return None
    pr = record.get("pr")
    if pr is not None and type(pr) is not int:
        return None
    values = [name, stat_sig, status, task_id, "" if pr is None else str(pr)]
    for key in _TASK_INDEX_OPTIONAL_STR_FIELDS:
        raw = record.get(key)
        if raw is None:
            values.append("")
        elif isinstance(raw, str) and raw and not _has_bad_index_char(raw):
            values.append(raw)
        else:
            return None
    # The optional v1 tail lets list render settled records without opening their payloads.
    # An empty column means null, so keep unusual values on the original reader.
    extra = [record.get("model"), record.get("server")]
    compact = all(v is None or (isinstance(v, str) and v and not _has_bad_index_char(v)) for v in extra)
    if compact:
        values.extend(v or "" for v in extra)
    when = parse_utc_timestamp(record.get("finished_at") or record.get("started_at"))
    values.append(when.isoformat(timespec="microseconds") if when else "")
    if compact and status in REFUSAL_STATUSES:
        # Keep the raw status column for ownership and retry scans. An empty
        # final field distinguishes a checked non-refusal from an older row.
        values.append(record["never_started_reason"] if display_status(record) != status else "")
    return "\t".join(values) + "\n"


def _decode_task_index_rest(name: str, status: str, rest: str) -> TaskIndexRow | None:
    parts = rest.rstrip("\n").split("\t")
    if len(parts) not in (13, 14, 16, 17):
        return None
    pr_text = parts[1]
    if pr_text:
        try:
            pr: int | None = int(pr_text)
        except ValueError:
            return None
    else:
        pr = None
    return TaskIndexRow(
        name=name,
        status=status,
        task_id=parts[0],
        pr=pr,
        mode=parts[2],
        repo=parts[3],
        repository=parts[4],
        repository_id=parts[5],
        worktree_branch=parts[6],
        publish_branch=parts[7],
        pinned_head=parts[8],
        started_at=parts[9],
        finished_at=parts[10],
        agent=parts[11],
        worktree_path=parts[12],
    )


class ListedTask(dict[str, Any]):
    """Compact list fields of a settled index hit. No recovery or sanitization is due."""


def _listed_task(
    name: str, line: str, status: str, rest: str, window: tuple[frozenset[str], str],
    updates: dict[str, str | None] | None,
) -> ListedTask | None:
    """None requires a payload read. An empty projection is outside the window.

    After name, signature and status, v1 stores 13 columns. The optional tail
    adds a normalized date, preceded by model and server when both are encodable,
    then a checked refusal reason for statuses that can represent a refused start.
    """
    terminal, cutoff = window
    columns = rest.count("\t") + 1
    if not rest.endswith("\n"):
        return None
    if columns == 13:
        # Upgrade an old row without reopening its payload. If it comes back into
        # the window (clock adjustment), retrieve the missing fields from disk.
        prior = _decode_task_index_rest(name, status, rest)
        end = parse_utc_timestamp(prior.finished_at or prior.started_at) if prior else None
        if status not in terminal or end is None or (when := end.isoformat(timespec="microseconds")) >= cutoff:
            return None
        if updates is not None:
            updates[name] = line[:-1] + "\t" + when + "\n"
        return ListedTask()
    reason = ""
    if columns == 17:
        rest, _, reason = rest.removesuffix("\n").rpartition("\t")
    if columns not in (14, 16, 17):
        return None
    # Fixed-width UTC timestamps compare in chronological order, including fractional seconds.
    when = rest.rpartition("\t")[2].removesuffix("\n")
    if when and (len(when) != 32 or not when.endswith("+00:00")):
        return None
    if status in terminal and when and when < cutoff:
        return ListedTask()
    if columns == 14 or (columns == 16 and status in REFUSAL_STATUSES):
        # A legacy compact hit cannot distinguish a refusal from a failed run.
        return None
    fields = rest.split("\t")
    row = ListedTask(task_id=fields[0], status=status, agent=fields[11] or None,
                     model=fields[13] or None, server=fields[14] or None,
                     started_at=fields[9] or None, finished_at=fields[10] or None)
    if reason:
        row["never_started_reason"] = reason
        if display_status(row) == status:
            return None
    return row


def _open_index_reader(path: Path) -> Any | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return None
        stream = os.fdopen(fd, "r", encoding="utf-8", buffering=1 << 16)
    except OSError:
        with suppress(OSError):
            os.close(fd)
        return None
    try:
        if stream.readline() != _TASK_INDEX_HEADER + "\n":
            stream.close()
            return None
    except (OSError, UnicodeDecodeError):
        stream.close()
        return None
    return stream


def _open_index_tmp(path: Path) -> tuple[Path, Any] | tuple[None, None]:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError:
        return None, None
    try:
        stream = os.fdopen(fd, "w", encoding="utf-8", buffering=1 << 16)
        stream.write(_TASK_INDEX_HEADER + "\n")
    except OSError:
        with suppress(OSError):
            os.close(fd)
        with suppress(OSError):
            os.unlink(tmp)
        return None, None
    return tmp, stream


def _merge_write_task_index(path: Path, updates: dict[str, str | None]) -> None:
    """Stream-merge ``updates`` into the sorted on-disk index; best-effort, never fails a scan."""
    tmp, writer = _open_index_tmp(path)
    if tmp is None or writer is None:
        return
    reader = _open_index_reader(path)
    if reader is None:
        writer.close()
        with suppress(OSError):
            os.unlink(tmp)
        return
    pending = sorted(updates.items())
    idx = 0
    total = len(pending)
    try:
        with reader, writer:
            for line in reader:
                old_name = line.partition("\t")[0]
                while idx < total and pending[idx][0] < old_name:
                    new_line = pending[idx][1]
                    if new_line is not None:
                        writer.write(new_line)
                    idx += 1
                if idx < total and pending[idx][0] == old_name:
                    new_line = pending[idx][1]
                    if new_line is not None:
                        writer.write(new_line)
                    idx += 1
                else:
                    writer.write(line)
            while idx < total:
                new_line = pending[idx][1]
                if new_line is not None:
                    writer.write(new_line)
                idx += 1
        os.replace(tmp, path)
    except (OSError, UnicodeDecodeError):
        with suppress(OSError):
            os.unlink(tmp)


class _IndexCursor:
    """Streaming cursor over one sorted task-index TSV file."""

    __slots__ = ("_stream", "corrupt", "line", "name", "prev", "rest", "sig", "status")

    def __init__(self, stream: Any | None) -> None:
        self._stream = stream
        self.corrupt = False
        self.prev = ""
        self.line = self.name = self.sig = self.status = self.rest = ""
        if stream is not None:
            self.advance()

    def advance(self) -> None:
        if self._stream is None:
            self.line = self.name = self.sig = self.status = self.rest = ""
            return
        try:
            raw_line = self._stream.readline()
        except (OSError, UnicodeDecodeError):
            self._fail()
            return
        if not raw_line:
            self.line = self.name = self.sig = self.status = self.rest = ""
            return
        parts = raw_line.split("\t", 3)
        if len(parts) != 4 or not parts[0] or (self.prev and parts[0] <= self.prev):
            self._fail()
            return
        self.prev = parts[0]
        self.line = raw_line
        self.name, self.sig, self.status, self.rest = parts

    def skip_before(self, target: str, updates: dict[str, str | None] | None) -> None:
        while self.name and self.name < target:
            if updates is not None:
                updates[self.name] = None
            self.advance()

    def _fail(self) -> None:
        self.corrupt = True
        self.close()

    def close(self) -> None:
        if self._stream is not None:
            with suppress(OSError):
                self._stream.close()
            self._stream = None
        self.line = self.name = self.sig = self.status = self.rest = ""


@dataclass(frozen=True, slots=True)
class TaskInventory:
    """Report every record claim, even legacy files identified only by filename."""

    on_record_error: Callable[[Path, OSError | ValueError], None]
    include_sidecars: bool = False
    # Hot-only inventories can retain their own containment and retry rules on index misses.
    read_hot_record: Callable[[Path], dict[str, Any] | None] | None = None


def iter_indexed_task_records(
    tasks_dir: Path,
    *,
    include_archive: bool,
    strict: bool,
    status: str | None = None,
    statuses: frozenset[str] | None = None,
    match_index: Callable[[TaskIndexRow], bool] | None = None,
    not_before: float | None = None,
    on_error: Callable[[Path, OSError], None] | None = None,
    inventory: TaskInventory | None = None,
    list_window: tuple[frozenset[str], str] | None = None,
    parse_record: Callable[[Path, bytes], dict[str, Any] | None] = parse_task_record,
) -> Generator[tuple[Path, dict[str, Any]]]:
    """Stream task records matching index filters via a stat-validated sorted merge-join.

    Every entry in each scanned directory is enumerated and ``lstat``ed on every call. An
    indexed regular file is skipped only when its full ``(dev, ino, ctime_ns, mtime_ns, size)``
    matches the sorted index, it predates the settle guard, and the index filter excludes it.
    Missing, stale, corrupt, non-regular, symlinked, active, foreign, misnamed, or damaged
    entries always read and validate from disk.

    Only list_window may substitute a ListedTask on a hit. It supplies terminal statuses
    and a fixed-width UTC cutoff. Unsettled records always reach the caller in full.
    Inventory callers receive parse and read errors in scan order, including for records
    without IDs. ``on_error`` covers listing and file types. Neither relaxes strict mode.
    """
    if list_window is not None and (strict or inventory is not None or match_index is not None):
        raise ValueError("compact listing cannot replace complete inventory records")
    global _SCAN_DEPTH
    with _FOREIGN_LOCK:
        _SCAN_DEPTH += 1
    relocated: set[Path] = set()
    include_sidecars = inventory is not None and inventory.include_sidecars
    # Inventories release the archive lock before inspecting a tree. A mover can
    # therefore place a file we already read into the second directory we list.
    hot_files: set[tuple[int, int, int, int]] = set()
    now_s = time.time()
    now_ns = time.time_ns()
    settle_cutoff = now_s - _TASK_INDEX_SETTLE_S
    directories = [(tasks_dir, False)]
    if include_archive:
        directories.append((tasks_dir / ARCHIVE_DIR_NAME, True))
    is_reg = stat.S_ISREG
    is_lnk = stat.S_ISLNK
    stat_fn = os.stat
    try:
        for directory, is_archive in directories:
            try:
                with os.scandir(directory) as entries:
                    names = [
                        name
                        for entry in entries
                        if (name := entry.name)[-5:] == ".json"
                        and (include_sidecars or not name.endswith(_JSON_SIDECAR_SUFFIXES))
                    ]
                names.sort()
            except OSError as exc:
                if on_error is not None and not (is_archive and isinstance(exc, FileNotFoundError)):
                    on_error(directory, exc)
                continue
            try:
                dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            except OSError as exc:
                if on_error is not None and not (is_archive and isinstance(exc, FileNotFoundError)):
                    on_error(directory, exc)
                continue
            use_index = len(names) >= _TASK_INDEX_MIN_FILES
            can_write = use_index and not_before is None
            index_path = _task_index_path(tasks_dir, is_archive=is_archive) if use_index else None
            reader = _open_index_reader(index_path) if index_path is not None else None
            had_valid_index = reader is not None
            cursor = _IndexCursor(reader)
            cold_tmp: Path | None = None
            cold_writer: Any | None = None
            cold_rows = 0
            if can_write and not had_valid_index and index_path is not None:
                cold_tmp, cold_writer = _open_index_tmp(index_path)
            updates: dict[str, str | None] = {}
            write_updates = updates if can_write else None
            completed = False
            try:
                for name in names:
                    if relocated and (directory / name) in relocated:
                        continue
                    try:
                        st = stat_fn(name, dir_fd=dfd, follow_symlinks=False)
                    except FileNotFoundError:
                        cursor.skip_before(name, write_updates)
                        if cursor.name == name:
                            if can_write:
                                updates[name] = None
                            cursor.advance()
                        continue
                    except OSError as exc:
                        if on_error is not None:
                            on_error(directory / name, exc)
                        continue
                    mode = st.st_mode
                    is_symlink = is_lnk(mode)
                    if is_symlink:
                        listed = directory / name
                        try:
                            target_st = stat_fn(name, dir_fd=dfd, follow_symlinks=True)
                        except FileNotFoundError:
                            if on_error is not None:
                                on_error(listed, OSError(errno.EINVAL, "not a regular file", str(listed)))
                            continue
                        except OSError as exc:
                            if on_error is not None:
                                on_error(listed, exc)
                            continue
                        if not is_reg(target_st.st_mode):
                            if on_error is not None:
                                on_error(listed, OSError(errno.EINVAL, "not a regular file", str(listed)))
                            continue
                        observed_st = target_st
                    elif not is_reg(mode):
                        if on_error is not None:
                            listed = directory / name
                            on_error(listed, OSError(errno.EINVAL, "not a regular file", str(listed)))
                        continue
                    else:
                        observed_st = st

                    if not_before is not None and not is_symlink:
                        written = st.st_mtime if is_archive else st.st_ctime
                        if written < not_before:
                            continue

                    old_line: str | None = None
                    sig = ""
                    if use_index and not is_symlink:
                        cursor.skip_before(name, write_updates)
                        sig = f"{st.st_dev}:{st.st_ino}:{st.st_ctime_ns}:{st.st_mtime_ns}:{st.st_size}"
                        if cursor.name == name:
                            old_line = cursor.line
                            matched_sig = (
                                cursor.sig == sig
                                and cursor.status not in _TASK_INDEX_ACTIVE
                                and st.st_mtime < settle_cutoff
                                and st.st_ctime_ns <= now_ns
                            )
                            hit_status = cursor.status
                            hit_rest = cursor.rest
                            cursor.advance()
                            if matched_sig:
                                if status is not None and hit_status != status:
                                    continue
                                if statuses is not None and hit_status not in statuses:
                                    continue
                                if list_window is not None:
                                    projection = _listed_task(
                                        name, old_line, hit_status, hit_rest, list_window, write_updates,
                                    )
                                    if projection is not None:
                                        if projection:
                                            yield directory / name, projection
                                        continue
                                if match_index is not None:
                                    row = _decode_task_index_rest(name, hit_status, hit_rest)
                                    if row is not None and not match_index(row):
                                        continue

                    listed = directory / name
                    try:
                        if not include_archive and inventory is not None and inventory.read_hot_record is not None:
                            path = listed
                            record = inventory.read_hot_record(path)
                            # Publish only if the file still matches the pre-read signature below.
                            opened_st = path.lstat()
                        else:
                            path, raw, opened_st = read_task_record_bytes_with_stat(
                                listed, tasks_dir=tasks_dir, observed=observed_st,
                            )
                            if path != listed:
                                relocated.add(path)
                                if not include_archive and inventory is None:
                                    continue
                            if inventory is not None and include_archive and not is_symlink and opened_st.st_nlink == 1:
                                # A rename changes ctime and may add a collision stamp to the name.
                                identity = (opened_st.st_dev, opened_st.st_ino, opened_st.st_mtime_ns, opened_st.st_size)
                                if is_archive and identity in hot_files:
                                    continue
                                if not is_archive:
                                    hot_files.add(identity)
                            record = parse_record(path, raw)
                        if record is None or (inventory is None and "task_id" not in record):
                            if can_write and old_line is not None:
                                updates[name] = None
                            continue
                    except TaskIdentityMismatch as exc:
                        if can_write and old_line is not None:
                            updates[name] = None
                        if inventory is not None:
                            inventory.on_record_error(listed, exc)
                        if strict and not is_identical_copy(exc):
                            raise ValueError(
                                f"unreadable task record {exc.path}; review attempt reuse cannot be excluded; "
                                f"{misnamed_record_refusal(exc.path)}"
                            ) from None
                        continue
                    except (OSError, ValueError) as exc:
                        if can_write and old_line is not None:
                            updates[name] = None
                        if inventory is not None:
                            inventory.on_record_error(listed, exc)
                        if strict:
                            raise ValueError(
                                f"unreadable task record {listed}; review attempt reuse cannot be excluded"
                            ) from None
                        continue

                    if (can_write and not is_symlink and path == listed
                            and is_reg(opened_st.st_mode)
                            and opened_st.st_mtime < settle_cutoff
                            and opened_st.st_ctime_ns <= now_ns
                            and _stat_sig(opened_st) == sig):
                        encoded = _encode_task_index_row(name, sig, record)
                        if had_valid_index:
                            if encoded != old_line:
                                updates[name] = encoded
                        elif cold_writer is not None and encoded is not None:
                            try:
                                cold_writer.write(encoded)
                                cold_rows += 1
                            except OSError:
                                with suppress(OSError):
                                    cold_writer.close()
                                cold_writer = None
                    elif can_write and old_line is not None:
                        updates[name] = None

                    yield path, record
                completed = True
            finally:
                os.close(dfd)
                if completed:
                    while cursor.name:
                        if can_write:
                            updates[cursor.name] = None
                        cursor.advance()
                cursor.close()
                if cold_writer is not None:
                    try:
                        cold_writer.close()
                        if completed and cold_rows > 0 and index_path is not None and cold_tmp is not None:
                            os.replace(cold_tmp, index_path)
                            cold_tmp = None
                    except OSError:
                        pass
                if cold_tmp is not None:
                    with suppress(OSError):
                        os.unlink(cold_tmp)
                if completed and can_write and had_valid_index and index_path is not None:
                    if cursor.corrupt:
                        with suppress(OSError):
                            os.unlink(index_path)
                    elif updates:
                        _merge_write_task_index(index_path, updates)
    finally:
        with _FOREIGN_LOCK:
            _SCAN_DEPTH -= 1
        _flush_foreign_reports()


def read_listed_task_record(path: Path, *, tasks_dir: Path | None = None) -> dict[str, Any] | None:
    """Parse a listed record across a move between the hot directory and archive."""
    if tasks_dir is None:
        tasks_dir = path.parent.parent if path.parent.name == ARCHIVE_DIR_NAME else path.parent
    path, raw = read_task_record_bytes(path, tasks_dir=tasks_dir)
    return parse_task_record(path, raw)


@contextmanager
def task_archive_lock(tasks_dir: Path, *, moving: bool = False) -> Iterator[None]:
    """Keep strict scans and record/reply reads outside archive and restore group moves.

    The tasks directory itself is the stable lock anchor, so read-only callers
    create no files. A caller acquires any worktree or task-state lock first.
    """
    try:
        fd = os.open(tasks_dir, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        if moving:
            raise
        yield
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if moving else fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


def iter_task_records(
    tasks_dir: Path, *, include_archive: bool, on_error: Callable[[Path, OSError], None] | None = None,
    report_non_regular: bool = False,
) -> Iterator[Path]:
    """Yield candidate JSON paths: the hot directory sorted by name, then the archive.

    ``include_archive=False`` is the hot directory alone, the view every active
    reader needs. A task id re-dispatched after its old record was archived has
    one record in each place; both are yielded because they are two runs. A
    directory that is missing or unreadable yields nothing, and an entry whose type
    cannot be read is skipped; ``on_error`` receives the path and the error for each
    (with ``report_non_regular``, also for every candidate that is not a regular file:
    a dangling link, a FIFO, a directory, which a strict reader cannot call no record),
    so a reader that publishes counts can say they are unknown. Only a missing hot
    directory is reported as missing: the first archive run creates the archive, and
    an entry removed during the scan is no record. Readers classify at
    their own read, after their mtime, status-byte or fingerprint prefilters.
    Dispatcher sidecars that end in ``.json`` (boundary and sandbox receipts, and saved
    tool results) are not candidates. Closing the scan emits one summary for the foreign
    files its caller reported while this scan was open.
    """
    scan = _scan_task_records(tasks_dir, include_archive, on_error, report_non_regular, with_stat=False)
    try:
        for path, _ in scan:
            yield path
    finally:
        scan.close()  # a caller that stops early still closes the scan and gets its summary now


def iter_task_record_stats(
    tasks_dir: Path, *, include_archive: bool, on_error: Callable[[Path, OSError], None] | None = None,
    report_non_regular: bool = False,
) -> Iterator[tuple[Path, os.stat_result | None]]:
    """:func:`iter_task_records`, with each candidate's ``stat()`` taken as the caller reaches it.

    Same candidates, order, ``on_error`` calls and foreign-file summary. A path's stat
    is taken when the caller asks for that path, just before it processes the record,
    exactly when the caller's own stat ran; a stat taken at listing time would let a
    record settled or removed mid-scan be judged by a version the file no longer holds.
    Each stat follows symlinks, as ``Path.stat()`` does. It is ``None`` when it failed;
    the caller's own ``path.stat()`` then reports the current error (or the file that
    reappeared). Stats relative to the listed directory skip the per-path lookup and
    ``pathlib`` work a caller's own stat repeats for every record on each scan.
    """
    yield from _scan_task_records(tasks_dir, include_archive, on_error, report_non_regular, with_stat=True)


def _scan_task_records(
    tasks_dir: Path, include_archive: bool, on_error: Callable[[Path, OSError], None] | None,
    report_non_regular: bool, *, with_stat: bool,
) -> Generator[tuple[Path, os.stat_result | None]]:
    """The scan behind :func:`iter_task_records` and :func:`iter_task_record_stats`."""
    global _SCAN_DEPTH
    with _FOREIGN_LOCK:
        _SCAN_DEPTH += 1
    try:
        batch = collector_task_batch(tasks_dir)
        if batch is not None:
            # The collector pins the stat and the corresponding parsed row together.
            # Ordinary scans (including admission) still stat each path as reached.
            for directory, listing in batch.directories().items():
                if directory != tasks_dir and not include_archive:
                    continue
                if on_error is not None:
                    for path, error in listing.failures.items():
                        if report_non_regular or not isinstance(error, NonRegularTaskFile):
                            on_error(path, error)
                for path, version in listing.files.items():
                    yield path, version.info if with_stat else None
            return
        directories = [tasks_dir, tasks_dir / ARCHIVE_DIR_NAME] if include_archive else [tasks_dir]
        for directory in directories:
            try:
                with os.scandir(directory) as entries:
                    names = []
                    for entry in entries:
                        if not entry.name.endswith(".json") or entry.name.endswith(_DISPATCHER_SIDECAR_SUFFIXES):
                            continue
                        try:
                            if entry.is_file():
                                names.append(entry.name)
                            elif report_non_regular and on_error is not None:
                                os.lstat(directory / entry.name)  # removed during the scan: no record
                                on_error(directory / entry.name,
                                         OSError(errno.EINVAL, "not a regular file", str(directory / entry.name)))
                        except OSError as exc:
                            if on_error is not None and not isinstance(exc, FileNotFoundError):
                                on_error(directory / entry.name, exc)
                            continue  # one broken entry must not hide the other records
                    names.sort()
            except OSError as exc:
                if on_error is not None and not (directory != tasks_dir and isinstance(exc, FileNotFoundError)):
                    on_error(directory, exc)
                continue
            if with_stat:
                yield from _stat_as_reached(directory, names)
            else:
                yield from ((directory / name, None) for name in names)
    finally:
        with _FOREIGN_LOCK:
            _SCAN_DEPTH -= 1
        _flush_foreign_reports()


def _stat_as_reached(directory: Path, names: list[str]) -> Generator[tuple[Path, os.stat_result | None]]:
    """Each listed path with its ``stat()``, taken only when the caller asks for that path; ``None`` if it failed."""
    try:
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        yield from ((directory / name, None) for name in names)
        return
    try:
        for name in names:
            try:
                info: os.stat_result | None = os.stat(name, dir_fd=descriptor)
            except OSError:
                info = None
            yield directory / name, info
    finally:
        os.close(descriptor)


def relocated_result_file(record_path: Path, result_file: str | None) -> str | None:
    """Return where ``result_file`` lives now for the record at ``record_path``.

    A record keeps the hot-directory ``result_file`` path it was written with.
    Archive and restore keep a stamped record beside its stamped reply. Even
    if that reply is missing, the old basename may name a different run.
    """
    if not isinstance(result_file, str) or not result_file:
        return result_file
    result = Path(result_file)
    reply = record_path.with_suffix(".result")
    if (
        result.suffix == ".result"
        and _REDISPATCH_ARCHIVED_STEM_RE.fullmatch(record_path.stem)
        and candidate_task_record_names(result.stem, (record_path.name,))
    ):
        return str(reply)
    if record_path.parent.name != ARCHIVE_DIR_NAME:
        return result_file
    moved = record_path.with_name(result.name)
    return str(moved) if moved.is_file() else result_file


@contextmanager
def task_state_lock(path: Path) -> Iterator[None]:
    """Use a stable adjacent lock file; locking the replaced JSON inode is unsafe.

    Retention can retire an idle lock after open but before flock. A waiter must
    acquire the current inode before touching the record (#8659, #3198).

    The lock is reentrant within one thread: dispatcher settlement holds it while
    worktree removal preserves artifacts into the same record, and a second flock on
    a new descriptor would wait on its own holder forever. Other threads still wait.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(path.suffix + ".lock")
    held = _HELD_TASK_LOCKS.__dict__.setdefault("inodes", set())
    while True:
        descriptor = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            status = os.fstat(descriptor)
            key = (status.st_dev, status.st_ino)
            if key in held:
                yield
                return
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            try:
                if not os.path.samestat(status, lock.stat()):
                    continue
            except FileNotFoundError:
                continue
            held.add(key)
            try:
                yield
                return
            finally:
                held.remove(key)
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


class NonFiniteRecordValue(ValueError):
    """A task record holds NaN or an infinity, which strict JSON cannot carry (#1440).

    ``field`` is the JSON path of the first such value in encoder order; ``code`` names it.
    """

    def __init__(self, field: list[Any]):
        self.field = field
        self.code = f"TASK_RECORD_NON_FINITE: {json.dumps(field)}"
        super().__init__(self.code)


class OversizedTaskRecord(ValueError):
    """A serialized task record exceeds the configured byte bound."""

    def __init__(self, field: Any) -> None:
        self.field = field
        self.code = f"TASK_RECORD_TOO_LARGE: {json.dumps([field])}"
        super().__init__(self.code)


def _non_finite_field(value: Any, path: list[Any], open_ids: frozenset[int] = frozenset()) -> list[Any] | None:
    """The JSON path of the first NaN or infinity in ``value`` (a dict key included), in the encoder's order.

    ``None`` when there is none, or on a cycle (``open_ids`` holds the containers being walked), which
    the encoder refuses on its own.
    """
    if isinstance(value, float) and not math.isfinite(value):
        return path
    if not isinstance(value, (dict, list, tuple)) or id(value) in open_ids:
        return None
    open_ids |= {id(value)}
    items = value.items() if isinstance(value, dict) else enumerate(value)
    for key, item in items:
        if isinstance(value, dict) and isinstance(key, float) and not math.isfinite(key):
            return [*path, str(key)]
        if (found := _non_finite_field(item, [*path, key], open_ids)) is not None:
            return found
    return None


def record_json(record: dict[str, Any], **kwargs: Any) -> str:
    """``record`` as every task-record writer stores it: strict, indented JSON.

    NaN and infinities are not JSON, so a record holding one raises :class:`NonFiniteRecordValue`
    naming the field, before the caller stages anything.
    """
    try:
        return json.dumps(record, indent=2, allow_nan=False, **kwargs)
    except ValueError as exc:
        field = _non_finite_field(record, [])
        if field is None:
            raise
        raise NonFiniteRecordValue(field) from exc


def bounded_record_json(record: dict[str, Any], *, trailing_newline: bool = False, **kwargs: Any) -> str:
    """Serialize a record for storage, counting the final newline when the writer adds one."""
    limit = int(os.environ.get("LU_TASK_RECORD_MAX_BYTES", str(4 * 1024 * 1024)))
    if limit <= 0:
        raise ValueError("LU_TASK_RECORD_MAX_BYTES must be positive")
    text = record_json(record, **kwargs)
    if trailing_newline:
        text += "\n"
    if len(text.encode("utf-8")) > limit:
        # A one-member object measures the field at the same indentation as in the full record.
        field = max(record, key=lambda key: len(record_json({key: record[key]}, **kwargs).encode("utf-8")),
                    default=None)
        raise OversizedTaskRecord(field)
    return text


def write_state_unlocked(path: Path, state: dict[str, Any]) -> None:
    """Replace state while the caller holds its per-task lock."""
    text = bounded_record_json(state, default=str)
    tmp = path.with_suffix(f".json.tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def write_record_unlocked(path: Path, state: dict[str, Any]) -> None:
    """Preserve the legacy public-cause sink and use dispatcher persistence for v2."""
    from lu_machinery.orchestration.task_record_causes import _append_diagnostics, _public_record

    public, recorded = _public_record(state)
    if state.get("schema_version") == 2:
        from lu_machinery.dispatcher import store

        store.replace(public, path)
    else:
        write_state_unlocked(path, public)
    if recorded:
        _append_diagnostics(path, recorded, source="record")

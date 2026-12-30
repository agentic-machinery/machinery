"""Verified hand-off of one finished task's sealed result into another task's ``.inputs`` folder.

Every provider the dispatcher starts already reads its staged inputs from ``<tasks_dir>/<task-id>.inputs/``
(bind-mounted read-only in read-only sandboxes, packed for placed peers, and read directly by host write
workers and orchestrator turns). A running task on another server gets the file through that server's ``stage``
request (``hands_serve``), which writes it with this module's own code. This module reuses that single mechanism and enforces fail-closed checks
for:

* source integrity (AC-01): exact v2 record, exact ``run_nonce``, terminal ``done`` (explicit ``stage-result``
  also accepts a placed writer's verified no-change answer), a valid finish timestamp, valid
  ``result_sha256``, and exact byte-digest match of the sibling ``.result`` file under
  ``task_archive_lock``;
* caller authorization (AC-02): the CTO seat outside any dispatched task, a proved T3 Code seat for the workers of
  its stream (``seat_parent``), or the live starter run
  whose ``(task_id, run_nonce)`` matches the source task's ``(parent_task_id, parent_run_nonce)`` (and, for
  ``stage-result``, owns the live destination task as itself or its own live child);
* input safety limits (AC-03): the same regular-file, size, symlink, hard-link, credential-path,
  host-binding, primary-checkout, and count limits as ``agy_sandbox.read_validated_input``;
* idempotency (AC-04): staging the same verified result twice leaves the existing read-only file untouched
  and succeeds.
"""

from __future__ import annotations

import contextlib
import errno
import os
import re
import stat
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TypedDict

from lu_machinery import cto_safe_mode
from lu_machinery.ai_agent_bridge.routing_guard import SAVANT_PROVIDER
from lu_machinery.common import json_depth
from lu_machinery.common.nofollow_walk import ComponentOpenError, open_directory_component
from lu_machinery.common.repo_root import MachineryConfigError
from lu_machinery.dispatcher import (
    agy_sandbox,
    git,
    lineage,
    ownership,
    placement,
    placement_base,
    seat_parent,
    shown,
    store,
)
from lu_machinery.orchestration.task_record_store import (
    ARCHIVE_DIR_NAME,
    _is_dispatcher_sidecar,
    task_archive_lock,
)
from lu_machinery.telemetry import emit

SCHEMA = "lu.dispatch.staged-task-result.v1"
REFUSAL_PREFIX = "task_input_refused"
PRIVATE_INPUT_DATA_CLASS = "private-input"
PRIVATE_INPUT_FORBIDDEN_AGENTS = frozenset({"muse", "opencode"})

# Bound run nonces to safe single-component ASCII tokens so staged filenames stay deterministic and portable.
_RUN_NONCE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_STAGE_TEMP_RE = re.compile(r"\.stage\.[0-9a-f]{32}\.tmp")  # uuid4().hex, see _write_staged_file

# Any presence of these variables (even empty) marks a dispatched worker, never the CTO seat.
_WORKER_MARKERS = (*cto_safe_mode._WORKER_MARKERS, "LU_PLACED_LAUNCH", "LU_AGY_REVIEW_BROKER")
# Sandboxed, brokered, or peer-placed workers cannot authorize direct main task-store staging.
_BLOCKED_WORKER_MARKERS = ("LU_WRITE_BOUNDARY_BROKER", "LU_PLACED_LAUNCH", "LU_AGY_REVIEW_BROKER")


@dataclass(frozen=True, slots=True)
class TaskInputRef:
    """Parsed ``<task-id>:<run-nonce>`` selector."""

    source_task_id: str
    source_run_nonce: str


@dataclass(frozen=True, slots=True)
class CallerIdentity:
    """Verified caller class for task-result hand-offs."""

    kind: Literal["cto", "task", "seat"]
    task_id: str | None = None
    run_nonce: str | None = None
    seat: seat_parent.Seat | None = None
    adopted: tuple[tuple[str, str], ...] = ()  # the runs that a calling turn took over


@dataclass(frozen=True, slots=True)
class VerifiedTaskResult:
    """Sealed bytes of one finished task result, verified against its task record."""

    source_task_id: str
    source_run_nonce: str
    sha256: str
    data: bytes
    record: dict[str, Any]

    @property
    def filename(self) -> str:
        return f"{self.source_task_id}.{self.source_run_nonce}.result"

    def metadata(self, target_task_id: str, *, tasks_root: Path | None = None) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "source_task_id": self.source_task_id,
            "source_run_nonce": self.source_run_nonce,
            "relative_path": self.filename,
            "sha256": self.sha256,
            "bytes": len(self.data),
        }
        if tasks_root is not None:
            entry["path"] = str(tasks_root / f"{target_task_id}.inputs" / self.filename)
        return entry


class StageReceipt(TypedDict):
    """JSON receipt emitted by ``dispatch stage-result``."""

    schema: str
    status: Literal["staged", "unchanged"]
    source_task_id: str
    source_run_nonce: str
    target_task_id: str
    target_run_nonce: str
    relative_path: str
    path: str
    bytes: int
    sha256: str


def _refuse(code: str, detail: str | None = None) -> ValueError:
    if detail:
        return ValueError(f"{REFUSAL_PREFIX}: {code}: {detail}")
    return ValueError(f"{REFUSAL_PREFIX}: {code}")


def refusal_code(exc: ValueError) -> str:
    """The refusal's code as one lowercase word, for a reply that carries no free text."""
    text = str(exc).removeprefix(f"{REFUSAL_PREFIX}: ").partition(":")[0]
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:64]


def validate_task_id(task_id: str, *, label: str = "task") -> str:
    """Validate a dispatch task ID and refuse dispatcher sidecar names."""
    if not isinstance(task_id, str) or not task_id:
        raise _refuse(f"invalid_{label}_task_id")
    try:
        path = store.record_path(task_id)
    except ValueError as exc:
        raise _refuse(f"invalid_{label}_task_id") from exc
    if _is_dispatcher_sidecar(path):
        raise _refuse(f"invalid_{label}_task_id")
    return task_id


def validate_run_nonce(run_nonce: str, *, label: str = "source") -> str:
    """Validate a run nonce token."""
    if not isinstance(run_nonce, str) or not _RUN_NONCE_RE.fullmatch(run_nonce):
        raise _refuse(f"invalid_{label}_run_nonce")
    return run_nonce


def parse_source_spec(raw: str) -> TaskInputRef:
    """Parse ``<task-id>:<run-nonce>`` strictly, refusing malformed selectors."""
    if not isinstance(raw, str) or raw.count(":") != 1:
        raise _refuse("invalid_source_spec", "expected <task-id>:<run-nonce>")
    task_id, run_nonce = raw.split(":", 1)
    if not task_id or not run_nonce or task_id != task_id.strip() or run_nonce != run_nonce.strip():
        raise _refuse("invalid_source_spec", "expected <task-id>:<run-nonce>")
    try:
        validate_task_id(task_id, label="source")
        validate_run_nonce(run_nonce, label="source")
    except ValueError as exc:
        raise _refuse("invalid_source_spec", "expected <task-id>:<run-nonce>") from exc
    return TaskInputRef(source_task_id=task_id, source_run_nonce=run_nonce)


def authorize_caller(
    env: Mapping[str, str],
    *,
    initiator: str | None = None,
    tasks_root: Path | None = None,
    seat: seat_parent.Seat | None = None,
) -> CallerIdentity:
    """Resolve and verify the caller as the CTO seat, a T3 Code seat or a live dispatched task.

    ``seat`` is one that dispatch has proved already. A start that waited can no longer prove it here.
    """
    if (seat := seat or seat_parent.caller(env)) is not None:
        return CallerIdentity(kind="cto" if seat.mailbox == cto_safe_mode.CTO_SEAT else "seat", seat=seat)
    if not any(marker in env for marker in _WORKER_MARKERS):
        if cto_safe_mode.is_cto_caller(env, initiator):
            return CallerIdentity(kind="cto")
        raise _refuse("caller_unauthorized", "requires the CTO seat or the source task's running starter")

    if any(marker in env for marker in _BLOCKED_WORKER_MARKERS):
        raise _refuse("caller_unauthorized", "sandboxed or remote workers cannot stage task results directly")

    caller_id = env.get(ownership.TASK_ID_ENV)
    if not isinstance(caller_id, str) or not caller_id:
        raise _refuse("caller_unauthorized", "empty worker task identity")
    try:
        validate_task_id(caller_id, label="caller")
    except ValueError as exc:
        raise _refuse("caller_unauthorized", "invalid worker task identity") from exc

    try:
        caller_record = store.read(caller_id, tasks_root=tasks_root)
    except (OSError, ValueError) as exc:
        raise _refuse("caller_record_unreadable") from exc
    if not isinstance(caller_record, dict) or caller_record.get("schema_version") != 2:
        raise _refuse("caller_record_unreadable")
    if caller_record.get("task_id") != caller_id:
        raise _refuse("caller_record_unreadable")
    status = caller_record.get("status")
    caller_nonce = caller_record.get("run_nonce")
    if (
        not isinstance(status, str)
        or status not in store.ACTIVE
        or caller_record.get("settling_at")
        or not isinstance(caller_nonce, str)
        or not caller_nonce
    ):
        raise _refuse("caller_not_running")

    if (
        "orchestrator" in caller_record
        and "LU_INBOX_WORKER" in env
        and env["LU_INBOX_WORKER"] != f"{caller_id}-{caller_nonce}"
    ):
        raise _refuse("caller_identity_mismatch")
    if (
        emit.TRACEPARENT_ENV in env
        and (span := emit.trace_of(caller_record)) is not None
        and env[emit.TRACEPARENT_ENV] != emit.traceparent(span)
    ):
        raise _refuse("caller_identity_mismatch")

    adopted = tuple((run["task_id"], run["run_nonce"]) for run in caller_record.get(lineage.ADOPTED_CHILDREN_KEY) or ())
    return CallerIdentity(kind="task", task_id=caller_id, run_nonce=caller_nonce, adopted=adopted)


def _stream_child(caller: CallerIdentity, record: Mapping[str, Any]) -> bool:
    """Whether a seat ordered this run and the caller holds the seat's stream now, as the seat or as a turn after it.

    A seat also has the runs of a turn that held its stream before. A turn's record lists what it took over.
    """
    if caller.kind == "seat":
        return caller.seat is not None and seat_parent.owns(caller.seat, record)
    return seat_parent.KEY in record and (record.get("task_id"), record.get("run_nonce")) in caller.adopted


def check_source_authorization(caller: CallerIdentity, source_record: Mapping[str, Any]) -> None:
    """Allow the CTO seat for any source task, or the live starter run or its stream's seat for its own child."""
    if caller.kind == "cto" or _stream_child(caller, source_record):
        return
    parent_id = source_record.get("parent_task_id")
    parent_nonce = source_record.get("parent_run_nonce")
    if (
        isinstance(parent_id, str)
        and isinstance(parent_nonce, str)
        and parent_id == caller.task_id
        and parent_nonce == caller.run_nonce
    ):
        return
    raise _refuse("caller_not_source_starter")


def check_target_authorization(
    caller: CallerIdentity,
    target_task_id: str,
    target_record: Mapping[str, Any],
) -> None:
    """Allow the CTO seat for any target task, or a starter or seat for itself or its own live child."""
    if caller.kind == "cto" or _stream_child(caller, target_record):
        return
    if target_task_id == caller.task_id and target_record.get("run_nonce") == caller.run_nonce:
        return
    if (
        target_record.get("parent_task_id") == caller.task_id
        and target_record.get("parent_run_nonce") == caller.run_nonce
    ):
        return
    raise _refuse("caller_not_target_owner")


def check_target_provider_eligible(
    *,
    agent: object,
    provider: object,
    review_attempt: object = None,
) -> None:
    """Refuse providers or isolated modes that do not mount ``<task-id>.inputs``."""
    if review_attempt:
        raise _refuse("review_attempt_unsupported", "isolated review attempts do not mount .inputs")
    if agent == "muse":
        raise _refuse("target_provider_unsupported", "muse does not mount .inputs")
    if agent == "opencode" and provider == SAVANT_PROVIDER:
        raise _refuse("target_provider_unsupported", "savant does not mount .inputs")


def source_is_private(record: Mapping[str, Any]) -> bool:
    """Return True unless the source task record is strictly verified as public."""
    return emit.record_visibility(record) != emit.PUBLIC


def taints_app_view(record: Mapping[str, Any]) -> bool:
    """Whether a run that gets this source's result may no longer show text in the owner's app."""
    return source_is_private(record) or shown.answer(record) != shown.TEXT


def check_target_visibility(target_agent: object, items: Sequence[VerifiedTaskResult]) -> None:
    """Refuse staging any non-public task result into an agent that forbids private input."""
    if not any(source_is_private(item.record) for item in items):
        return
    if not isinstance(target_agent, str) or not target_agent or target_agent in PRIVATE_INPUT_FORBIDDEN_AGENTS:
        raise _refuse("private_source_unsupported", f"agent {target_agent!r} cannot receive private task results")


def _bound_input_count(target_record: Mapping[str, Any]) -> int:
    """Count launch-time ``--input`` files recorded on ``target_record`` (fail closed on malformed data)."""
    options = target_record.get("options")
    if not isinstance(options, Mapping):
        return 0
    raw_inputs = options.get("inputs")
    if raw_inputs is None:
        return 0
    if isinstance(raw_inputs, list):
        return len(raw_inputs)
    if isinstance(raw_inputs, str):
        try:
            parsed = json_depth.loads(raw_inputs, max_depth=8)
        except ValueError as exc:
            raise _refuse("target_record_invalid") from exc
        if isinstance(parsed, list):
            return len(parsed)
    raise _refuse("target_record_invalid")


def _check_recorded_result_path(
    recorded: object,
    expected: Path,
    *,
    hot_expected: Path,
    repo_root: Path | None,
) -> None:
    if not isinstance(recorded, str) or not recorded:
        raise _refuse("result_path_invalid")
    candidate = Path(os.path.abspath(Path(recorded).expanduser()))
    home = Path.home().resolve()
    if agy_sandbox._under_credential(candidate, home):
        raise _refuse("path is under a credential directory")
    if candidate in agy_sandbox._full_host_bindings():
        raise _refuse("host binding is private")
    if repo_root is not None:
        resolved_root = repo_root.resolve()
        if candidate == resolved_root or candidate.is_relative_to(resolved_root):
            raise _refuse("path is inside the primary checkout")
    allowed = {Path(os.path.abspath(expected)), Path(os.path.abspath(hot_expected))}
    if candidate not in allowed:
        raise _refuse("result_path_mismatch")


def _check_tasks_root(root: Path, *, repo_root: Path | None) -> Path:
    candidate = Path(os.path.abspath(root))
    if candidate.is_symlink():
        raise _refuse("symlink")
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise _refuse("task_store_unreadable") from exc
    if resolved != candidate:
        raise _refuse("symlink")
    if agy_sandbox._under_credential(resolved, Path.home().resolve()):
        raise _refuse("path is under a credential directory")
    if repo_root is not None:
        resolved_root = repo_root.resolve()
        if resolved == resolved_root or resolved.is_relative_to(resolved_root):
            raise _refuse("path is inside the primary checkout")
    return resolved


def _resolve_repo_root(record: Mapping[str, Any]) -> Path | None:
    repo_key = record.get("repo")
    if not isinstance(repo_key, str) or not repo_key:
        return None
    try:
        return git.resolve_repo(repo_key)[0]
    except (OSError, ValueError, MachineryConfigError):
        return None


def verify_source(
    source_task_id: str,
    source_run_nonce: str,
    *,
    caller: CallerIdentity,
    allow_no_changes: bool = False,
    repo_root: Path | None = None,
    tasks_root: Path | None = None,
) -> VerifiedTaskResult:
    """Verify one finished source task and read its digest-checked sealed result bytes."""
    validate_task_id(source_task_id, label="source")
    validate_run_nonce(source_run_nonce, label="source")
    root = store.tasks_dir() if tasks_root is None else tasks_root
    resolved_root = _check_tasks_root(root, repo_root=repo_root)

    with task_archive_lock(resolved_root):
        try:
            record_path = store._locate_record(resolved_root, source_task_id)
        except (OSError, ValueError) as exc:
            raise _refuse("source_record_unreadable") from exc
        if record_path is None:
            raise _refuse("source_task_not_found")
        try:
            raw_text = store._read_record_text(record_path)
            raw_record = store.json_depth.loads(raw_text, max_depth=store._JSON_MAX_DEPTH)
            record = store._read_path(record_path)
        except (OSError, ValueError, RecursionError) as exc:
            raise _refuse("source_record_unreadable") from exc
        if (
            not isinstance(record, dict)
            or not isinstance(raw_record, dict)
            or record.get("schema_version") != 2
            or record.get("task_id") != source_task_id
        ):
            raise _refuse("source_record_invalid")
        if record.get("run_nonce") != source_run_nonce:
            raise _refuse("run_nonce_mismatch")

        # Authorize before checking or reading the source result payload.
        check_source_authorization(caller, record)

        status = record.get("status")
        placed = record.get("placement")
        no_changes = (
            allow_no_changes and status == "no_deliverable" and record.get("mode") == "workspace-write"
            and record.get("error") == "placement_commits_missing" and record.get("returncode") == 0
            and record.get("worktree_dirty_on_exit") is False and record.get("commits_ahead") == 0
            and isinstance(placed, dict) and placed.get("no_changes") is True
        )
        if status != "done" and not no_changes:
            if (isinstance(status, str) and status in store.ACTIVE) or record.get("settling_at"):
                raise _refuse("source_task_unfinished")
            raise _refuse("source_task_not_done")

        # Settlement closes grants permanently. The worker retains that cutoff when it publishes done.
        finished = store.parse_utc_timestamp(record.get("finished_at"))
        if finished is None:
            raise _refuse("source_task_unfinished")
        if record.get("settling_at") is not None:
            cutoff = store.parse_utc_timestamp(record["settling_at"])
            if cutoff is None or finished < cutoff:
                raise _refuse("source_task_unfinished")

        expected_sha = record.get("result_sha256")
        if not isinstance(expected_sha, str) or not _SHA256_RE.fullmatch(expected_sha):
            raise _refuse("missing_result_digest")

        effective_repo_root = repo_root if repo_root is not None else _resolve_repo_root(record)
        expected_result = record_path.with_suffix(".result")
        hot_expected = resolved_root / f"{source_task_id}.result"
        _check_recorded_result_path(
            raw_record.get("result_file"),
            expected_result,
            hot_expected=hot_expected,
            repo_root=effective_repo_root,
        )
        if record.get("result_file") != str(expected_result):
            raise _refuse("result_path_mismatch")

        resolved_result, data, actual_sha = agy_sandbox.read_validated_input(
            expected_result,
            repo_root=effective_repo_root,
            refusal_prefix=REFUSAL_PREFIX,
        )
        allowed_parents = {resolved_root}
        archive_dir = resolved_root / ARCHIVE_DIR_NAME
        with contextlib.suppress(OSError):
            if not archive_dir.is_symlink() and archive_dir.is_dir():
                allowed_parents.add(archive_dir.resolve(strict=True))
        if resolved_result.parent not in allowed_parents:
            raise _refuse("result_path_mismatch")
        if actual_sha != expected_sha:
            raise _refuse("result_digest_mismatch")

    return VerifiedTaskResult(
        source_task_id=source_task_id,
        source_run_nonce=source_run_nonce,
        sha256=actual_sha,
        data=data,
        record=record,
    )


def verify_sources(
    raw_specs: Sequence[str],
    *,
    env: Mapping[str, str],
    initiator: str | None = None,
    repo_root: Path | None = None,
    existing_count: int = 0,
    tasks_root: Path | None = None,
    seat: seat_parent.Seat | None = None,
) -> list[VerifiedTaskResult]:
    """Parse, deduplicate, authorize, and verify all ``--input-from-task`` selectors."""
    unique_refs: list[TaskInputRef] = []
    seen: set[TaskInputRef] = set()
    for raw in raw_specs:
        ref = parse_source_spec(raw)
        if ref not in seen:
            seen.add(ref)
            unique_refs.append(ref)
    if existing_count + len(unique_refs) > agy_sandbox.MAX_INPUTS:
        raise _refuse(f"more than {agy_sandbox.MAX_INPUTS} inputs")
    caller = authorize_caller(env, initiator=initiator, tasks_root=tasks_root, seat=seat)
    return [
        verify_source(
            ref.source_task_id,
            ref.source_run_nonce,
            caller=caller,
            repo_root=repo_root,
            tasks_root=tasks_root,
        )
        for ref in unique_refs
    ]


def _drop_interrupted_link(inputs_fd: int, published: os.stat_result) -> None:
    """Remove the temporary name that ``_write_staged_file``, stopped between link and unlink, left on its file."""
    with os.scandir(inputs_fd) as entries:
        names = [entry.name for entry in entries if _STAGE_TEMP_RE.fullmatch(entry.name)]
    for name in names:
        if os.path.samestat(os.stat(name, dir_fd=inputs_fd, follow_symlinks=False), published):
            os.unlink(name, dir_fd=inputs_fd)


def _check_existing_staged(inputs_fd: int, filename: str, expected_data: bytes) -> bool:
    """Return True if ``filename`` already holds ``expected_data`` safely; False if absent; raise on conflict."""
    try:
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=inputs_fd)
    except FileNotFoundError:
        return False
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise _refuse("destination_conflict", "symlink at destination") from exc
        raise _refuse("destination_conflict", "unreadable destination file") from exc
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink not in (1, 2)
            or info.st_uid != os.geteuid()
            or (info.st_mode & 0o777) != 0o400
            or info.st_size != len(expected_data)
        ):
            raise _refuse("destination_conflict")
        chunks: list[bytes] = []
        remaining = len(expected_data) + 1
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        existing = b"".join(chunks)
        if existing != expected_data:
            raise _refuse("destination_conflict")
        if info.st_nlink == 2:
            _drop_interrupted_link(inputs_fd, info)
        if os.fstat(fd).st_nlink != 1:
            raise _refuse("destination_conflict")
        return True
    finally:
        os.close(fd)


def _write_staged_file(inputs_fd: int, filename: str, data: bytes) -> Literal["staged", "unchanged"]:
    """Atomically create read-only ``filename`` inside ``inputs_fd`` without overwriting."""
    if _check_existing_staged(inputs_fd, filename, data):
        return "unchanged"
    tmp_name = f".stage.{uuid.uuid4().hex}.tmp"
    fd = os.open(
        tmp_name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o400,
        dir_fd=inputs_fd,
    )
    try:
        try:
            os.fchmod(fd, 0o400)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short write")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(tmp_name, filename, src_dir_fd=inputs_fd, dst_dir_fd=inputs_fd)
        except FileExistsError:
            if _check_existing_staged(inputs_fd, filename, data):
                return "unchanged"
            raise _refuse("destination_conflict") from None
        return "staged"
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name, dir_fd=inputs_fd)


def _check_live_quota(inputs_fd: int, available: int, spec: Path) -> None:
    """Count the mounted tree under the peer launch lock, including nested launch inputs, without following links."""
    def unreadable(error: OSError) -> None:
        raise error

    try:
        # A launch input can have the same name as a stopped writer’s leftover file or link.
        names = os.listdir(inputs_fd)
        temps = {name for name in names if _STAGE_TEMP_RE.fullmatch(name)}
        if temps:
            try:
                manifest = placement_base._read_json(spec).get("staged_inputs", [])
                temps.difference_update(entry["path"] for entry in manifest)
            except (ValueError, KeyError, TypeError, RecursionError) as exc:
                raise _refuse("unsafe_target_inputs_dir") from exc
            for name in temps:
                info = os.stat(name, dir_fd=inputs_fd, follow_symlinks=False)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                        or stat.S_IMODE(info.st_mode) != stat.S_IRUSR):
                    raise _refuse("unsafe_target_inputs_dir")
                if info.st_nlink == 1 or (info.st_nlink == 2 and any(
                    other.endswith(".result") and os.path.samestat(
                        info, os.stat(other, dir_fd=inputs_fd, follow_symlinks=False)) for other in names
                )):
                    os.unlink(name, dir_fd=inputs_fd)
            os.fsync(inputs_fd)
        for _, directories, files, fd in os.fwalk(".", dir_fd=inputs_fd, onerror=unreadable):
            for name in directories:
                if not stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                    raise _refuse("unsafe_target_inputs_dir")
            for name in files:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise _refuse("unsafe_target_inputs_dir")
                available -= info.st_size
    except OSError as exc:
        raise _refuse("unsafe_target_inputs_dir") from exc
    if available < 0:
        raise _refuse("staged_inputs_too_large")


def stage_into_inputs(
    target_task_id: str,
    items: Sequence[VerifiedTaskResult],
    *,
    tasks_root: Path | None = None,
    create_dir: bool = True,
    repo_root: Path | None = None,
    extra_existing: int = 0,
    live_quota: tuple[int, Path] | None = None,
    before_write: Callable[[], None] | None = None,
) -> tuple[list[tuple[VerifiedTaskResult, Path, Literal["staged", "unchanged"]]], bool]:
    """Stage verified results read-only into ``<tasks_root>/<target_task_id>.inputs/``."""
    validate_task_id(target_task_id, label="target")
    root = store.tasks_dir() if tasks_root is None else tasks_root
    resolved_root = _check_tasks_root(root, repo_root=repo_root)
    inputs_name = f"{target_task_id}.inputs"
    created_dir = False

    root_fd = os.open(resolved_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        root_info = os.fstat(root_fd)
        if root_info.st_uid != os.geteuid():
            raise _refuse("task_store_owner_mismatch")
        if create_dir:
            try:
                os.mkdir(inputs_name, 0o700, dir_fd=root_fd)
                created_dir = True
                os.fsync(root_fd)
            except FileExistsError:
                pass
        try:
            inputs_fd = open_directory_component(root_fd, inputs_name)
        except FileNotFoundError as exc:
            raise _refuse("target_inputs_not_mounted") from exc
        except ComponentOpenError as exc:
            raise _refuse("unsafe_target_inputs_dir") from exc
        try:
            inputs_info = os.fstat(inputs_fd)
            if inputs_info.st_uid != os.geteuid():
                raise _refuse("target_inputs_owner_mismatch")

            with os.scandir(inputs_fd) as entries:
                existing_names = [entry.name for entry in entries if not entry.name.startswith(".")]
            existing_set = set(existing_names)

            # Pre-check conflicts and count limits before writing any new file.
            new_items: list[VerifiedTaskResult] = []
            statuses: dict[str, Literal["staged", "unchanged"]] = {}
            for item in items:
                if item.filename in existing_set:
                    _check_existing_staged(inputs_fd, item.filename, item.data)
                    statuses[item.filename] = "unchanged"
                else:
                    new_items.append(item)
            if new_items and live_quota is not None:
                budget, spec = live_quota
                _check_live_quota(inputs_fd, budget - sum(len(item.data) for item in new_items), spec)
            elif new_items:
                if extra_existing + len(existing_names) + len(new_items) > agy_sandbox.MAX_INPUTS:
                    raise _refuse(f"more than {agy_sandbox.MAX_INPUTS} inputs")
                if len(existing_names) + len(new_items) > placement.MAX_STAGED_FILES:
                    raise _refuse("too_many_staged_inputs")

            if before_write is not None:
                before_write()

            staged_rows: list[tuple[VerifiedTaskResult, Path, Literal["staged", "unchanged"]]] = []
            inputs_dir_path = resolved_root / inputs_name
            try:
                for item in items:
                    if item.filename in statuses:
                        status: Literal["staged", "unchanged"] = statuses[item.filename]
                    else:
                        status = _write_staged_file(inputs_fd, item.filename, item.data)
                    staged_rows.append((item, inputs_dir_path / item.filename, status))
                os.fsync(inputs_fd)  # also for an unchanged file: the call that wrote it may have stopped before this
            except BaseException:
                for item, _path, status in staged_rows:
                    if status == "staged":
                        with contextlib.suppress(OSError):
                            os.unlink(item.filename, dir_fd=inputs_fd)
                raise
            return staged_rows, created_dir
        finally:
            os.close(inputs_fd)
    except BaseException:
        if created_dir:
            with contextlib.suppress(OSError):
                os.rmdir(inputs_name, dir_fd=root_fd)
        raise
    finally:
        os.close(root_fd)


def rollback_staged(
    target_task_id: str,
    staged_rows: Sequence[tuple[VerifiedTaskResult, Path, Literal["staged", "unchanged"]]],
    *,
    created_dir: bool,
    tasks_root: Path | None = None,
) -> None:
    """Best-effort rollback of files newly staged by a failed dispatch; never touches pre-existing files."""
    root = store.tasks_dir() if tasks_root is None else tasks_root
    inputs_name = f"{target_task_id}.inputs"
    with contextlib.suppress(OSError, ValueError):
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            with contextlib.suppress(OSError, ComponentOpenError):
                inputs_fd = open_directory_component(root_fd, inputs_name)
                try:
                    for item, _path, status in staged_rows:
                        if status == "staged":
                            with contextlib.suppress(OSError):
                                os.unlink(item.filename, dir_fd=inputs_fd)
                finally:
                    os.close(inputs_fd)
            if created_dir:
                with contextlib.suppress(OSError):
                    os.rmdir(inputs_name, dir_fd=root_fd)
        finally:
            os.close(root_fd)


def _live_target(root: Path, target_task_id: str) -> tuple[dict[str, Any], str]:
    """The running target's record and run nonce; the caller holds the target's ``task_state_lock``."""
    try:
        record = store.read(target_task_id, tasks_root=root)
    except ValueError as exc:
        if str(exc) == "task not found":
            raise _refuse("target_task_not_found") from exc
        raise _refuse("target_record_unreadable") from exc
    except OSError as exc:
        raise _refuse("target_record_unreadable") from exc
    if (
        not isinstance(record, dict)
        or record.get("schema_version") != 2
        or record.get("task_id") != target_task_id
    ):
        raise _refuse("target_record_invalid")
    run_nonce = record.get("run_nonce")
    if (
        record.get("status") != "running"
        or record.get("settling_at")
        or not isinstance(run_nonce, str)
        or not run_nonce
    ):
        raise _refuse("target_task_not_running")
    return record, run_nonce


def _record_provenance(
    record: dict[str, Any], path: Path, verified: VerifiedTaskResult, *, tasks_root: Path | None
) -> None:
    """Name the staged source in the target's record; the caller holds the target's ``task_state_lock``."""
    changed = False
    if source_is_private(verified.record) and record.get("data_class") is None:
        record["data_class"] = PRIVATE_INPUT_DATA_CLASS
        changed = True
    if record.get(shown.KEY) == shown.TEXT and taints_app_view(verified.record):
        record[shown.KEY] = shown.STATE
        changed = True
    existing_rows = record.get("task_inputs")
    rows: list[dict[str, Any]] = list(existing_rows) if isinstance(existing_rows, list) else []
    if not any(
        isinstance(row, Mapping)
        and row.get("source_task_id") == verified.source_task_id
        and row.get("source_run_nonce") == verified.source_run_nonce
        for row in rows
    ):
        rows.append(verified.metadata(record["task_id"], tasks_root=tasks_root))
        record["task_inputs"] = rows
        changed = True
    if changed:
        store.replace(record, path=path, require_existing=True)


def _stage_on_peer(
    record: Mapping[str, Any], run_nonce: str, verified: VerifiedTaskResult
) -> Literal["staged", "unchanged"]:
    """Send the verified bytes to the server that runs the target. That server checks the run and the digest again."""
    decision = record.get("placement")
    server = decision.get("server") if isinstance(decision, Mapping) else None
    if not isinstance(server, str) or server == placement.MAIN or record.get("server") != server:
        raise _refuse("target_record_invalid")
    if source_is_private(verified.record):
        raise _refuse("private_source_unsupported", "a task on another server cannot receive private task results")
    hands = placement.PlacementConfiguration.load(record.get("placement_settings_file")).hands(server)
    try:
        return hands.stage(placement.run_hash(record["task_id"], run_nonce), verified.source_task_id,
                           verified.source_run_nonce, verified.sha256, verified.data)
    except placement.HandsRefused as exc:
        code = {
            "released": "target_task_not_running", "fenced": "target_task_not_running",
            "verb_unknown": "target_server_release_too_old",
        }.get(exc.code, exc.code)
        raise _refuse(code) from None
    except placement.HandsUnreachable:
        raise _refuse("target_server_unreachable", "repeat the call") from None
    except placement.HandsReplyLost:
        raise _refuse("target_server_no_answer", "the file may be there; repeat the call") from None


def stage_result(
    source_task_id: str,
    source_run_nonce: str,
    target_task_id: str,
    *,
    env: Mapping[str, str],
    initiator: str | None = None,
    tasks_root: Path | None = None,
) -> StageReceipt:
    """Stage one finished task's sealed result into a running task's ``.inputs`` folder, on the server that runs it."""
    validate_task_id(source_task_id, label="source")
    validate_run_nonce(source_run_nonce, label="source")
    validate_task_id(target_task_id, label="target")
    if source_task_id == target_task_id:
        raise _refuse("source_and_target_same_task")

    root = store.tasks_dir() if tasks_root is None else tasks_root
    caller = authorize_caller(env, initiator=initiator, tasks_root=root)

    # Step 1 (under task_archive_lock only): verify source record, caller authorization, and digest.
    verified = verify_source(
        source_task_id,
        source_run_nonce,
        caller=caller,
        allow_no_changes=True,
        tasks_root=root,
    )

    # Step 2 (under target task_state_lock only): verify the live target and, when it runs here, stage atomically.
    try:
        if store._locate_record(root, target_task_id) is None:
            raise _refuse("target_task_not_found")
    except ValueError as exc:
        if str(exc).startswith(f"{REFUSAL_PREFIX}:"):
            raise
        raise _refuse("target_record_unreadable") from exc
    except OSError as exc:
        raise _refuse("target_record_unreadable") from exc
    target_path = root / f"{target_task_id}.json"
    with store.task_state_lock(target_path):
        target_record, target_nonce = _live_target(root, target_task_id)
        check_target_provider_eligible(
            agent=target_record.get("agent"),
            provider=target_record.get("provider"),
            review_attempt=target_record.get("review_attempt"),
        )
        check_target_authorization(caller, target_task_id, target_record)
        check_target_visibility(target_record.get("agent"), (verified,))
        local = placement.is_local_task(target_record)
        if (not local and target_record.get(shown.KEY) == shown.TEXT and not source_is_private(verified.record)
                and taints_app_view(verified.record)):
            # Before the file leaves: a lost answer would otherwise leave the run's text open. A private source is
            # refused before anything is sent.
            target_record[shown.KEY] = shown.STATE
            store.replace(target_record, path=target_path, require_existing=True)
        if local:
            staged_rows, _ = stage_into_inputs(
                target_task_id,
                [verified],
                tasks_root=root,
                create_dir=target_record.get("mode") != "read-only",
                repo_root=_resolve_repo_root(target_record) or _resolve_repo_root(verified.record),
                extra_existing=_bound_input_count(target_record),
                before_write=lambda: _record_provenance(target_record, target_path, verified, tasks_root=root),
            )
            _, path, status = staged_rows[0]
            staged_path = str(path)

    # Step 3, for a target on another server: no lock is held during the network call, so the run is checked again
    # before its record names the input. The file is addressed by run nonce and never reaches a later run.
    if not local:
        status = _stage_on_peer(target_record, target_nonce, verified)
        with store.task_state_lock(target_path):
            current, current_nonce = _live_target(root, target_task_id)
            if current_nonce != target_nonce:
                raise _refuse("target_task_not_running")
            _record_provenance(current, target_path, verified, tasks_root=None)
        staged_path = f"$LU_TASKS_DIR/{target_task_id}.inputs/{verified.filename}"  # as the worker there resolves it

    return StageReceipt(
        schema=SCHEMA,
        status=status,
        source_task_id=verified.source_task_id,
        source_run_nonce=verified.source_run_nonce,
        target_task_id=target_task_id,
        target_run_nonce=target_nonce,
        relative_path=verified.filename,
        path=staged_path,
        bytes=len(verified.data),
        sha256=verified.sha256,
    )


def format_prompt_manifest(target_task_id: str, items: Sequence[VerifiedTaskResult]) -> str:
    """Format the read-only staged task-result locations appended to a dispatched prompt."""
    lines = ["Staged task results (read-only):"]
    for item in items:
        lines.append(
            f"- {item.source_task_id}:{item.source_run_nonce} -> "
            f"$LU_TASKS_DIR/{target_task_id}.inputs/{item.filename} "
            f"(sha256={item.sha256}, bytes={len(item.data)})"
        )
    return "\n".join(lines) + "\n"

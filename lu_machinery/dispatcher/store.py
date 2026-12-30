"""Atomic task records and read-only access to legacy hot/archive records."""

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import time
import unicodedata
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path, PureWindowsPath
from stat import S_ISDIR, S_ISREG
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.common.commit_id import COMMIT_ID
from lu_machinery.common.git_context import validate_plain_branch_name
from lu_machinery.common.nofollow_walk import ComponentOpenError, open_directory_component
from lu_machinery.common.safe_open import safe_open_below
from lu_machinery.common.task_store_paths import collector_task_batch, tasks_dir
from lu_machinery.dispatcher import shown
from lu_machinery.dispatcher.types import ReviewAttempt, StartRefusal
from lu_machinery.orchestration.task_record_store import (
    ARCHIVE_DIR_NAME,
    NonFiniteRecordValue,
    OversizedTaskRecord,
    TaskIdentityMismatch,
    TaskIndexRow,
    archived_task_record_path,
    bounded_record_json,
    candidate_task_record_names,
    is_identical_copy,
    iter_indexed_task_records,
    iter_task_records,
    locate_task_record,  # noqa: F401 - re-exported: dispatcher.checks reads store.locate_task_record
    misnamed_record_refusal,
    parse_task_record,
    parse_utc_timestamp,
    read_regular_bytes,
    read_task_record_bytes,
    record_json,
    relocated_result_file,
    task_archive_lock,
    task_record_path,
    task_state_lock,
    written_before,
)

# Deepest JSON this module reads (json_depth): dispatcher task records.
_JSON_MAX_DEPTH = 128
LAST_OUTPUT_WRITE_INTERVAL_S = 5.0
INLINE_FILE_ROWS_BYTES = 4096
PAGE_ENV = "LU_PAGE"  # the content page a dispatched worker's task belongs to, <kind>/<slug>

ACTIVE = {"spawning", "running"}
# The statuses a run settles with. Anything else (a damaged or unknown value) is never read as finished.
TERMINAL = frozenset({"done", "failed", "timeout", "rate_limited", "cancelled", "crashed", "no_deliverable"})


class TaskRecordError(ValueError):
    """The supervisor cannot trust its durable record for settlement."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class TaskRecordNonFinite(TaskRecordError, NonFiniteRecordValue):
    """The writer's refusal of a non-finite number (#1440).

    A ``TaskRecordError`` for the supervisor, and the same ``NonFiniteRecordValue`` the legacy writer
    raises, so a per-record boundary catches both writer families with one clause.
    """

    def __init__(self, refusal: NonFiniteRecordValue):
        NonFiniteRecordValue.__init__(self, refusal.field)


class TaskRecordTooLarge(TaskRecordError, OversizedTaskRecord):
    """The supervisor's typed refusal of an oversized record."""

    def __init__(self, refusal: OversizedTaskRecord):
        OversizedTaskRecord.__init__(self, refusal.field)


def now() -> str:
    return datetime.now(UTC).isoformat()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def review_binding(metadata: dict) -> ReviewAttempt | None:
    """Validate the binding without provisioning receipts or spending an attempt."""
    names = ("review_id", "attempt_id", "review_attempt")
    if not any(metadata.get(name) is not None for name in (*names, "review_access")):
        return None
    if metadata.get("mode") != "read-only" or metadata.get("cwd"):
        # Runtime no-reuse enforcement remains gated on the isolation port.
        raise ValueError("review attempt requires --mode read-only and a fresh worktree (no --cwd)")
    if not all(metadata.get(name) for name in names):
        raise ValueError("--review-id, --attempt-id and --review-attempt must be used together")
    if metadata.get("review_access") not in (None, "isolated", "full"):
        raise ValueError("invalid review access")
    for name in names[:2]:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", metadata[name]):
            raise ValueError("invalid review or attempt id")
    manifest = Path(metadata["review_attempt"])
    if not manifest.is_file():
        raise ValueError("--review-attempt must name a manifest file")
    sha = digest(manifest.read_bytes())
    return ReviewAttempt(review_id=metadata["review_id"], attempt_id=metadata["attempt_id"], manifest_sha256=sha)


def receipts_root() -> Path:
    """Where attempt ledgers live: beside the task store (``review-receipts/<review_id>/<attempt_id>.jsonl``)."""
    return tasks_dir().parent / "review-receipts"


def check_review_attempt(binding: ReviewAttempt, *, claim=False, owner: str | None = None) -> None:
    """Any legacy receipt artifact or hot/archived binding spends the review/attempt pair.

    ``owner`` is the task claiming the pair from its own supervisor: its own record does not spend it.
    """
    def spends(record: dict) -> bool:
        bound = record.get("review_attempt")
        return (isinstance(bound, dict) and record.get("task_id") != owner
                and all(bound.get(key) == binding[key] for key in ("review_id", "attempt_id")))

    if list_tasks(include_archive=True, strict=True, match_record=spends):
        raise ValueError("review attempt already spent")
    root = receipts_root() / binding["review_id"]
    # Legacy prepare_review_attempt checks all five, including dangling symlinks,
    # before creating anything; failed/partial preparation still spends the pair.
    for suffix in (".jsonl", ".jsonl.sha256", ".mcp.json", ".codex-home", ".agy-home"):
        path = root / (binding["attempt_id"] + suffix)
        if path.exists() or path.is_symlink():
            raise ValueError("review attempt already spent")
    if claim:
        from lu_machinery.agent_runtime.review_mcp import _create_file, _open_attempt_dir

        fd = _open_attempt_dir(root, create=True)
        try:
            # Same O_EXCL ledger as legacy: keep it even if later launch steps fail.
            _create_file(binding["attempt_id"] + ".jsonl", fd, b"")
        except FileExistsError:
            raise ValueError("review attempt already spent") from None
        finally:
            os.close(fd)


def worktree_attribution(spec, repository: dict, branch: str, sha: str) -> dict:
    """The fields that name the task's worktree and show that its dispatch created it.

    The full record carries them, and so does the admission hold before ``git.create_worktree``
    reserves the path (``attribute_hold``), so a dispatcher that dies while it adds, checks out or
    provisions the tree leaves a record that settlement and the guarded remover
    (``worktree_claims remove --owner-task-id``) accept.
    """
    return dict(repo=repository["key"], options=spec.options, worktree_branch=branch,
                worktree_path=str(spec.worktree), cwd=str(spec.worktree), worktree_base_sha=sha, worktree_start_sha=sha)


def attribute_hold(hold: dict, attribution: dict) -> None:
    """Name the tree this dispatch is creating in its own live admission hold.

    Called by ``git.create_worktree`` under the worktree locks after verifying absence and before its
    exclusive ``mkdir``. Anything but this run's pid-less ``spawning`` hold refuses.
    """
    from lu_machinery.orchestration.dispatch_admission import is_admission_hold_record

    path = record_path(hold["task_id"])
    with task_state_lock(path):
        current = read(hold["task_id"], hold["run_nonce"])
        if not (isinstance(current, dict) and current.get("status") == "spawning" and is_admission_hold_record(current)
                and current.get("admission_hold") == hold["admission_hold"]):
            raise TaskRecordError("TASK_RECORD_REPLACED: admission hold changed before the worktree was named")
        current.update(attribution, worktree_reserved_at=now())
        _write(path, current)


def new_record(
    spec, repository: dict, branch: str, sha: str, metadata: dict, *,
    binding: ReviewAttempt | None = None, admission_hold: dict | None = None, peer_only: bool = False,
) -> dict:
    record: dict[str, Any] = dict(pid=None, process_start=None, finished_at=None, duration_s=None, returncode=None)
    record.update(result_sha256=None, usage=None, head_sha=None, remote_head_sha=None, commits_ahead=None)
    record.update(worktree_dirty_on_exit=None, error=None, never_started_reason=None, last_output_at=None)
    record["owned_paths"] = list(metadata.get("owned_path") or [])
    record["worktree_base_ref"] = metadata.get("base") or "origin/main"
    from lu_machinery.dispatcher.git import canonical_origins, verification_origin
    if spec.mode != "workspace-write":
        record["worktree_remote_url"] = None
    else:
        try:
            origin = verification_origin(spec.worktree)
            record["worktree_remote_url"] = origin if origin in canonical_origins(repository) else None
        except (OSError, ValueError, subprocess.SubprocessError):
            record["worktree_remote_url"] = None
    fields = ("task_id", "agent", "provider", "model", "effort", "mode", "claude_account", "codex_account")
    record.update({name: getattr(spec, name) for name in fields})
    if spec.agy_account is not None:  # absent while the fleet has one AGY account: its records stay unchanged
        record["agy_account"] = spec.agy_account
    if spec.agent == "opencode":
        from lu_machinery.dispatcher.providers.opencode import openai_account, openai_credit_pool

        if (pool := openai_credit_pool(spec.provider)) is not None:
            record["credit_pool"] = pool
            record["openai_account"] = openai_account(spec.provider)
    from lu_machinery.dispatcher.watchdog import deadlines

    record.update(zip(("hard_timeout", "silence_timeout", "initial_response_timeout"), deadlines(spec.options), strict=True))
    record["options"] = spec.options
    metadata_fields = ("research_role", "research_task_family", "research_track", "initiator")
    record.update({name: metadata.get(name) for name in metadata_fields})
    for name in ("trial_role", "trial_qualified_task"):
        if metadata.get(name) is not None:
            record[name] = metadata[name]
    for name in ("output_schema_path", "output_schema_sha256", "review_write_root"):
        if name in spec.options:
            record[name] = spec.options[name]
    for source, target in (
        ("risk", "review_risk"), ("review_profile", "review_profile"),
        ("review_author_model", "review_author_model"), ("review_mode", "review_mode"),
        ("language_lane", "language_lane"), ("pr", "pr"),
        ("subject_seat", "review_subject_seats"), ("subject_family", "review_subject_families"),
        ("require_review_verdict", "require_review_verdict"),
    ):
        if metadata.get(source) is not None and metadata[source] != []:
            record[target] = metadata[source]
    if metadata.get("pr_scope"):
        record["pr_scope"] = list(dict.fromkeys(metadata["pr_scope"]))
    record.update(schema_version=2, run_nonce=uuid.uuid4().hex, status="spawning", started_at=now())
    record.update(repo=repository["key"], repository_id=repository["github"], repository=repository["github"])
    if repository.get("alternate_github") is not None:
        # The dispatch receipt names the host selector a dual-slug row was resolved with; the stored identity
        # above stays the registry slug, which every lineage, budget and statistics reader matches on.
        from lu_machinery.orchestration.fleet_repos import resolve_active_fleet_repo

        receipt: dict[str, Any] = {"fleet_repo_selector": resolve_active_fleet_repo(repository["key"]).selector_receipt()}
        record.update(receipt)
    if peer_only:
        # Keep the peer's branch and review pins. A path or cwd here would claim a tree on main.
        record.update(worktree_branch=branch, worktree_base_sha=sha, worktree_start_sha=sha)
    else:
        record.update(worktree_attribution(spec, repository, branch, sha))
    if spec.mode == "read-only" and metadata.get("branch") is not None:
        record["review_branch"] = validate_plain_branch_name(metadata["branch"], repo_root=spec.worktree)
        record["pinned_head"] = metadata.get("pinned_head") or sha
    elif spec.mode == "workspace-write" and metadata.get("branch") is not None:
        record["publish_branch"] = validate_plain_branch_name(metadata["branch"], repo_root=spec.worktree)
    prompt = spec.prompt_file.read_bytes()
    record.update(prompt_file=str(spec.prompt_file), prompt_sha256=digest(prompt))
    # The range the brief declares as its target, on a line of its own. Its base is recorded only when it still is the
    # merge base at dispatch and no other range in the brief disagrees: main may have taken in a part of the range
    # since the brief was written, and a checklist generated later then names a narrower one (#3319).
    base = metadata.get("review_base")
    if base and re.findall(rb"(?m)^Review target: (\S+)[ \t\r]*$", prompt) == [f"{base}..{sha}".encode()] and set(
        re.findall(rf"\b({COMMIT_ID.pattern})\.\.\.?".encode() + sha.encode(), prompt)
    ) == {base.encode()}:
        record["review_base_sha"] = base
    if binding:
        record.update(review_attempt=binding, review_access=metadata.get("review_access") or "isolated")
    record.update(
        result_file=str(spec.final_file), push_state="unknown", research_owned_paths=metadata["research_owned_path"]
    )
    if admission_hold is not None:
        for name in ("run_nonce", "started_at", "admission", "admission_hold"):
            if name in admission_hold:
                record[name] = admission_hold[name]
        if isinstance(admission_hold.get("turn_lease_held_at"), str):
            record["turn_lease_held_at"] = admission_hold["turn_lease_held_at"]
        record["admitted_at"] = hold_admitted_at(admission_hold)
    return record


_ADMISSION_HOLD = "admission_hold"  # dispatch_admission.ADMISSION_HOLD_KEY; that module imports this one


def hold_admitted_at(hold: dict) -> str | None:
    """When the hold's slot was admitted (its owner's ``admitted_at``): the end of the task's admission wait."""
    owner = hold.get(_ADMISSION_HOLD)
    value = owner.get("admitted_at") if isinstance(owner, dict) else None
    return value if isinstance(value, str) else None


def capture_task_start_remote_refs(record: dict) -> None:
    """Store the remote's branch tips on a workspace-write record before its writer starts (#1615).

    Read through the dispatcher's private Git namespace from the recorded remote URL, never the writer's worktree.
    A record with no recorded remote, or a failed read, stores None, and settlement then credits no commit to it.
    """
    if record.get("mode") != "workspace-write":
        return
    from lu_machinery.common.task_scratch import TaskScratchError
    from lu_machinery.dispatcher.git import task_start_remote_refs

    record["task_start_remote_refs"] = None
    remote = record.get("worktree_remote_url")
    if not remote:
        return
    try:
        record["task_start_remote_refs"] = task_start_remote_refs(record["task_id"], remote)
    except (OSError, ValueError, subprocess.SubprocessError, TaskScratchError) as exc:
        logging.getLogger(__name__).warning("task start remote refs not captured: %s", type(exc).__name__)


def _validate_task_id(task_id: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", task_id) or ".." in task_id:
        raise ValueError("task id must contain only letters, digits, underscores, hyphens and dots")


def record_path(task_id: str) -> Path:
    _validate_task_id(task_id)
    return tasks_dir() / f"{task_id}.json"


@contextmanager
def _record_artifact_directory(path: Path, *, create: bool) -> Iterator[int]:
    root = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        directory = path.with_suffix(".artifacts").name
        if create:
            with suppress(FileExistsError):
                os.mkdir(directory, 0o700, dir_fd=root)
            os.fsync(root)
        try:
            target = open_directory_component(root, directory)
        except ComponentOpenError as exc:
            raise OSError("unsafe task artifact directory") from exc
        try:
            if os.fstat(target).st_uid != os.geteuid():
                raise OSError("task artifact directory has a different owner")
            yield target
        finally:
            os.close(target)
    finally:
        os.close(root)


def compact_file_rows[T](path: Path, field: str, rows: list[T]) -> list[T] | dict[str, Any]:
    """Keep small lists inline. Publish larger lists beside the hot task store before returning a reference."""
    data = (json.dumps(rows, indent=2, allow_nan=False) + "\n").encode()
    if len(data) <= INLINE_FILE_ROWS_BYTES:
        return rows
    directory = path.with_suffix(".artifacts").name
    sha256 = digest(data)
    name = f"{field}-{sha256}.json"
    temporary = f".{uuid.uuid4().hex}.tmp"
    with _record_artifact_directory(path, create=True) as target:
        fd = safe_open_below(target, temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, name, src_dir_fd=target, dst_dir_fd=target)
            os.fsync(target)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=target)
    return {"path": f"{directory}/{name}", "sha256": sha256, "count": len(rows)}


def read_file_rows(path: Path, field: str, evidence: Any) -> list:
    """Read inline rows or verify a reference within this task's hot artifact directory."""
    if isinstance(evidence, list):
        return evidence
    if not isinstance(evidence, dict):
        raise ValueError(f"{field} must contain rows or an artifact reference")
    sha256, count = evidence.get("sha256"), evidence.get("count")
    if not isinstance(sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", sha256) or type(count) is not int or count < 0:
        raise ValueError(f"{field} has an invalid artifact digest or count")
    name = f"{field}-{sha256}.json"
    if evidence.get("path") != f"{path.with_suffix('.artifacts').name}/{name}":
        raise ValueError(f"{field} names an artifact outside this task and field")
    with _record_artifact_directory(path, create=False) as target:
        fd = safe_open_below(target, name, os.O_RDONLY)
        with os.fdopen(fd, "rb") as stream:
            data = stream.read()
    if digest(data) != sha256:
        raise ValueError(f"{field} artifact digest mismatch")
    rows = json_depth.loads(data, max_depth=_JSON_MAX_DEPTH)
    if not isinstance(rows, list) or len(rows) != count:
        raise ValueError(f"{field} artifact rows do not match its count")
    return rows


def name_stream_logs(record: dict, path: Path) -> tuple[Path, Path]:
    """Name the stream destinations. Provider is null until a separate log is bound."""
    logs = path.parent / "logs"
    stdout = logs / f"{path.stem}.stdout.log"
    stderr = logs / f"{path.stem}.stderr.log"
    record["log_paths"] = {"stdout": str(stdout.absolute()), "stderr": str(stderr.absolute()), "provider": None}
    return stdout, stderr


def output_reporter(save: Callable[[str], None]) -> Callable[[str | None], None]:
    """Publish the latest observed stdout time at most once per interval, without idle writes."""
    latest = published = None
    next_write = 0.0

    def report(observed: str | None) -> None:
        nonlocal latest, published, next_write
        if observed is not None:
            latest = observed
        if latest is not None and latest != published and time.monotonic() >= next_write:
            save(latest)
            published = latest
            next_write = time.monotonic() + LAST_OUTPUT_WRITE_INTERVAL_S

    return report


def update_bound_provider(
    task_id: str | None, run_nonce: object, *, log: Path | None = None, last_output_at: str | None = None,
    provider_started_at: str | None = None, first_output_at: str | None = None,
) -> None:
    """Record runtime observations for the supervisor's own live bound dispatch."""
    if not task_id or task_id != os.environ.get("LEARN_UKRAINIAN_DISPATCH_TASK_ID") or not isinstance(run_nonce, str):
        return
    path = record_path(task_id)
    with task_state_lock(path):
        record = _current_record(path)
        if (record is None or record.get("task_id") != task_id or record.get("run_nonce") != run_nonce
                or record.get("pid") != os.getpid()
                or record.get("status") != "running" or record.get("settling_at") or not record.get("review_attempt")):
            return
        if log is not None:
            if not isinstance(record.get("log_paths"), dict):
                name_stream_logs(record, path)
            record["log_paths"]["provider"] = str(log.absolute())
        if last_output_at is not None:
            record["last_output_at"] = last_output_at
        if provider_started_at is not None and record.get("provider_started_at") is None:
            record["provider_started_at"] = provider_started_at
        if first_output_at is not None and record.get("first_output_at") is None:
            record["first_output_at"] = first_output_at
        _write_atomic(path, record, exclusive=False)


def retention_hold_error(record: dict) -> str | None:
    """Describe a malformed hold without treating false-like values as booleans."""
    if "worktree_retention_hold" in record:
        value = record["worktree_retention_hold"]
        if not isinstance(value, bool):
            return f"worktree_retention_hold must be a boolean; got {value!r}"
    return None


def retention_hold_disposition(record: dict, *, tasks_root: Path | None = None) -> dict | None:
    """Classify either copy's hold, refusing unreadable or malformed records.

    Inventory readers pass their control plane's task directory.
    Settlement reads the current durable record by task ID, even for a stale copy.
    """
    def retained(reason: str, detail: str | None = None) -> dict:
        result = {"worktree_disposition": "retained", "worktree_disposition_reason": reason}
        if detail is not None:
            result["worktree_disposition_detail"] = detail
        return result

    try:
        task_id = record.get("task_id")
        if not isinstance(task_id, str):
            raise ValueError("missing task id")
        disk = read(task_id) if tasks_root is None else read(task_id, tasks_root=tasks_root)
        if not isinstance(disk, dict):
            raise ValueError("not an object")
    except (OSError, ValueError, RecursionError):
        return retained("task_record_damaged", "retention decision requires a readable on-disk task record")
    for copy in (record, disk):
        if detail := retention_hold_error(copy):
            return retained("retention_hold_invalid", detail)
    if record.get("worktree_retention_hold") is True or disk.get("worktree_retention_hold") is True:
        return retained("retention_hold")
    return None


def _read_record_text(path: Path) -> str:
    """A record file's text, read without blocking and decoded as UTF-8 whatever the locale.

    An open or read failure, or an entry that is not a regular file (a FIFO, a
    directory, a device), raises ``OSError`` (``FileNotFoundError`` included);
    bytes that are not UTF-8 raise ``UnicodeDecodeError`` (a ``ValueError``).
    """
    return read_regular_bytes(path).decode("utf-8")


def _current_record(path: Path) -> dict | None:
    """The record now at ``path`` for a writer; ``None`` only when no entry is proven to exist there.

    Anything else that cannot be read whole (an access failure, a dangling link,
    a non-regular entry, bytes that are not UTF-8 JSON) is ``TASK_RECORD_DAMAGED``.
    """
    try:
        current = json_depth.loads(_read_record_text(path), max_depth=_JSON_MAX_DEPTH)
        if not isinstance(current, dict):
            raise ValueError("not an object")
    except FileNotFoundError as exc:
        try:
            absent = _proven_absent(path)
        except TaskRecordError:
            absent = False
        if absent:
            return None
        raise TaskRecordError("TASK_RECORD_DAMAGED") from exc
    except (OSError, ValueError, RecursionError) as exc:
        raise TaskRecordError("TASK_RECORD_DAMAGED") from exc
    return current


def _write(path: Path, record: dict, exclusive: bool = False, *, grant: dict | None = None,
           require_existing: bool = False, settlement_retry: bool = False) -> None:
    from lu_machinery.telemetry.emit import DISPATCH_START_TIMES

    # Reentrant: settlement, create and grant_paths already hold this same inode lock.
    with task_state_lock(path):
        current = _current_record(path) if require_existing or not exclusive else None
        if require_existing and current is None:
            raise TaskRecordError("TASK_RECORD_DAMAGED")
        if not exclusive and current is not None:
            if current.get("run_nonce") != record.get("run_nonce"):
                raise TaskRecordError("TASK_RECORD_REPLACED: run nonce mismatch")
            if isinstance(current.get("silence_alert"), dict):
                # The watchdog and settlement have separate copies. Keep the first receipt for this nonce.
                record["silence_alert"] = current["silence_alert"]
            if "owned_path_grants" in current:
                record["owned_path_grants"] = current["owned_path_grants"]
            if (cur_dc := current.get("data_class")) is not None and (
                record.get("data_class") is None
                or (str(cur_dc).startswith("private-") and not str(record["data_class"]).startswith("private-"))
            ):
                record["data_class"] = cur_dc
            if shown.KEY in current:  # set once at the start, later only narrowed; no stale copy opens it again
                both = current[shown.KEY], record.get(shown.KEY, current[shown.KEY])
                record[shown.KEY] = shown.TEXT if both == (shown.TEXT, shown.TEXT) else shown.STATE
            if isinstance(current.get("task_inputs"), list):
                merged = list(record["task_inputs"]) if isinstance(record.get("task_inputs"), list) else []
                seen = {(r.get("source_task_id"), r.get("source_run_nonce")) for r in merged if isinstance(r, dict)}
                merged.extend(r for r in current["task_inputs"]
                              if not isinstance(r, dict) or (r.get("source_task_id"), r.get("source_run_nonce")) not in seen)
                record["task_inputs"] = merged
            if HANDOFF_RECEIPT_KEY in current:
                # Written once by the turn itself (record_handoff_receipt); no stale copy drops it.
                record[HANDOFF_RECEIPT_KEY] = current[HANDOFF_RECEIPT_KEY]
            if CLIENT_CANCEL_NONCE_KEY in current:
                # Written by worker.cancel() for this exact run_nonce before SIGTERM; no stale copy drops it.
                record[CLIENT_CANCEL_NONCE_KEY] = current[CLIENT_CANCEL_NONCE_KEY]
            if current.get("settling_at"):
                record["settling_at"] = current["settling_at"]
            # The hold and the bound runner observe milestones independently of the supervisor's record copy.
            for name in DISPATCH_START_TIMES:
                if current.get(name) is not None:
                    record[name] = current[name]
                elif name in current:
                    record.setdefault(name, None)
            for name in ("turn_lease_held_at", "turn_lease_released_at"):
                if isinstance(current.get(name), str):
                    record[name] = current[name]
                elif name in current:
                    record.setdefault(name, None)
            # A hold or malformed hold outranks a stale supervisor copy. False is an
            # intentional clear; absence cannot discard a durable retention refusal.
            hold_error = retention_hold_error(current)
            if record.get("worktree_retention_hold") is False:
                record.pop("worktree_retention_hold", None)
            elif current.get("worktree_retention_hold") is True or hold_error:
                record["worktree_retention_hold"] = current["worktree_retention_hold"]
                record["worktree_disposition"] = "retained"
                record["worktree_disposition_reason"] = "retention_hold_invalid" if hold_error else "retention_hold"
                if hold_error:
                    record["worktree_disposition_detail"] = hold_error
                else:
                    record.pop("worktree_disposition_detail", None)
        if grant is not None:
            record["owned_path_grants"] = [*record.get("owned_path_grants", []), grant]
        if exclusive:
            for name in DISPATCH_START_TIMES:
                record.setdefault(name, None)
        adding_lease = (
            isinstance(record.get("turn_lease"), dict)
            and (current is None or not isinstance(current.get("turn_lease"), dict))
        )
        if "orchestrator" in record and adding_lease and record.get("turn_lease_disposition") != "released":
            if not isinstance(record.get("turn_lease_held_at"), str):
                record["turn_lease_held_at"] = now()
            record.setdefault("turn_lease_released_at", None)
        already_terminal = current is not None and current.get("status") in TERMINAL
        same_status = current is not None and current.get("status") == record.get("status")
        _write_atomic(path, record, exclusive, emit_settlement=not (settlement_retry and same_status),
                      export_otlp=not already_terminal)


def _bounded_with_shadow(record: dict) -> str:
    """Drop candidate details, then the comparison, before a launch or settlement could exceed the limit."""
    while True:
        try:
            return bounded_record_json(record, trailing_newline=True)
        except OversizedTaskRecord:
            if "job_shadow" not in record:
                raise
            shadow = record.pop("job_shadow")
            if isinstance(shadow, dict) and "candidates" in shadow:
                record["job_shadow"] = {key: value for key, value in shadow.items() if key != "candidates"}


def _write_atomic(path: Path, record: dict, exclusive: bool, *, emit_settlement: bool = True,
                  export_otlp: bool = True) -> None:
    if isinstance(alert := record.get("silence_alert"), dict) and alert.get("outcome") == "pending":
        last = parse_utc_timestamp(record.get("last_output_at"))
        since = parse_utc_timestamp(alert.get("since"))
        if record.get("status") == "cancelled" or record.get(CLIENT_CANCEL_NONCE_KEY):
            alert["outcome"] = "cancelled"
        elif last and since and last > since:
            alert["outcome"] = "resumed"
        elif isinstance(status := record.get("status"), str) and status in TERMINAL:
            alert["outcome"] = "ended"
    # A PID transfers the slot to the supervisor. Every terminal path releases it. The hold's admit time outlives
    # it as the record's admitted_at, whichever writer releases it (a healed orphan hold settles itself).
    if record.get("pid") is not None or record.get("status") not in ACTIVE:
        if record.get("admitted_at") is None and (admitted := hold_admitted_at(record)) is not None:
            record["admitted_at"] = admitted
        record.pop(_ADMISSION_HOLD, None)
    try:
        text = _bounded_with_shadow(record)
    except NonFiniteRecordValue as exc:
        raise TaskRecordNonFinite(exc) from exc
    except OversizedTaskRecord as exc:
        raise TaskRecordTooLarge(exc) from exc
    # Stage beside the record so the atomic replacement stays on one filesystem.
    name = path.with_name(f".{path.stem}.{uuid.uuid4().hex}.tmp")
    try:
        with open(name, "x", opener=lambda p, f: os.open(p, f, 0o600)) as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
            version = os.fstat(stream.fileno()).st_mtime_ns
        if exclusive:
            os.link(name, path)
        else:
            os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
    if record.get("status") not in ACTIVE:
        if record.get("status") in TERMINAL and isinstance(record.get("admission"), dict) and "pacing" in record["admission"]:
            from lu_machinery.dispatcher import pace_ledger

            pace_ledger.settle(path.parent, record)
        _record_summary_row(path, record, version)
        _record_page_history(path, record)
        if emit_settlement:
            _record_settlement_event(path, record, export_otlp=export_otlp)


def _record_settlement_event(path: Path, record: dict, *, export_otlp: bool = True) -> None:
    """Append the settled record's ``telemetry-event.v2`` settlement event beside its task store; never raises.

    Ordinary terminal writes re-emit it so later supervisor evidence reaches readers. The hourly retry
    publishes only a status transition. Like the model-stats row, a record outside a ``tasks`` store gets no event.
    """
    if path.parent.name != "tasks" or record.get("status") not in TERMINAL:
        return
    try:
        from lu_machinery.telemetry import emit

        if export_otlp:
            emit.emit_settlement(record, path.parent.parent)
        else:
            with emit.without_otlp_export():
                emit.emit_settlement(record, path.parent.parent)
    except Exception as exc:
        logging.getLogger(__name__).warning("telemetry settlement event not written: %s", type(exc).__name__)


def _record_summary_row(path: Path, record: dict, version: int) -> None:
    """Append the settled record's model-stats row (#581) after its write; a failure only logs, never unsettles.

    The rows live beside the task store the record was written in (``<batch_state>/tasks/<id>.json`` puts them in
    ``<batch_state>/model-stats``); a record written anywhere else belongs to no task store and gets no row.
    """
    if path.parent.name != "tasks":
        return
    try:
        from lu_machinery.api import model_stats_rows

        model_stats_rows.record_settled(path, record, path.parent.parent, version)
    except Exception as exc:
        logging.getLogger(__name__).warning("model-stats summary row not written: %s", type(exc).__name__)


def _record_page_history(path: Path, record: dict) -> None:
    """Add the settled task to its page's permanent history (#2805); a failure only logs, never unsettles.

    The page-life collector adds a row that is missing here on its next refresh and shows a fault on the page while
    it cannot. A task without a page has no row, and like the summary row a record outside a task store gets none.
    """
    if path.parent.name != "tasks" or str(record.get("status")) not in TERMINAL or not record.get("page"):
        return
    try:
        from lu_machinery.api import page_history

        page_history.record_settled(record, path.parent.parent)
    except (AttributeError, ImportError, LookupError, OSError, RuntimeError, TypeError, ValueError) as exc:
        logging.getLogger(__name__).warning("page history not written for a settled task: %s",
                                            getattr(exc, "code", type(exc).__name__))


def create(record: dict, prompt: bytes) -> Path:
    path = record_path(record["task_id"])
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with task_state_lock(path):
        existing = read(record["task_id"], missing_ok=True)
        if existing is not None:
            from lu_machinery.orchestration.dispatch_admission import is_admission_hold_record

            if not (existing.get("schema_version") == 2 and existing.get("status") == "spawning"
                    and existing.get("run_nonce") == record.get("run_nonce")
                    and is_admission_hold_record(existing) and existing.get("admission_hold") == record.get("admission_hold")):
                raise ValueError("task id already exists; choose a new task id")
        _write(path, record, exclusive=existing is None)
    with open(record["prompt_file"], "xb", opener=lambda p, f: os.open(p, f, 0o600)) as stream:
        stream.write(prompt)
    return path


def archive_superseded(path: Path) -> Path:
    """Move a finished run's hot record aside as its task id's history, so the id can be dispatched again (#2252).

    ``<id>.<stamp>[.<pid>].archived.json`` beside it is the name readers already know as a superseded run that
    claims nothing (``worktree_claims.is_superseded_record``, ``task_record_store.candidate_task_record_names``).
    The caller holds the record's lock; the move also holds the archive lock, so a strict inventory scan never
    sees the hot name vanish mid-scan. A link that never overwrites comes first, so the record is never lost;
    a record that is not in the hot directory raises ``FileNotFoundError``.
    """
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    with task_archive_lock(path.parent, moving=True):
        for name in (f"{path.stem}.{stamp}.archived{path.suffix}",
                     f"{path.stem}.{stamp}.{os.getpid()}.archived{path.suffix}"):
            dest = path.with_name(name)
            try:
                os.link(path, dest, follow_symlinks=False)
            except FileExistsError:
                continue
            try:
                os.unlink(path)
            except OSError:
                dest.unlink(missing_ok=True)
                raise
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            return dest
    raise FileExistsError(f"no free superseded-record name for {path.name}")


_MAX_REFUSAL_ERROR_CHARS = 500


class RefusalStage(StrEnum):
    DISPATCH_ACCOUNT = "dispatch_account"
    DISPATCH_CAPACITY = "dispatch_capacity"
    DISPATCH_BOUNDARY = "dispatch_boundary"
    WORKER_BOUNDARY = "worker_boundary"
    REVIEW_TARGET = "review_target"
    REVIEW_AUTHORSHIP = "review_authorship"
    REVIEW_ELIGIBILITY = "review_eligibility"
    REVIEW_CI = "review_ci"
    REVIEW_BUDGET = "review_budget"
    REVIEW_INPUTS = "review_inputs"
    REVIEW_SETUP = "review_setup"
    REVIEW_LAUNCH = "review_launch"
    REVIEW_BOUNDARY = "review_boundary"


class RefusalReason(StrEnum):
    """Finite operator diagnostics. Retryable means an unchanged request may work after a transient condition clears."""

    stage: RefusalStage
    retryable: bool
    message: str

    CREDIT_EXHAUSTED = ("credit_exhausted", RefusalStage.DISPATCH_ACCOUNT, False, "Restore credit on the selected account.")
    RELEASE_PAUSED = ("release_paused", RefusalStage.DISPATCH_CAPACITY, True, "Wait for the release pause to lift.")
    TURN_CHILD_CAP = ("turn_child_cap", RefusalStage.DISPATCH_CAPACITY, True, "Wait for a live child slot to free up.")
    TURN_REVIEW_CHILD_CAP = (
        "turn_review_child_cap",
        RefusalStage.DISPATCH_CAPACITY,
        True,
        "Wait for a live review child slot to free up.",
    )
    TURN_CHILD_CAP_UNKNOWN = ("turn_child_cap_unknown", RefusalStage.DISPATCH_CAPACITY, False, "Restore the turn's live child count or capacity settings.")
    TURN_CAP = ("turn_cap", RefusalStage.DISPATCH_CAPACITY, True, "Wait for a fleet orchestrator slot to free up.")
    TURN_STREAM_LEASED = ("turn_stream_leased", RefusalStage.DISPATCH_CAPACITY, True, "Wait for the verified stream lease to settle.")
    TURN_LEASE_UNKNOWN = ("turn_lease_unknown", RefusalStage.DISPATCH_CAPACITY, False, "Reconcile the stream lease with its authority before retrying.")
    HOST_PREFLIGHT = ("host_preflight", RefusalStage.DISPATCH_CAPACITY, True, "Check host admission pressure before retrying.")
    HOST_CAPACITY = ("host_capacity", RefusalStage.DISPATCH_CAPACITY, True, "Check host capacity and subscription headroom before retrying.")
    DISK_PRESSURE = ("disk_pressure", RefusalStage.DISPATCH_CAPACITY, False, "Restore disk headroom before relaunching.")
    SUBSCRIPTION_CAPACITY = ("subscription_capacity", RefusalStage.DISPATCH_CAPACITY, True, "Check the subscription meter and wait for headroom.")
    ADMISSION_CONFIG = ("admission_config", RefusalStage.DISPATCH_CAPACITY, False, "Repair the dispatch admission thresholds or prerequisite settings.")
    ADMISSION_LOCK = ("admission_lock", RefusalStage.DISPATCH_CAPACITY, True, "Check the dispatch admission lock before retrying.")
    SLOT_RESERVATION = ("slot_reservation", RefusalStage.DISPATCH_CAPACITY, False, "Inspect the admission hold and its prerequisites.")

    SHORT_PROVIDER = ("short_rules_provider", RefusalStage.DISPATCH_BOUNDARY, False, "Use native Codex with the exact gpt-6.3-astra model.")
    SHORT_MODE = ("short_rules_mode", RefusalStage.DISPATCH_BOUNDARY, False, "Only ordinary workspace-write workers may use short rules.")
    SHORT_REVIEW = ("short_rules_review", RefusalStage.DISPATCH_BOUNDARY, False, "Review tasks require the full rules.")
    SHORT_ADVISORY = ("short_rules_advisory", RefusalStage.DISPATCH_BOUNDARY, False, "Advisory tasks require the full rules.")
    SHORT_LANGUAGE = ("short_rules_language", RefusalStage.DISPATCH_BOUNDARY, False, "Language and curriculum work require the full rules.")
    SHORT_CLASSIFICATION = ("short_rules_classification", RefusalStage.DISPATCH_BOUNDARY, False, "Declare --research-role author and --research-task-family code.")
    SHORT_SCOPE = ("short_rules_scope", RefusalStage.DISPATCH_BOUNDARY, False, "Declare literal owned source files covering the whole task.")
    SHORT_SECURITY = ("short_rules_security", RefusalStage.DISPATCH_BOUNDARY, False, "Security-sensitive scope requires the full rules.")
    SHORT_CONTENT = ("short_rules_content", RefusalStage.DISPATCH_BOUNDARY, False, "Content paths require the full rules.")
    SHORT_BINDING = ("short_rules_binding", RefusalStage.DISPATCH_BOUNDARY, False, "Restore the verified short rules and their dispatch binding.")

    READ_ONLY_BOUNDARY = ("read_only_boundary", RefusalStage.DISPATCH_BOUNDARY, False, "Restore the required read-only boundary or choose an eligible route.")
    WORKSPACE_SOURCES_BOUNDARY = ("workspace_sources_boundary", RefusalStage.DISPATCH_BOUNDARY, False, "Restore the required Sources boundary for the workspace.")
    NATIVE_BOUNDARY = ("native_boundary", RefusalStage.DISPATCH_BOUNDARY, False, "Restore the required native filesystem boundary.")
    PUSH_GATE = ("push_gate", RefusalStage.DISPATCH_BOUNDARY, False, "Install the push gate the settings declare for this repository, or choose a server that has it.")
    WORKER_READ_ONLY_BOUNDARY = ("worker_read_only_boundary", RefusalStage.WORKER_BOUNDARY, False, "Restore the read-only boundary in the worker environment.")
    WORKER_FILESYSTEM_BOUNDARY = ("worker_filesystem_boundary", RefusalStage.WORKER_BOUNDARY, False, "Repair the worker filesystem boundary before relaunching.")
    WORKER_AGY_BOUNDARY = ("worker_agy_boundary", RefusalStage.WORKER_BOUNDARY, False, "Repair the AGY filesystem boundary before relaunching.")

    REVIEW_REPO_REQUIRED = ("review_repo_required", RefusalStage.REVIEW_TARGET, False, "Supply the registered repository for the pull request.")
    REVIEW_CWD_CONFLICT = ("review_cwd_conflict", RefusalStage.REVIEW_TARGET, False, "Request a fresh review checkout for this pull request.")
    REVIEW_PR_UNAVAILABLE = ("review_pr_unavailable", RefusalStage.REVIEW_TARGET, False, "Verify the pull request target and restore forge access if needed.")
    REVIEW_BRANCH_INVALID = ("review_branch_invalid", RefusalStage.REVIEW_TARGET, False, "Verify the pull request's head branch.")
    REVIEW_BRANCH_MISMATCH = ("review_branch_mismatch", RefusalStage.REVIEW_TARGET, False, "Use the pull request's current head branch.")
    REVIEW_HEAD_MISMATCH = ("review_head_mismatch", RefusalStage.REVIEW_TARGET, False, "Resolve the current pull request head and pin a fresh review.")
    REVIEW_TIER_UNAVAILABLE = ("review_tier_unavailable", RefusalStage.REVIEW_TARGET, False, "Verify the changed files and resolve the review tier again.")

    REVIEW_AUTHORSHIP_UNAVAILABLE = ("review_authorship_unavailable", RefusalStage.REVIEW_AUTHORSHIP, False, "Repair or verify author attribution for the reviewed range.")
    REVIEW_SELF = ("review_self", RefusalStage.REVIEW_AUTHORSHIP, False, "Choose a reviewer who did not author the reviewed work.")
    REVIEW_INDEPENDENCE = ("review_independence", RefusalStage.REVIEW_ELIGIBILITY, False, "Choose a reviewer with an eligible independent model family.")
    REVIEW_REVIEWER_INELIGIBLE = ("review_reviewer_ineligible", RefusalStage.REVIEW_ELIGIBILITY, False, "Resolve an eligible reviewer for this scope and tier.")
    REVIEW_OUTSIDE_REVIEW = ("review_outside_review", RefusalStage.REVIEW_ELIGIBILITY, False, "Check the status and verdict of the outside-family review.")
    REVIEW_SUBJECT_INVALID = ("review_subject_invalid", RefusalStage.REVIEW_ELIGIBILITY, False, "Resolve the protected review subject and its exclusions.")
    REVIEW_SUBJECT_EXCLUDED = ("review_subject_excluded", RefusalStage.REVIEW_ELIGIBILITY, False, "Choose a reviewer outside the protected subject's excluded seats and families.")

    REVIEW_CI_FAILED = ("review_ci_failed", RefusalStage.REVIEW_CI, False, "Fix the failed required check or verify exact-head CI infrastructure evidence.")
    REVIEW_CI_UNAVAILABLE = ("review_ci_unavailable", RefusalStage.REVIEW_CI, True, "Wait for required check data to become readable.")
    REVIEW_CI_UNVERIFIABLE = ("review_ci_unverifiable", RefusalStage.REVIEW_CI, False, "Verify the pull request head and the required check rollup.")
    REVIEW_CI_INCOHERENT = ("review_ci_incoherent", RefusalStage.REVIEW_CI, True, "Wait for pending required checks to settle and recheck the rollup.")
    REVIEW_BUDGET_EXHAUSTED = ("review_budget_exhausted", RefusalStage.REVIEW_BUDGET, False, "Continue in a fresh pull request on the CTO's order, or ask the CTO for one more round.")
    REVIEW_BUDGET_UNAVAILABLE = ("review_budget_unavailable", RefusalStage.REVIEW_BUDGET, False, "Restore the review budget's required evidence.")
    REVIEW_BUDGET_LOCK = ("review_budget_lock", RefusalStage.REVIEW_BUDGET, False, "Restore access to the review budget lock.")

    REVIEW_ATTEMPT_OPTIONS = ("review_attempt_options", RefusalStage.REVIEW_INPUTS, False, "Correct the bound review access, account, identity or output options.")
    REVIEW_MANIFEST = ("review_manifest", RefusalStage.REVIEW_INPUTS, False, "Verify and rebind the review manifest.")
    REVIEW_PROMPT = ("review_prompt", RefusalStage.REVIEW_INPUTS, False, "Render the review prompt again from the bound inputs.")
    REVIEW_PIN_MISMATCH = ("review_pin_mismatch", RefusalStage.REVIEW_INPUTS, False, "Reconcile the pinned review inputs with the checkout.")
    REVIEW_TOOLS_REQUIRED = ("review_tools_required", RefusalStage.REVIEW_INPUTS, False, "Grant the required tools through the review contract.")

    REVIEW_RULES_BINDING = ("review_rules_binding", RefusalStage.REVIEW_SETUP, False, "Restore the bound review rules and render the prompt again.")
    REVIEW_PROMPT_CHANGED = ("review_prompt_changed", RefusalStage.REVIEW_SETUP, False, "Render and bind the review prompt again.")
    REVIEW_TREE_CHANGED = ("review_tree_changed", RefusalStage.REVIEW_SETUP, False, "Reconcile the prepared checkout with the review manifest pins.")
    REVIEW_TRACE_BINDING = ("review_trace_binding", RefusalStage.REVIEW_SETUP, False, "Repair the trace binding for the review attempt.")
    REVIEW_ACCOUNT_BINDING = ("review_account_binding", RefusalStage.REVIEW_SETUP, False, "Bind an eligible account before launching the review.")
    REVIEW_ATTEMPT_CLAIM = ("review_attempt_claim", RefusalStage.REVIEW_SETUP, False, "Verify the review attempt claim and prepare a fresh attempt if needed.")
    REVIEW_ISOLATION_SETUP = ("review_isolation_setup", RefusalStage.REVIEW_SETUP, False, "Repair review isolation and its required inputs.")
    REVIEW_MANIFEST_CHANGED = ("review_manifest_changed", RefusalStage.REVIEW_SETUP, False, "Rebind the review manifest and prepare a fresh attempt.")
    REVIEW_TOOL_CONFIG = ("review_tool_config", RefusalStage.REVIEW_SETUP, False, "Repair the bound review tool configuration.")
    REVIEW_RUNTIME_UNAVAILABLE = ("review_runtime_unavailable", RefusalStage.REVIEW_LAUNCH, False, "Restore the required review runtime or choose an eligible route.")
    REVIEW_RULES_UNAVAILABLE = ("review_rules_unavailable", RefusalStage.REVIEW_LAUNCH, False, "Restore the review runtime's required rules.")
    REVIEW_FILESYSTEM_BOUNDARY = ("review_filesystem_boundary", RefusalStage.REVIEW_BOUNDARY, False, "Repair the formal review filesystem boundary.")

    def __new__(cls, code: str, stage: RefusalStage, retryable: bool, message: str):
        member = str.__new__(cls, code)
        member._value_ = code
        member.stage = stage
        member.retryable = retryable
        member.message = message
        return member

    @property
    def bucket(self) -> StartRefusal:
        if self.stage is RefusalStage.DISPATCH_ACCOUNT:
            return StartRefusal.ACCOUNT
        if self.stage is RefusalStage.DISPATCH_CAPACITY:
            return StartRefusal.CAPACITY
        if self.stage in {RefusalStage.DISPATCH_BOUNDARY, RefusalStage.WORKER_BOUNDARY, RefusalStage.REVIEW_BOUNDARY}:
            return StartRefusal.BOUNDARY
        return StartRefusal.REVIEW_SETUP


REFUSAL_REASONS_BY_CODE = {reason.value: reason for reason in RefusalReason}


class RefusalError(ValueError):
    """The existing CLI error, with a separate safe reason for the refusal record."""

    def __init__(self, reason: RefusalReason, detail: str):
        super().__init__(detail)
        self.refusal_reason = reason


def _format_refusal_error(reason: StartRefusal, detail: str | None) -> str:
    """Keep the typed refusal code and a bounded single-line detail message."""
    reason_text = str(reason)
    cleaned = " ".join("".join(ch if ch.isprintable() else " " for ch in (detail or "")).split())
    if not cleaned or cleaned == reason_text:
        return reason_text
    message = cleaned if cleaned.startswith(f"{reason_text}:") else f"{reason_text}: {cleaned}"
    if len(message) > _MAX_REFUSAL_ERROR_CHARS:
        return f"{message[:_MAX_REFUSAL_ERROR_CHARS - 3]}..."
    return message


def observe_job(record: dict, observation: dict, *, refused: dict | None = None) -> None:
    """Isolate telemetry failures from both the launch and the original refusal."""
    # Keep a usable receipt even if the optional observer or its data cannot be loaded.
    fallback = {"schema": "job-shadow.v1", "shadow_only": True, "reason": "shadow_unavailable",
                "actual_model": record.get("model") if refused is None else None,
                "actual_pool": record.get("credit_pool") if refused is None else None,
                "model": None, "pool": None, "match": None}
    record["job_shadow"] = fallback
    with suppress(Exception):
        from lu_machinery.dispatcher import job_routing

        # No mutable launch options or scope cross the observation boundary.
        source = record if refused is None else {**refused, **record, "mode": observation["mode"]}
        fields = ("agent", "model", "mode", "repo", "claude_account", "codex_account", "agy_account",
                  "research_role", "research_task_family", "review_profile", "review_author_model", "pr",
                  "review_risk", "review_mode", "require_review_verdict", "language_lane", "advisory_role")
        task: dict[str, Any] = {key: source.get(key) for key in fields}
        task["owned_paths"] = tuple(source.get("owned_paths") or source.get("owned_path") or ())
        if source.get("orchestrator"):
            task["orchestrator"] = True
        if source.get("review_attempt"):
            task["require_review_verdict"] = True
        task["credit_pool"] = source.get("credit_pool") or (record.get("admission") or {}).get("pacing", {}).get("pool")
        if refused is None:
            fallback["actual_pool"] = task["credit_pool"]
        receipt = job_routing.shadow(task, observation["kind"], observation.get("budget"), refused=refused is not None)
        record_json(receipt)  # malformed or non-finite readings must never break publication
        record["job_shadow"] = receipt


def record_admission_refusal(
    requested_task_id: str | None,
    agent: str,
    metadata: dict,
    reason: StartRefusal,
    *,
    hold: dict | None = None,
    detail: str | None = None,
    refusal_reason: RefusalReason | None = None,
    admission: dict | None = None,
    trace: dict | None = None,
    observation: dict | None = None,
) -> None:
    """Keep the announced run or an attributed worktree findable without consuming a retryable id.

    Both paths carry the attempt's trace identity: the dispatch's own (``trace``), else its hold's, else a new one.
    The dispatch context may also carry its observed request time and verified review-author link.
    """
    from lu_machinery.dispatcher import item_owner, ownership

    when = now()
    refusal_id = uuid.uuid4().hex
    record: dict[str, Any] = {name: metadata.get(name) for name in (
        "model", "effort", "mode", "repo", "pr", "pinned_head", "research_task_family", "data_class",
    )}
    if metadata.get("rules") == "short":
        record["requested_rules"] = "short"
    record.update(
        schema_version=2, task_id=refusal_id, requested_task_id=requested_task_id,
        agent=agent, run_nonce=uuid.uuid4().hex, status="failed", never_started_reason=reason,
        started_at=when, finished_at=when, duration_s=0, pid=None, provider_pgid=None, usage=None,
        error=_format_refusal_error(reason, detail),
        review_profile=metadata.get("review_profile"), review_risk=metadata.get("risk"),
        review_author_model=metadata.get("review_author_model"),
    )
    if refusal_reason is not None and refusal_reason.bucket == reason:
        record["refusal_reason"] = str(refusal_reason)
    record.update(_refusal_trace(trace, hold))
    for name in ("requested_at", "review_author_span"):
        if trace is not None and name in trace:
            record[name] = trace[name]
    if admission is not None:
        record["admission"] = admission
    elif hold is not None and isinstance(hold.get("admission"), dict):
        record["admission"] = hold["admission"]
    from lu_machinery.orchestration.dispatch_admission import (
        ADMISSION_CLASS_DEFERRED,
        ADMISSION_CLASS_KEY,
        is_transient_admission_deferral,
    )

    if is_transient_admission_deferral(
        never_started_reason=reason,
        refusal_reason=refusal_reason if refusal_reason is not None and refusal_reason.bucket == reason else None,
        admission=record.get("admission"),
        detail=detail,
    ):
        record[ADMISSION_CLASS_KEY] = ADMISSION_CLASS_DEFERRED
    if observation is not None:
        observe_job(record, observation, refused=metadata)
    if hold is not None:
        task_id = hold["task_id"]
        path = record_path(task_id)
        with task_state_lock(path):
            current = read(task_id, missing_ok=True)
            if not (current is not None and current.get("run_nonce") == hold["run_nonce"]
                    and current.get("admission_hold") == hold["admission_hold"]
                    and current.get("status") == "spawning" and "prompt_file" not in current):
                return  # A caller cannot settle another run or a hold already handed to a supervisor.
            record["started_at"] = hold["started_at"]
            # Admitted, then refused during setup: a refusal under a new id keeps the hold's admission wait.
            record.update(requested_at=hold.get("requested_at") or record.get("requested_at"),
                          admitted_at=hold_admitted_at(hold),
                          worktree_reserved_at=current.get("worktree_reserved_at"))
            elapsed = datetime.fromisoformat(when) - datetime.fromisoformat(hold["started_at"])
            record["duration_s"] = max(0, elapsed.total_seconds())
            announced = trace is not None and trace.get("announced_run_nonce") == hold["run_nonce"]
            if announced or worktree_may_exist(current.get("worktree_path")):
                current.update(record, task_id=task_id, run_nonce=hold["run_nonce"], repo=current.get("repo", record["repo"]))
                _write(path, current)
                record = current
    if record["task_id"] == refusal_id:
        # Keep the requested id free. Use the same handover (including its retry
        # on lost mail) as a supervisor, without inventing a launched child.
        orderer = os.environ.get(ownership.TASK_ID_ENV) or metadata.get("initiator")
        if orderer:
            record.update(owner=refusal_id, deputy=orderer)
        _write(record_path(refusal_id), record, exclusive=True)
    item_owner.hand_over([record])


def _refusal_trace(trace: dict | None, hold: dict | None) -> dict:
    """The trace fields a refusal record carries: a valid given trace, else the hold's, else a new root trace."""
    from lu_machinery.telemetry import emit

    for source in (trace, hold):
        if isinstance(source, dict) and (valid := emit.trace_of(source)) is not None:
            parent = source.get("parent_span_id")
            if emit.valid_span_id(parent):
                valid["parent_span_id"] = str(parent)
            return valid
    return emit.mint_trace()


def worktree_may_exist(path: str | None) -> bool:
    if not path:
        return False
    try:
        Path(path).lstat()
    except FileNotFoundError:
        return False
    except OSError:
        pass  # Keep ownership if the check could not prove absence.
    return True


def _proven_absent(path: Path) -> bool:
    """True when ``path`` has no directory entry and its nearest existing ancestor is a reachable directory.

    A dangling link anywhere on the way (the record name, the archive or the
    tasks directory itself) or an ancestor that cannot be stated proves
    nothing, so it is ``TASK_RECORD_UNREADABLE``; a tasks directory that does
    not exist yet below a real directory is an empty store.
    """
    probe = path
    while True:
        try:
            os.lstat(probe)
        except FileNotFoundError:
            if probe.parent == probe:
                return True
            probe = probe.parent
            continue
        except OSError as exc:
            raise TaskRecordError("TASK_RECORD_UNREADABLE") from exc
        break
    if probe == path:
        return False  # an entry exists: a dangling link or one written since the stat
    try:
        return S_ISDIR(os.stat(probe).st_mode)
    except OSError as exc:
        raise TaskRecordError("TASK_RECORD_UNREADABLE") from exc


def _locate_record(tasks_root: Path, task_id: str) -> Path | None:
    """The hot record, else the archived one; ``None`` only when both are proven absent.

    The archive is consulted only after the hot name is proven absent, so an
    unusable hot entry never lets an older archived copy answer. Absence needs
    ``_proven_absent``; an access failure, a non-regular entry, a dangling link
    or any other error is ``TASK_RECORD_UNREADABLE``. (``locate_task_record``
    uses ``is_file()``, which on 3.14 answers False on an access failure.)
    """
    for candidate in (task_record_path(tasks_root, task_id), archived_task_record_path(tasks_root, task_id)):
        for attempt in range(2):
            try:
                if S_ISREG(os.stat(candidate).st_mode):
                    return candidate
            except FileNotFoundError:
                if _proven_absent(candidate):
                    break
                # A concurrent writer may create the record between os.stat and _proven_absent's os.lstat.
                if attempt == 0:
                    continue
            except OSError as exc:
                raise TaskRecordError("TASK_RECORD_UNREADABLE") from exc
            raise TaskRecordError("TASK_RECORD_UNREADABLE")  # a dangling link, a non-regular entry or no reachable directory
    return None


def read(task_id: str, nonce: str | None = None, *, missing_ok=False, tasks_root: Path | None = None) -> dict | None:
    """The task's record, hot or archived; ``None`` with ``missing_ok`` only when no record is proven to exist."""
    _validate_task_id(task_id)
    root = tasks_dir() if tasks_root is None else tasks_root
    for attempt in range(2):
        path = _locate_record(root, task_id)
        if path is None:
            if missing_ok:
                return None
            raise ValueError("task not found")
        try:
            record = _read_path(path)
        except TaskRecordError as exc:
            # An unused hold may be unlinked or a record archived between _locate_record and open.
            if attempt == 0 and isinstance(exc.__cause__, FileNotFoundError):
                continue
            raise
        if nonce is not None and record.get("run_nonce") != nonce:
            raise ValueError("run nonce mismatch")
        return record
    raise TaskRecordError("TASK_RECORD_UNREADABLE")


def task_page(task_id: str) -> str | None:
    """The content page (``<kind>/<slug>``) the task's record names, or ``None``.

    ``None`` also for a name no task can have (a message's sender may be a seat), for another task's record under
    this name and for one that cannot be read: a missing label never stops a launch or a message, so that is only logged.
    """
    from lu_machinery.telemetry.emit import page_reference

    try:
        record_path(task_id)
    except ValueError:
        return None
    try:
        record = read(task_id, missing_ok=True)
    except (OSError, ValueError) as exc:
        logging.getLogger(__name__).warning("the page of a task is unknown: %s", type(exc).__name__)
        return None
    return page_reference(record.get("page")) if record and record.get("task_id") == task_id else None


def _read_path(path: Path) -> dict:
    try:
        text = _read_record_text(path)  # a non-regular entry since the lookup is an OSError too
    except OSError as exc:  # access denied, or moved since the lookup: its content was never seen
        raise TaskRecordError("TASK_RECORD_UNREADABLE") from exc
    except UnicodeDecodeError as exc:  # read, but not text
        raise TaskRecordError("TASK_RECORD_DAMAGED") from exc
    try:
        record = json_depth.loads(text, max_depth=_JSON_MAX_DEPTH)
        if not isinstance(record, dict):
            raise ValueError("not an object")
    except (ValueError, RecursionError) as exc:
        raise TaskRecordError("TASK_RECORD_DAMAGED") from exc
    record["result_file"] = relocated_result_file(path, record.get("result_file"))
    return record


def read_for_wait(task_id: str, nonce: str | None) -> dict | None:
    """Only wait may follow a nonce into superseded history. Writers must never mutate it."""
    try:
        return read(task_id, nonce)
    except ValueError as exc:
        moved = isinstance(exc, TaskRecordError) and isinstance(exc.__cause__, FileNotFoundError)
        if nonce is None or not (moved or str(exc) in {"task not found", "run nonce mismatch"}):
            raise
        # A relaunch links the stamped name before unlinking the hot one. Serialize the
        # fallback scan with archive/restore and preserve the original error on a miss.
        record = _wait_history(task_id, nonce)
        if record is not None:
            return record
        raise


def _wait_history(task_id: str, nonce: str, *, root: Path | None = None) -> dict | None:
    """Read an exact terminal run for a waiter or deferred settlement, without modifying history."""
    root = root if root is not None else record_path(task_id).parent
    try:
        with task_archive_lock(root):
            for directory in (root, root / ARCHIVE_DIR_NAME):
                try:
                    names = os.listdir(directory)
                except FileNotFoundError:
                    if _proven_absent(directory):
                        continue
                    raise
                for name in candidate_task_record_names(task_id, names):
                    record = _read_path(directory / name)
                    if record.get("task_id") != task_id or record.get("run_nonce") != nonce:
                        continue
                    status = record.get("status")
                    if not isinstance(status, str) or status not in TERMINAL:
                        raise TaskRecordError("TASK_RECORD_DAMAGED")
                    return record
    except OSError as exc:
        raise TaskRecordError("TASK_RECORD_UNREADABLE") from exc
    return None


def replace(record: dict, path: Path | None = None, *, require_existing: bool = False,
            settlement_retry: bool = False) -> None:
    """Publish the record, without a new settlement event for an unchanged status on an hourly retry."""
    _write(path or record_path(record["task_id"]), record, require_existing=require_existing,
           settlement_retry=settlement_retry)


def clear_non_finite_fields(record: dict) -> str | None:
    """Set each top-level field holding NaN or an infinity to ``None`` (#1440); the first refusal's code, or ``None``.

    A provider can report such a number (for example in ``usage``), which the writer refuses, so the failure
    record clears that field and names it in its error instead; ``dispatch list`` clears its output copy the
    same way, so one such record never makes the whole listing invalid JSON. A value this cannot clear (a non-finite key at
    the top level) refuses as ``TaskRecordNonFinite``.
    """
    first: str | None = None
    cleared: set[Any] = set()
    while True:
        try:
            record_json(record)
            return first
        except NonFiniteRecordValue as exc:
            key = exc.field[0] if exc.field else None
            if key not in record or key in cleared:
                raise TaskRecordNonFinite(exc) from exc
            first = first or exc.code
            cleared.add(key)
            record[key] = None


def publish_failed_record(record: dict, path: Path) -> None:
    """Recover a damaged supervisor record as failure, never overwrite another run.

    A record proven absent (``_proven_absent``: no entry, below a reachable directory) is published again
    as ``TASK_RECORD_DAMAGED``, and so is one whose content is not a UTF-8 JSON object. A record the writer refuses for a
    non-finite number is published with that field cleared and its ``TASK_RECORD_NON_FINITE`` code as the
    error. Oversized records similarly clear the largest field and publish its ``TASK_RECORD_TOO_LARGE`` code.
    Any other read error (a dangling link, whose target may be another run's record, a non-regular
    entry, an access failure) leaves the record unable to prove it is this run's, and a lock or write error
    leaves the failure unpublished: each is a typed ``TASK_RECORD_IO_ERROR``. A worktree already reaped keeps
    its ``removed`` disposition.
    """
    try:
        with task_state_lock(path):
            try:
                current = json_depth.loads(_read_record_text(path), max_depth=_JSON_MAX_DEPTH)
            except FileNotFoundError as exc:
                try:
                    absent = _proven_absent(path)
                except TaskRecordError:
                    absent = False
                if not absent:
                    raise exc  # a dangling link or an unreachable directory: TASK_RECORD_IO_ERROR below
                current = None
            except (ValueError, RecursionError):  # bytes that are not a UTF-8 JSON document
                current = None
            if (isinstance(current, dict) and isinstance(current.get("run_nonce"), str)
                    and current["run_nonce"] != record["run_nonce"]):
                raise TaskRecordError("TASK_RECORD_REPLACED: run nonce mismatch")
            error = clear_non_finite_fields(record)
            try:
                _bounded_with_shadow(record)
            except OversizedTaskRecord as exc:
                if exc.field in {"task_id", "run_nonce", "schema_version", "status"}:
                    raise TaskRecordTooLarge(exc) from exc
                record[exc.field] = None
                error = error or exc.code
            record.update(status="cancelled" if record.get("status") == "cancelled" else "crashed",
                          error=error or "TASK_RECORD_DAMAGED", finished_at=now())
            if record.get("worktree_disposition") != "removed":
                record.update(worktree_disposition="retained", worktree_disposition_reason="task_record_damaged")
            already_terminal = isinstance(current, dict) and current.get("status") in TERMINAL
            while True:
                try:
                    _write_atomic(path, record, exclusive=False, export_otlp=not already_terminal)
                    break
                except TaskRecordTooLarge as exc:
                    # The supervisor uses these fields to identify the run and decide whether reaping is safe.
                    if exc.field in {
                        "task_id", "run_nonce", "schema_version", "status", "error", "finished_at",
                        "worktree_disposition", "worktree_disposition_reason",
                    }:
                        raise
                    if record.get(exc.field) is None:
                        raise
                    record[exc.field] = None
                    error = error or exc.code
                    record["error"] = error
    except OSError as exc:
        raise TaskRecordError(f"TASK_RECORD_IO_ERROR: {type(exc).__name__}") from exc


def _grant_paths_validated(record: dict, paths: list[str]) -> tuple[Path, list[str]]:
    """Return the worktree and the literal grant paths the task's own checkout can already accommodate."""
    from lu_machinery.dispatcher import ownership, placement_base, scope

    root = _grant_worktree(record)

    def validate(raw: str) -> str:
        if (not isinstance(raw, str) or not raw or raw != raw.strip() or "\\" in raw
                or PureWindowsPath(raw).drive or raw.startswith("/") or any(c in raw for c in "*?:")
                or any(unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in raw)
                or any(part in {"", ".", ".."} for part in raw.rstrip("/").split("/"))):
            raise ValueError("grant paths must be literal repository-relative paths without traversal or wildcards")
        path = raw.rstrip("/")
        try:
            resolved = (root / path).resolve()
        except (OSError, RuntimeError) as exc:
            raise ValueError("grant path cannot be resolved inside the worktree") from exc
        if not path or not resolved.is_relative_to(root):
            raise ValueError("grant path escapes the worktree or names its root")
        return path

    paths = sorted(set(validate(path) for path in paths))
    expanded, _ = scope.with_generated_outputs(paths, record.get("repo"))
    paths = list(dict.fromkeys(validate(path) for path in expanded))
    placed = record.get("placement")
    if isinstance(placed, dict) and placed.get("server") not in (None, placement_base.MAIN):
        # The worker edits the peer's checkout, which ``hands_serve.Host.prepare`` makes without sparse rules.
        # The rules of main's worktree, where its commits only land, say nothing about it (#2950).
        return root, paths
    run = ownership._local_git(root)
    sparse = subprocess.run(["git", "-C", str(root), "config", "--bool", "core.sparseCheckout"],
                            capture_output=True, text=True, check=False, timeout=30)
    if sparse.returncode not in {0, 1}:
        raise OSError("cannot inspect sparse checkout")
    if sparse.stdout.strip() == "true":
        accepted = subprocess.run(["git", "-C", str(root), "sparse-checkout", "check-rules", "-z"],
                                  input="\0".join(paths) + "\0", capture_output=True, text=True,
                                  check=True, timeout=30).stdout.split("\0")
        excluded = set(paths) - set(accepted)
        # A directory above an excluded tree would otherwise quietly grant that tree too.
        excluded.update(path[2:] for path in run("ls-files", "-t", "-z", strip=False).split("\0")
                        if path.startswith("S ") and not ownership.outside_owned([path[2:]], paths))
        if excluded:
            raise ValueError("grant path is sparse-excluded: " + ", ".join(sorted(excluded)[:10]))
    return root, paths


def _grant_worktree(record: dict) -> Path:
    if record.get("schema_version") != 2 or record.get("status") != "running" or record.get("settling_at"):
        raise ValueError("grants require a running v2 task that is not settling")
    sealed = ("review_attempt", "advisory_envelope", "advisory_binding_sha256", "advisory_binding",
              "advisory_role", "advisory_task", "driver_brief", "bounded", "bounded_implementation")
    options = record.get("options") or {}
    if record.get("rules_seat") == "short" or options.get("rules") == "short":
        raise RefusalError(RefusalReason.SHORT_SCOPE, "short_rules_scope: the admitted scope is sealed")
    if "orchestrator" in record:
        raise ValueError("grants are refused for orchestrator turns, which write no product paths")
    if (record.get("mode") != "workspace-write"
            or any(record.get(key) is not None for key in sealed)
            or any(options.get(key) not in (None, "None", False, "False", "") for key in sealed)
            or record.get("research_task_family") in {"bounded", "bounded_implementation"}):
        raise ValueError("grants are refused for sealed envelopes and read-only tasks")
    return Path(record["worktree_path"]).resolve(strict=True)


def grant_paths(task_id: str, run_nonce: str, paths: list[str], reason: str, approval_ref: str,
                pull_request: dict | None = None, *, dry_run: bool = False) -> dict:
    """Append attributable approval for an honest worker; caller identity is unauthenticated.

    ``pull_request`` (number, branch, head) is an open one the run gets with its files (``pr_ownership``). The task
    may take one itself when its dispatch put it in its scope (``--pr-scope``).
    ``dry_run`` makes every check and writes nothing.
    """
    from lu_machinery.dispatcher import ownership

    if not reason.strip() or not approval_ref.strip() or not paths:
        raise ValueError("paths, reason and approval-ref must be nonempty")
    caller = os.environ.get(ownership.TASK_ID_ENV)
    in_scope = pull_request is not None and ownership.in_pr_scope(read(task_id, run_nonce), pull_request["number"])
    ancestor, seen = None if in_scope else caller, set()
    while ancestor:
        if ancestor == task_id:
            raise ValueError("self or descendant task cannot grant its own scope")
        if ancestor in seen:
            raise ValueError("caller task ancestry contains a cycle")
        seen.add(ancestor)
        parent = read(ancestor)
        if parent is None:
            raise FileNotFoundError(f"caller task record missing: {ancestor}")
        ancestor = parent.get("parent_task_id")
    path = record_path(task_id)
    snapshot = read(task_id, run_nonce)
    assert snapshot is not None  # read raises when the record is missing
    root, normalized = _grant_paths_validated(snapshot, paths)
    with task_state_lock(path), _path_grant_lock():
        record = read(task_id, run_nonce)
        if record is None:
            raise FileNotFoundError(f"task record missing: {task_id}")
        if _grant_worktree(record) != root:
            raise ValueError("task worktree changed during grant validation")
        ownership.effective_scope(record)
        request = dict(task_id=task_id, run_nonce=run_nonce, owned_paths=normalized,
                       reason=reason, approval_ref=approval_ref,
                       **({"pull_request": pull_request} if pull_request else {}))
        grant = next((old for old in record.get("owned_path_grants", [])
                      if all(old.get(key) == value for key, value in request.items())), None)
        if grant is None:
            grant = dict(request, schema_version=1, grant_id=uuid.uuid4().hex,
                         repository_id=record.get("repository_id"), granted_at=now(),
                         granted_by=caller or os.environ.get("SESSION_HANDOFF_AGENT") or "unknown-seat",
                         granted_by_authenticated=False)
            if not dry_run:
                _write(path, record, grant=grant)
        return dict(task_id=task_id, run_nonce=run_nonce, grant_id=grant["grant_id"],
                    owned_paths=normalized, effective_scope=ownership.effective_scope(record), grant=grant)


def _path_grant_lock() -> AbstractContextManager[None]:
    """Serialize path grants across tasks. Taken after the task's own lock; no task record has this name."""
    return task_state_lock(tasks_dir() / ".path-grants")


def auto_grant_paths(task_id: str, run_nonce: str, paths: list[str], reason: str) -> dict:
    """Grant a task's own request when ``config/path_grants.yaml`` allows every path; else refuse all of it."""
    from lu_machinery.dispatcher import ownership, path_grants

    if not reason.strip() or len(reason) > 500 or not reason.isprintable() or not paths:
        raise ValueError("paths and a one-line reason of at most 500 characters are required")
    path = record_path(task_id)
    read(task_id, run_nonce)  # an unknown task never creates a lock file
    # One lock for all tasks: the ownership check and the grant are one step, so two tasks never get one path.
    with task_state_lock(path), _path_grant_lock():
        if (record := read(task_id, run_nonce)) is None:
            raise ValueError("task record is missing")
        root, normalized = _grant_paths_validated(record, paths)
        if sorted(normalized) != sorted(set(paths)):
            raise path_grants.Refused("not_a_literal_file")
        grant = next((old for old in path_grants.automatic(record) if old["owned_paths"] == normalized), None)
        if grant is None:
            grant = dict(task_id=task_id, run_nonce=run_nonce, owned_paths=normalized, reason=reason,
                         approval_ref=path_grants.RULE, rules=path_grants.check(record, root, normalized),
                         automatic=True, schema_version=1, grant_id=uuid.uuid4().hex,
                         repository_id=record.get("repository_id"), granted_at=now(),
                         granted_by="dispatcher", granted_by_authenticated=False)
            _write(path, record, grant=grant)
        return dict(task_id=task_id, run_nonce=run_nonce, grant_id=grant["grant_id"],
                    owned_paths=normalized, effective_scope=ownership.effective_scope(record), grant=grant)


def note_supervisor_error(path: Path, record: dict, exc: Exception) -> None:
    """Keep the cause for crash recovery without looking up a possibly broken state root."""
    # Exception messages, paths and source lines may contain provider data.
    frame = exc.__traceback__
    while frame and frame.tb_next:
        frame = frame.tb_next
    cause = f"supervisor failed ({type(exc).__name__})"
    if frame:
        cause += f" in {frame.tb_frame.f_code.co_name}:{frame.tb_lineno}"
    with task_state_lock(path):
        current = _current_record(path)
        if (not current or current.get("status") not in ACTIVE or not record.get("run_nonce")
                or current.get("task_id") != path.stem or current.get("run_nonce") != record["run_nonce"]
                or current.get("pid") != record.get("pid")):
            return
        current["supervisor_error"] = cause
        _write_atomic(path, current, exclusive=False)


def begin_settlement(record: dict) -> None:
    """Close grants and refresh them before delivery evidence is collected."""
    path = record_path(record["task_id"])
    with task_state_lock(path):
        try:
            current = read(record["task_id"], record["run_nonce"])
            if not isinstance(current, dict):
                raise ValueError("not an object")
        except (OSError, ValueError, RecursionError) as exc:
            raise TaskRecordError("TASK_RECORD_DAMAGED") from exc
        current["settling_at"] = current.get("settling_at") or now()
        replace(current, path)
        record["settling_at"] = current["settling_at"]
        record["owned_path_grants"] = current.get("owned_path_grants", [])
        if HANDOFF_RECEIPT_KEY in current:
            record[HANDOFF_RECEIPT_KEY] = current[HANDOFF_RECEIPT_KEY]
        for name in ("turn_lease_held_at", "turn_lease_released_at"):
            if name in current:
                record[name] = current[name]
        if CLIENT_CANCEL_NONCE_KEY in current:
            record[CLIENT_CANCEL_NONCE_KEY] = current[CLIENT_CANCEL_NONCE_KEY]
        if current.get("review_attempt"):
            if "log_paths" in current:
                record["log_paths"] = current["log_paths"]
            if record.get("last_output_at") is None:
                record["last_output_at"] = current.get("last_output_at")


CLIENT_CANCEL_NONCE_KEY = "client_cancel_nonce"


# One orchestrator turn's handoff receipt (DRIVERS-1122), a field of its own task record:
# {"schema": HANDOFF_RECEIPT_SCHEMA, "receipt_id": <sha256>, "stream": "epic:<N>", "task_id": <id>,
#  "run_nonce": <nonce>, "handoff_ref": <the handoff note's id>, "outcome": "done"|"blocked"|"handoff",
#  "recorded_at": <ISO-8601 UTC>}.
# receipt_id is the SHA-256 of the compact JSON list [schema, stream, task_id, run_nonce, handoff_ref, outcome].
HANDOFF_RECEIPT_KEY = "orchestrator_handoff_receipt"
HANDOFF_RECEIPT_SCHEMA = "lu.dispatch.orchestrator-handoff-receipt.v1"
HANDOFF_RECEIPT_OUTCOMES = frozenset({"done", "blocked", "handoff"})
_HANDOFF_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:#/-]{0,255}")
_HANDOFF_RECEIPT_FIELDS = frozenset({
    "schema", "receipt_id", "stream", "task_id", "run_nonce", "handoff_ref", "outcome", "recorded_at",
})
DRIVER_STATE_CLI_ENV = "LU_DRIVER_STATE_CLI"
DRIVER_STATE_CLI_DEFAULT = "lu-driver-state"
_DRIVER_STATE_TIMEOUT_S = 30
HANDOFF_NOTE_FUTURE_SKEW_SECONDS = 30.0


# Driver-state Postgres export formats created_utc with either a space or T separator.
_DRIVER_STATE_UTC = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)")


# Covers a clock set back during a run, a peer's clock, and the setup between creating the tree and started_at.
_RUN_CUTOFF_MARGIN_S = 3600.0  # not-a-parameter: part of the proof that run_cutoff gives, not a setting to tune


def run_cutoff(run: dict) -> float | None:
    """Epoch seconds that every record naming ``run``, its tree or its processes was written after.

    Its children, its tree's borrowers and its handoff note all begin after its ``started_at``, or in the moments
    of setup before it, so a scan for them skips older files (``task_record_store.written_before``). None, which
    skips nothing, when that time is missing, malformed or in the future.
    """
    started = parse_utc_timestamp(run.get("started_at"))
    if started is None or started > datetime.now(UTC):
        return None
    return started.timestamp() - _RUN_CUTOFF_MARGIN_S


def _parse_driver_state_utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not _DRIVER_STATE_UTC.fullmatch(value):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def handoff_receipt_id(
    stream: str, task_id: str, run_nonce: str, handoff_ref: str, outcome: str = "done",
) -> str:
    key = [HANDOFF_RECEIPT_SCHEMA, stream, task_id, run_nonce, handoff_ref, outcome]
    return digest(json.dumps(key, separators=(",", ":")).encode())


def _driver_state_cli() -> str | None:
    name = os.environ.get(DRIVER_STATE_CLI_ENV, DRIVER_STATE_CLI_DEFAULT)
    if not name:
        return None
    return shutil.which(name)


def strict_task_inventory(
    *, include_archive: bool = True, match_record: Callable[[dict], bool] = lambda _record: True,
) -> list[dict]:
    """Verify every task record under hot (and archive) while holding ``task_archive_lock``; return the matching ones."""
    from lu_machinery.orchestration.dispatch_admission import iter_strict_task_inventory

    return [record for record in iter_strict_task_inventory(tasks_dir(), include_archive=include_archive)
            if match_record(record)]


def _handoff_ref_reuse_refusal(record: dict, stream: str, refs: set[str]) -> str | None:
    """Return a refusal when another turn on ``stream`` already referenced any ref in ``refs`` or history is unreadable.

    The caller has proven that the note was created after this turn started, so no older file can reference it.
    """
    from lu_machinery.orchestration.dispatch_admission import iter_strict_task_inventory

    own_task = record.get("task_id")
    own_nonce = record.get("run_nonce")
    try:
        for other in iter_strict_task_inventory(tasks_dir(), not_before=run_cutoff(record)):
            if other.get("task_id") == own_task and other.get("run_nonce") == own_nonce:
                continue
            receipt = other.get(HANDOFF_RECEIPT_KEY)
            if receipt is None:
                continue
            if not isinstance(receipt, dict):
                return f"orchestrator_handoff_note_unverified: malformed handoff receipt on {other['task_id']}"
            if receipt.get("stream") != stream:
                continue
            other_ref = receipt.get("handoff_ref")
            if not isinstance(other_ref, str):
                return f"orchestrator_handoff_note_unverified: malformed handoff_ref on {other['task_id']}"
            if other_ref in refs:
                return "orchestrator_handoff_note_reused: handoff_note is already referenced by another turn on this stream"
    except ValueError as exc:
        return f"orchestrator_handoff_note_unverified: {exc}"
    except OSError:
        return "orchestrator_handoff_note_unverified: cannot inspect task records for handoff_note reuse"
    return None


def verify_handoff_note(record: dict, stream: str, handoff_ref: str) -> str | None:
    """Verify the referenced driver-state handoff_note via ``lu-driver-state show``, or return a typed refusal."""
    from lu_machinery.dispatcher.environment import stream_lane

    try:
        expected_lane = stream_lane(stream)
    except ValueError as exc:
        return f"orchestrator_handoff_note_unverified: {exc}"
    started = parse_utc_timestamp(record.get("started_at"))
    if started is None:
        return "orchestrator_handoff_note_unverified: turn started_at timestamp is missing or invalid"
    cli = _driver_state_cli()
    if not cli:
        return "orchestrator_handoff_note_unverified: lu-driver-state CLI is unavailable"
    try:
        completed = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            [cli, "show", "--", handoff_ref],
            capture_output=True,
            text=True,
            timeout=_DRIVER_STATE_TIMEOUT_S,
            check=False,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return f"orchestrator_handoff_note_unverified: lu-driver-state show failed ({type(exc).__name__})"
    if completed.returncode != 0:
        return f"orchestrator_handoff_note_missing: lu-driver-state show exited {completed.returncode}"
    try:
        note = json_depth.loads(completed.stdout, max_depth=_JSON_MAX_DEPTH)
    except (ValueError, RecursionError):
        return "orchestrator_handoff_note_invalid: lu-driver-state show returned invalid JSON"
    if not isinstance(note, dict):
        return "orchestrator_handoff_note_invalid: lu-driver-state show did not return a note object"
    note_id = note.get("id")
    note_alias = note.get("alias")
    if note_alias is not None and not isinstance(note_alias, str):
        return "orchestrator_handoff_note_invalid: note alias must be a string or null"
    valid_refs = {note_id} if isinstance(note_id, str) and note_id else set()
    if isinstance(note_alias, str) and note_alias:
        valid_refs.add(note_alias)
    if not isinstance(note_id, str) or not note_id or handoff_ref not in valid_refs:
        return "orchestrator_handoff_note_invalid: note identity does not match handoff_ref"
    if note.get("kind") != "handoff_note":
        return f"orchestrator_handoff_note_wrong_kind: expected kind handoff_note, got {note.get('kind')!r}"
    status = note.get("status")
    if not isinstance(status, str) or not status or status in ("done", "dropped"):
        return f"orchestrator_handoff_note_invalid: handoff_note status {status!r} is not active"
    if note.get("lane") != expected_lane:
        return f"orchestrator_handoff_note_wrong_lane: expected lane {expected_lane!r}, got {note.get('lane')!r}"
    created = _parse_driver_state_utc(note.get("created_utc"))
    if created is None:
        return "orchestrator_handoff_note_invalid: handoff_note created_utc is missing or invalid"
    if created <= started:
        return "orchestrator_handoff_note_reused: handoff_note was created before or at turn start"
    observed_at = datetime.now(UTC)
    if created > observed_at + timedelta(seconds=HANDOFF_NOTE_FUTURE_SKEW_SECONDS):
        return "orchestrator_handoff_note_future: handoff_note created_utc is in the future"
    refs = {handoff_ref, note_id}
    if isinstance(note_alias, str) and note_alias:
        refs.add(note_alias)
    if reuse_refusal := _handoff_ref_reuse_refusal(record, stream, refs):
        return reuse_refusal
    return None


def handoff_receipt_refusal(record: dict) -> str | None:
    """Why ``record`` carries no valid handoff receipt for its own stream, task and run, or None when it does."""
    from lu_machinery.orchestration.dispatch_admission import orchestrator_stream

    receipt = record.get(HANDOFF_RECEIPT_KEY)
    if receipt is None:
        return "orchestrator_handoff_receipt_missing"
    try:
        stream = orchestrator_stream(record)
    except ValueError:
        stream = None
    expected = dict(schema=HANDOFF_RECEIPT_SCHEMA, stream=stream, task_id=record.get("task_id"),
                    run_nonce=record.get("run_nonce"))
    outcome = receipt.get("outcome") if isinstance(receipt, dict) else None
    if (not isinstance(receipt, dict) or stream is None or set(receipt) != _HANDOFF_RECEIPT_FIELDS
            or parse_utc_timestamp(receipt.get("recorded_at")) is None
            or not isinstance(outcome, str) or outcome not in HANDOFF_RECEIPT_OUTCOMES
            or any(receipt.get(key) != value for key, value in expected.items())
            or not isinstance(receipt.get("handoff_ref"), str) or not _HANDOFF_REF.fullmatch(receipt["handoff_ref"])
            or receipt.get("receipt_id") != handoff_receipt_id(stream, record["task_id"], record["run_nonce"],
                                                               receipt["handoff_ref"], outcome)):
        return "orchestrator_handoff_receipt_invalid"
    return None


def record_handoff_receipt(
    task_id: str, run_nonce: str, stream: str, handoff_ref: str, outcome: str = "done",
) -> dict:
    """Record the running orchestrator turn's one handoff receipt; an identical retry returns the first.

    Only the turn itself records it (its own dispatched task id), while it runs and before settlement
    starts; a different receipt for the same run refuses. The referenced handoff_note is verified via
    ``lu-driver-state show`` before the receipt is written.
    """
    from lu_machinery.dispatcher import ownership
    from lu_machinery.orchestration.dispatch_admission import orchestrator_stream

    if os.environ.get(ownership.TASK_ID_ENV) != task_id:
        raise ValueError("handoff_receipt_refused: only the orchestrator turn itself records its handoff receipt")
    if not isinstance(handoff_ref, str) or not _HANDOFF_REF.fullmatch(handoff_ref):
        raise ValueError("handoff_receipt_refused: --handoff-ref must be 1-256 characters of letters, digits and ._:#/-, "
                         "starting with a letter or digit")
    if not isinstance(outcome, str) or outcome not in HANDOFF_RECEIPT_OUTCOMES:
        raise ValueError("handoff_receipt_refused: --outcome must be one of done, blocked, handoff")
    path = record_path(task_id)
    with task_state_lock(path):
        record = read(task_id, run_nonce)
        if record is None:
            raise ValueError("task not found")
        try:
            expected = orchestrator_stream(record)
        except ValueError:
            expected = None
        if expected is None or expected != stream:
            raise ValueError("handoff_receipt_refused: the task is not an orchestrator turn on this stream")
        receipt = dict(
            schema=HANDOFF_RECEIPT_SCHEMA,
            receipt_id=handoff_receipt_id(stream, task_id, run_nonce, handoff_ref, outcome),
            stream=stream, task_id=task_id, run_nonce=run_nonce, handoff_ref=handoff_ref, outcome=outcome,
        )
        if HANDOFF_RECEIPT_KEY in record:
            existing = record[HANDOFF_RECEIPT_KEY]
            if (handoff_receipt_refusal(record) is None and isinstance(existing, dict)
                    and all(existing.get(key) == value for key, value in receipt.items())):
                return existing
            raise ValueError("handoff_receipt_conflict: this run already holds a different or invalid handoff receipt")
        status = record.get("status")
        if (record.get("schema_version") != 2 or not isinstance(status, str) or status not in ACTIVE
                or record.get("settling_at")):
            raise ValueError("handoff_receipt_refused: the turn is not running, or its settlement has started")
        if note_refusal := verify_handoff_note(record, stream, handoff_ref):
            raise ValueError(f"handoff_receipt_refused: {note_refusal}")
        receipt["recorded_at"] = now()
        record[HANDOFF_RECEIPT_KEY] = receipt
        _write(path, record)
    return receipt


RELAY_DISPATCH_SCHEMA = "lu.dispatch.coordinator-relayed-dispatches.v1"
_RELAY_DISPATCH_MAX_KEYS = 512
_RELAY_DISPATCH_NONCE = re.compile(r"[0-9a-f]{32}")
_RELAY_DISPATCH_SHA256 = re.compile(r"[0-9a-f]{64}")
_IN_FLIGHT_RELAY_DISPATCHES: set[tuple[str, str, str]] = set()


def _current_process_start(pid: int | None = None) -> str | None:
    """Kernel process start tick from ``/proc/<pid>/stat`` to distinguish PID reuse."""
    target = os.getpid() if pid is None else pid
    try:
        stat_text = Path(f"/proc/{target}/stat").read_text(encoding="ascii")
        fields = stat_text.rsplit(")", 1)[1].split()
        return fields[19] if len(fields) > 19 else None
    except (OSError, IndexError, ValueError):
        return None


def _relayed_dispatch_owner_alive(
    task_id: str, run_nonce: str, idempotency_key: str, entry: dict[str, Any],
) -> bool:
    pid = entry.get("owner_pid")
    if type(pid) is not int or pid <= 0:
        return False
    if pid == os.getpid():
        return (task_id, run_nonce, idempotency_key) in _IN_FLIGHT_RELAY_DISPATCHES
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    expected_start = entry.get("owner_process_start")
    if isinstance(expected_start, str) and expected_start:
        observed = _current_process_start(pid)
        if observed is not None and observed != expected_start:
            return False
    return True


def _relayed_dispatch_ledger_name(run_nonce: str) -> str:
    if not isinstance(run_nonce, str) or not _RELAY_DISPATCH_NONCE.fullmatch(run_nonce):
        raise ValueError("invalid coordinator run nonce")
    return f"coordinator-dispatches-{run_nonce}.json"


def _read_relayed_dispatch_ledger(path: Path, task_id: str, run_nonce: str) -> dict[str, dict[str, Any]]:
    name = _relayed_dispatch_ledger_name(run_nonce)
    try:
        with _record_artifact_directory(path, create=False) as target:
            fd = safe_open_below(target, name, os.O_RDONLY)
            with os.fdopen(fd, "rb") as stream:
                raw = stream.read()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise TaskRecordError("RELAY_DISPATCH_LEDGER_UNREADABLE") from exc
    try:
        payload = json_depth.loads(raw, max_depth=32)
    except (ValueError, RecursionError) as exc:
        raise TaskRecordError("RELAY_DISPATCH_LEDGER_DAMAGED") from exc
    if (not isinstance(payload, dict) or payload.get("schema") != RELAY_DISPATCH_SCHEMA
            or payload.get("task_id") != task_id or payload.get("run_nonce") != run_nonce
            or not isinstance(payload.get("entries"), dict)):
        raise TaskRecordError("RELAY_DISPATCH_LEDGER_DAMAGED")
    entries: dict[str, dict[str, Any]] = {}
    for key, value in payload["entries"].items():
        if not isinstance(key, str) or not isinstance(value, dict):
            raise TaskRecordError("RELAY_DISPATCH_LEDGER_DAMAGED")
        entries[key] = dict(value)
    return entries


def _write_relayed_dispatch_ledger(
    path: Path, task_id: str, run_nonce: str, entries: dict[str, dict[str, Any]],
) -> None:
    name = _relayed_dispatch_ledger_name(run_nonce)
    payload = {
        "schema": RELAY_DISPATCH_SCHEMA,
        "task_id": task_id,
        "run_nonce": run_nonce,
        "entries": entries,
    }
    data = (json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    temporary = f".{name}.{uuid.uuid4().hex}.tmp"
    with _record_artifact_directory(path, create=True) as target:
        fd = safe_open_below(target, temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode=0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, name, src_dir_fd=target, dst_dir_fd=target)
            os.fsync(target)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=target)


def _is_launched_child_record(child: dict[str, Any]) -> bool:
    """True only when ``child`` proves a real launch, never an admission hold or never-started refusal."""
    from lu_machinery.orchestration import dispatch_admission

    if dispatch_admission.is_admission_hold_record(child):
        return False
    if child.get("never_started_reason") is not None or dispatch_admission.is_unspawned_terminal_record(child):
        return False
    return not (child.get("status") == "spawning" and child.get("pid") is None and "prompt_file" not in child)


def _matching_child_run_nonce(child_task_id: str, parent_task_id: str, parent_run_nonce: str) -> str | None:
    try:
        child = read(child_task_id, missing_ok=True)
    except (OSError, ValueError):
        return None
    if (isinstance(child, dict) and child.get("schema_version") == 2
            and child.get("task_id") == child_task_id
            and child.get("parent_task_id") == parent_task_id
            and child.get("parent_run_nonce") == parent_run_nonce
            and isinstance(child.get("run_nonce"), str)
            and _RELAY_DISPATCH_NONCE.fullmatch(child["run_nonce"])
            and _is_launched_child_record(child)):
        return str(child["run_nonce"])
    from lu_machinery.dispatcher import queue

    with suppress(OSError, ValueError):
        ticket = queue.waiting(child_task_id)
        if (isinstance(ticket, dict)
                and ticket.get("task_id") == child_task_id
                and ticket.get("submitter") == parent_task_id
                and (ticket.get("turn") == parent_run_nonce or ticket.get("writer_run") == parent_run_nonce)
                and isinstance(ticket.get("run_nonce"), str)
                and _RELAY_DISPATCH_NONCE.fullmatch(ticket["run_nonce"])):
            return str(ticket["run_nonce"])
    return None


def _child_already_counted_active(
    child_task_id: str,
    parent_task_id: str,
    parent_run_nonce: str,
    *,
    review_slot: bool | None = None,
) -> bool:
    """True when ``count_turn_children`` already counts ``child_task_id`` as an active child (hold or launched)."""
    from lu_machinery.orchestration import dispatch_admission

    try:
        child = read(child_task_id, missing_ok=True)
    except (OSError, ValueError):
        return False
    if not (
        isinstance(child, dict)
        and child.get("schema_version") == 2
        and child.get("task_id") == child_task_id
        and child.get("parent_task_id") == parent_task_id
        and child.get("parent_run_nonce") == parent_run_nonce
        and child.get("status") in ACTIVE
    ):
        return False
    if review_slot is None:
        return True
    return dispatch_admission.is_read_only_review(child) is review_slot


@contextmanager
def track_relayed_dispatch(task_id: str, run_nonce: str, idempotency_key: str) -> Iterator[None]:
    """Mark an in-process relayed dispatch as actively running for concurrent threads."""
    token = (task_id, run_nonce, idempotency_key)
    _IN_FLIGHT_RELAY_DISPATCHES.add(token)
    try:
        yield
    finally:
        _IN_FLIGHT_RELAY_DISPATCHES.discard(token)


def count_pending_relayed_dispatches(
    task_id: str,
    run_nonce: str,
    *,
    exclude_key: str | None = None,
    review_slot: bool | None = None,
) -> int:
    """Count live in-flight relayed dispatches whose child record has not yet appeared in the task store."""
    path = record_path(task_id)
    with task_state_lock(path):
        entries = _read_relayed_dispatch_ledger(path, task_id, run_nonce)
    pending = 0
    for key, entry in entries.items():
        if key == exclude_key or entry.get("status") != "pending":
            continue
        entry_is_review = entry.get("review_slot") is True
        if review_slot is True and not entry_is_review:
            continue
        if review_slot is False and entry_is_review:
            continue
        child_id = entry.get("child_task_id")
        if not isinstance(child_id, str) or not child_id:
            continue
        if _child_already_counted_active(child_id, task_id, run_nonce, review_slot=review_slot):
            continue
        if _relayed_dispatch_owner_alive(task_id, run_nonce, key, entry):
            pending += 1
    return pending


def reserve_relayed_dispatch(
    task_id: str,
    run_nonce: str,
    idempotency_key: str,
    request_sha256: str,
    *,
    requested_child_task_id: str | None = None,
    cap: int | None = None,
    live_child_count: int = 0,
    review_slot: bool = False,
) -> dict[str, Any]:
    """Atomically look up or reserve a coordinator relayed dispatch key before child launch.

    Never launches the child itself: the caller releases the parent task lock before launching,
    then calls :func:`commit_relayed_dispatch` or :func:`abort_relayed_dispatch`.
    """
    if not isinstance(request_sha256, str) or not _RELAY_DISPATCH_SHA256.fullmatch(request_sha256):
        raise ValueError("relay_request_invalid")
    path = record_path(task_id)
    with task_state_lock(path):
        entries = _read_relayed_dispatch_ledger(path, task_id, run_nonce)
        existing = entries.get(idempotency_key)
        if existing is not None:
            if existing.get("request_sha256") != request_sha256:
                raise ValueError("relay_idempotency_conflict")
            child_id = existing.get("child_task_id")
            if not isinstance(child_id, str) or not child_id:
                raise TaskRecordError("RELAY_DISPATCH_LEDGER_DAMAGED")
            if existing.get("status") == "dispatched":
                child_nonce = existing.get("child_run_nonce")
                if not isinstance(child_nonce, str) or not _RELAY_DISPATCH_NONCE.fullmatch(child_nonce):
                    raise TaskRecordError("RELAY_DISPATCH_LEDGER_DAMAGED")
                return {
                    "outcome": "replay",
                    "task_id": child_id,
                    "run_nonce": child_nonce,
                    "idempotency_key": idempotency_key,
                }
            if existing.get("status") != "pending":
                raise TaskRecordError("RELAY_DISPATCH_LEDGER_DAMAGED")
            # Reconcile an interrupted launch where the child record already landed on disk.
            if (found_nonce := _matching_child_run_nonce(child_id, task_id, run_nonce)) is not None:
                existing["status"] = "dispatched"
                existing["child_run_nonce"] = found_nonce
                existing["updated_at"] = now()
                _write_relayed_dispatch_ledger(path, task_id, run_nonce, entries)
                return {
                    "outcome": "replay",
                    "task_id": child_id,
                    "run_nonce": found_nonce,
                    "idempotency_key": idempotency_key,
                }
            if _relayed_dispatch_owner_alive(task_id, run_nonce, idempotency_key, existing):
                return {
                    "outcome": "in_progress",
                    "task_id": child_id,
                    "idempotency_key": idempotency_key,
                }
            # Dead owner before child creation: reclaim the same child task id under the cap check.
            other_pending = count_pending_relayed_dispatches(
                task_id, run_nonce, exclude_key=idempotency_key, review_slot=review_slot,
            )
            if cap is not None and live_child_count + other_pending >= cap:
                if review_slot:
                    raise RefusalError(
                        RefusalReason.TURN_REVIEW_CHILD_CAP,
                        f"orchestrator_review_child_cap_reached: turn {task_id} has {live_child_count + other_pending}/{cap} live review children",
                    )
                raise RefusalError(
                    RefusalReason.TURN_CHILD_CAP,
                    f"orchestrator_child_cap_reached: turn {task_id} has {live_child_count + other_pending}/{cap} live children",
                )
            existing["review_slot"] = bool(review_slot)
            existing["owner_pid"] = os.getpid()
            existing["owner_process_start"] = _current_process_start()
            existing["updated_at"] = now()
            _write_relayed_dispatch_ledger(path, task_id, run_nonce, entries)
            return {
                "outcome": "reserved",
                "task_id": child_id,
                "idempotency_key": idempotency_key,
            }

        if len(entries) >= _RELAY_DISPATCH_MAX_KEYS:
            raise ValueError("relay_dispatch_key_limit_reached")
        pending_count = count_pending_relayed_dispatches(task_id, run_nonce, review_slot=review_slot)
        if cap is not None and live_child_count + pending_count >= cap:
            if review_slot:
                raise RefusalError(
                    RefusalReason.TURN_REVIEW_CHILD_CAP,
                    f"orchestrator_review_child_cap_reached: turn {task_id} has {live_child_count + pending_count}/{cap} live review children",
                )
            raise RefusalError(
                RefusalReason.TURN_CHILD_CAP,
                f"orchestrator_child_cap_reached: turn {task_id} has {live_child_count + pending_count}/{cap} live children",
            )
        reserved_ids = {
            entry.get("child_task_id")
            for entry in entries.values()
            if isinstance(entry.get("child_task_id"), str)
        }
        if requested_child_task_id is not None:
            record_path(requested_child_task_id)
            if (requested_child_task_id == task_id
                    or requested_child_task_id in reserved_ids
                    or read(requested_child_task_id, missing_ok=True) is not None):
                raise ValueError("relay_child_task_id_conflict")
            child_task_id = requested_child_task_id
        else:
            while True:
                candidate = f"child-{uuid.uuid4().hex[:16]}"
                if candidate not in reserved_ids and read(candidate, missing_ok=True) is None:
                    child_task_id = candidate
                    break
        stamp = now()
        entries[idempotency_key] = {
            "status": "pending",
            "request_sha256": request_sha256,
            "child_task_id": child_task_id,
            "child_run_nonce": None,
            "review_slot": bool(review_slot),
            "owner_pid": os.getpid(),
            "owner_process_start": _current_process_start(),
            "created_at": stamp,
            "updated_at": stamp,
        }
        _write_relayed_dispatch_ledger(path, task_id, run_nonce, entries)
        return {
            "outcome": "reserved",
            "task_id": child_task_id,
            "idempotency_key": idempotency_key,
        }


def commit_relayed_dispatch(
    task_id: str, run_nonce: str, idempotency_key: str, child_task_id: str, child_run_nonce: str,
) -> dict[str, Any]:
    """Promote a reserved coordinator relayed dispatch entry to durable ``dispatched`` state."""
    if not isinstance(child_run_nonce, str) or not _RELAY_DISPATCH_NONCE.fullmatch(child_run_nonce):
        raise ValueError("invalid child run nonce")
    path = record_path(task_id)
    with task_state_lock(path):
        entries = _read_relayed_dispatch_ledger(path, task_id, run_nonce)
        entry = entries.get(idempotency_key)
        if entry is None or entry.get("child_task_id") != child_task_id:
            raise TaskRecordError("RELAY_DISPATCH_LEDGER_DAMAGED")
        entry["status"] = "dispatched"
        entry["child_run_nonce"] = child_run_nonce
        entry["updated_at"] = now()
        _write_relayed_dispatch_ledger(path, task_id, run_nonce, entries)
        return {
            "task_id": child_task_id,
            "run_nonce": child_run_nonce,
            "idempotency_key": idempotency_key,
        }


def abort_relayed_dispatch(
    task_id: str, run_nonce: str, idempotency_key: str, child_task_id: str,
) -> dict[str, Any] | None:
    """Release an uncreated pending reservation, or promote it if the child record already landed."""
    path = record_path(task_id)
    with task_state_lock(path):
        entries = _read_relayed_dispatch_ledger(path, task_id, run_nonce)
        entry = entries.get(idempotency_key)
        if entry is None or entry.get("child_task_id") != child_task_id:
            return None
        if entry.get("status") == "dispatched" and isinstance(entry.get("child_run_nonce"), str):
            return {
                "task_id": child_task_id,
                "run_nonce": entry["child_run_nonce"],
                "idempotency_key": idempotency_key,
            }
        if (found_nonce := _matching_child_run_nonce(child_task_id, task_id, run_nonce)) is not None:
            entry["status"] = "dispatched"
            entry["child_run_nonce"] = found_nonce
            entry["updated_at"] = now()
            _write_relayed_dispatch_ledger(path, task_id, run_nonce, entries)
            return {
                "task_id": child_task_id,
                "run_nonce": found_nonce,
                "idempotency_key": idempotency_key,
            }
        entries.pop(idempotency_key, None)
        _write_relayed_dispatch_ledger(path, task_id, run_nonce, entries)
        return None


def in_list_window(status: object, started: object, finished: object, cutoff: datetime) -> bool:
    """Only a known terminal status and a proven old timestamp can exclude a run."""
    if not isinstance(status, str) or status not in TERMINAL:
        return True
    when = parse_utc_timestamp(finished or started)
    return when is None or when >= cutoff


def iter_tasks(
    status: str | None = None,
    include_archive: bool = False,
    *,
    strict: bool = False,
    active_only: bool = False,
    statuses: frozenset[str] | None = None,
    match_metadata: Callable[[str, str, str, str, str, str], bool] | None = None,
    match_record: Callable[[dict], bool] | None = None,
    match_index: Callable[[TaskIndexRow], bool] | None = None,
    list_since: datetime | None = None,
    not_before: float | None = None,
) -> Iterator[dict]:
    """Stream matching task records without holding the whole store in memory.

    Only the CLI passes list_since. Settled hits can then be ListedTask projections.
    The CLI still observes and applies the window to every complete record.

    When ``status``, ``statuses`` or ``match_index`` is given, settled non-active regular files
    whose stat signature matches the sorted index are filtered without opening their payloads.
    Missing, stale, corrupt, non-regular, symlinked, active, foreign, misnamed or damaged files
    always validate from disk. ``match_record`` always runs on parsed records.
    """
    def matches(record: dict) -> bool:
        rec_status = record.get("status")
        if status is not None and rec_status != status:
            return False
        if statuses is not None and (not isinstance(rec_status, str) or rec_status not in statuses):
            return False
        return match_record is None or match_record(record)

    root = tasks_dir()
    if active_only and not include_archive and not strict:
        from lu_machinery.orchestration.dispatch_admission import iter_active_records

        for path, active_record in iter_active_records(root):
            if "task_id" not in active_record:
                continue
            if matches(active_record):
                active_record["result_file"] = relocated_result_file(path, active_record.get("result_file"))
                yield active_record
        return
    if statuses is not None and not strict and statuses <= {"failed", "rate_limited"} and match_metadata is not None:
        from lu_machinery.orchestration.dispatch_admission import iter_terminal_status_records

        for path, matched_record in iter_terminal_status_records(
            root, statuses=statuses, include_archive=bool(include_archive), match_metadata=match_metadata,
        ):
            if matches(matched_record):
                matched_record["result_file"] = relocated_result_file(path, matched_record.get("result_file"))
                yield matched_record
        return

    def refuse_unlisted(path: Path, exc: OSError) -> None:
        # A strict scan that could not list a directory or type an entry has not seen every record.
        if not (isinstance(exc, FileNotFoundError) and _proven_absent(path)):  # no store or archive yet
            raise ValueError(f"unreadable task record {path}; review attempt reuse cannot be excluded") from None

    with task_archive_lock(root) if strict else nullcontext():
        if strict and include_archive:
            # The scan reports no missing archive (the first archive run creates it): prove that absence here.
            try:
                os.stat(root / ARCHIVE_DIR_NAME)
            except FileNotFoundError as exc:
                refuse_unlisted(root / ARCHIVE_DIR_NAME, exc)
            except OSError:
                pass  # the scan reports it
        use_indexed = (
            (status is not None or statuses is not None or match_index is not None or list_since is not None)
            and collector_task_batch(root) is None
        )
        if use_indexed:
            for path, record in iter_indexed_task_records(
                root,
                include_archive=bool(include_archive),
                strict=bool(strict),
                status=status,
                statuses=statuses,
                match_index=match_index,
                list_window=(TERMINAL, list_since.isoformat(timespec="microseconds")) if list_since else None,
                not_before=not_before,
                on_error=refuse_unlisted if strict else None,
                parse_record=parse_task_record,
            ):
                if matches(record):
                    if list_since is None or "result_file" in record:
                        record["result_file"] = relocated_result_file(path, record.get("result_file"))
                    yield record
            return
        relocated = set()
        for listed in iter_task_records(root, include_archive=include_archive,
                                        on_error=refuse_unlisted if strict else None, report_non_regular=strict):
            if listed in relocated or written_before(listed, not_before):
                continue
            try:
                path, raw = read_task_record_bytes(listed, tasks_dir=root)
                if path != listed:
                    relocated.add(path)
                    if not include_archive:
                        continue
                parsed = parse_task_record(path, raw)
                if parsed is None or "task_id" not in parsed:
                    continue
                if matches(parsed):
                    parsed["result_file"] = relocated_result_file(path, parsed.get("result_file"))
                    yield parsed
            except TaskIdentityMismatch as exc:
                # An exact copy of the named record is no run of its own; any other misnamed file refuses.
                if strict and not is_identical_copy(exc):
                    raise ValueError(
                        f"unreadable task record {exc.path}; review attempt reuse cannot be excluded; "
                        f"{misnamed_record_refusal(exc.path)}"
                    ) from None
            except (OSError, ValueError):
                if strict:
                    raise ValueError(f"unreadable task record {listed}; review attempt reuse cannot be excluded") from None


def list_tasks(
    status: str | None = None,
    include_archive=False,
    *,
    strict=False,
    active_only: bool = False,
    statuses: frozenset[str] | None = None,
    match_metadata: Callable[[str, str, str, str, str, str], bool] | None = None,
    match_record: Callable[[dict], bool] | None = None,
    match_index: Callable[[TaskIndexRow], bool] | None = None,
    not_before: float | None = None,
) -> list[dict]:
    """Apply match_record after parsing, never as a shortcut around strict validation.

    With ``not_before``, a full scan does not open a file last written before it (``written_before``).
    """
    return list(iter_tasks(
        status=status,
        include_archive=include_archive,
        strict=strict,
        active_only=active_only,
        statuses=statuses,
        match_metadata=match_metadata,
        match_record=match_record,
        match_index=match_index,
        not_before=not_before,
    ))

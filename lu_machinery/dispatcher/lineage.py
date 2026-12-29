"""Bind an orchestrator turn to the turn that handed off to it.

``prove`` shows that a finished read-only child belongs to an adopting turn. ``handed_off_by``, ``live_children`` and
``record_adoption`` let a verified successor take over its predecessor's running children, and ``adopter`` finds the
turn they report to now.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from io import BufferedReader, FileIO
from pathlib import Path
from typing import Any, TypedDict

from lu_machinery.common.repo_root import StateRootError
from lu_machinery.common.safe_open import safe_open_below
from lu_machinery.dispatcher import store
from lu_machinery.orchestration.dispatch_admission import orchestrator_stream
from lu_machinery.orchestration.fleet_repos import ascii_repo_slug
from lu_machinery.orchestration.task_record_store import parse_task_record, task_archive_lock
from lu_machinery.session_streams.model import STREAM_ID_RE

# A turn record's children taken over from its predecessor: ``[{"task_id", "run_nonce"}]``.
ADOPTED_CHILDREN_KEY = "adopted_children"
_SUCCESSOR_LINE = b"Successor-of:"
_SUCCESSOR_OF = re.compile(rb"Successor-of: ([A-Za-z0-9_.-]+) ([0-9a-f]{32}) ([0-9a-f]{64})")
_SUCCESSOR_LINE_RE = re.compile(rb"(?:^|\n)[ \t]*Successor-of:")
_TASK_ID_RE = re.compile(r"[A-Za-z0-9_.-]+")


class LineageRefusal(ValueError):
    """The supplied binding cannot be proven from the dispatcher store."""


class TaskIdentity(TypedDict):
    task_id: str
    run_nonce: str


class Handoff(TypedDict):
    predecessor: TaskIdentity
    successor: TaskIdentity
    receipt_id: str


class LineageProof(TypedDict):
    schema: str
    child: TaskIdentity
    original_parent: TaskIdentity
    adopting_turn: TaskIdentity
    stream: str
    repository: str
    target_sha: str
    prompt_sha256: str
    result_sha256: str
    handoffs: list[Handoff]


def _hex(value: object, size: int) -> bool:
    return isinstance(value, str) and re.fullmatch(rf"[0-9a-f]{{{size}}}", value) is not None


@contextmanager
def _open_task_file(path: Path) -> Iterator[BufferedReader[FileIO]]:
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with BufferedReader(os.fdopen(safe_open_below(directory, path.name, os.O_RDONLY), "rb", buffering=0)) as stream:
            yield stream
    finally:
        os.close(directory)


def _record(root: Path, task_id: str, run_nonce: str) -> tuple[Path, dict[str, Any]]:
    if not isinstance(task_id, str) or not _hex(run_nonce, 32):
        raise LineageRefusal("invalid_task_identity")
    try:
        store.record_path(task_id)  # Apply the dispatcher's task ID validation before looking up the filename.
        path = store._locate_record(root, task_id)
        if path is None:
            raise LineageRefusal("task_record_missing")
        with _open_task_file(path) as stream:
            record = parse_task_record(path, stream.read())
    except LineageRefusal:
        raise
    except (OSError, ValueError, RecursionError):
        raise LineageRefusal("task_record_unreadable") from None
    if (record is None or record.get("schema_version") != 2 or record.get("task_id") != task_id
            or record.get("run_nonce") != run_nonce):
        raise LineageRefusal("task_record_identity_mismatch")
    return path, record


def _read_prompt(root: Path, record: dict[str, Any]) -> bytes:
    # The archive keeps prompts at their original names.
    path = root / f"{record['task_id']}.prompt"
    if record.get("prompt_file") != str(path):
        raise LineageRefusal("prompt_path_mismatch")
    try:
        with _open_task_file(path) as stream:
            prompt = stream.read()
    except OSError:
        raise LineageRefusal("prompt_unreadable") from None
    if store.digest(prompt) != record.get("prompt_sha256"):
        raise LineageRefusal("prompt_digest_mismatch")
    return prompt


def _predecessor(prompt: bytes) -> tuple[TaskIdentity, str]:
    line, newline, _ = prompt.partition(b"\n")
    link = _SUCCESSOR_OF.fullmatch(line) if newline else None
    if link is None:
        raise LineageRefusal("successor_link_missing_or_invalid")
    task_id, run_nonce, receipt_id = (part.decode("ascii") for part in link.groups())
    return {"task_id": task_id, "run_nonce": run_nonce}, receipt_id


def _stream(record: dict[str, Any]) -> str | None:
    try:
        return orchestrator_stream(record)
    except ValueError:
        raise LineageRefusal("stream_binding_mismatch") from None


def _matches_repository(record: dict[str, Any], repository: str) -> bool:
    return all(ascii_repo_slug(record.get(key), strip=False) == repository for key in ("repository_id", "repository"))


def _verify_handoff(
    turn: dict[str, Any], started: datetime, successor_started: datetime, receipt_id: str,
) -> None:
    if refusal := store.handoff_receipt_refusal(turn):
        raise LineageRefusal(refusal)
    receipt = turn[store.HANDOFF_RECEIPT_KEY]
    if receipt["receipt_id"] != receipt_id:
        raise LineageRefusal("handoff_receipt_mismatch")
    # Settlement checks the note, tree and child state before issuing these dispositions.
    outcome = receipt["outcome"]
    handoff_ref = receipt["handoff_ref"]
    disposition = {
        "blocked": f"orchestrator_blocked: turn ended blocked (handoff_ref={handoff_ref})",
        "handoff": f"orchestrator_handoff: turn handed off (handoff_ref={handoff_ref})",
    }.get(outcome)
    verified = turn.get("status") == "done" if outcome == "done" else (
        turn.get("status") == "no_deliverable" and turn.get("no_deliverable_reason") == disposition
    )
    if not verified:
        raise LineageRefusal("predecessor_handoff_not_verified_at_settlement")
    finished = store.parse_utc_timestamp(turn.get("finished_at"))
    recorded = store.parse_utc_timestamp(receipt["recorded_at"])
    if finished is None or recorded is None or not started <= recorded <= finished <= successor_started:
        raise LineageRefusal("turn_timing_invalid")


def _failed_turn(turn: dict[str, Any]) -> bool:
    """Only these settlement faults permit a lease-bound link instead of a receipt."""
    status = turn.get("status")
    reason = turn.get("no_deliverable_reason")
    return status in ("rate_limited", "timeout") or (
        status == "no_deliverable" and isinstance(reason, str) and (
            reason == "orchestrator_handoff_receipt_missing"
            or reason.startswith(("orchestrator_product_write:", "orchestrator_orphaned_children:"))
        )
    )


def handed_off_by(
    prompt: bytes, stream: str | None, *, lease_digest: str | None = None, retry_generation: int | None = None,
) -> dict[str, Any] | None:
    """Verify a receipt, or for live adoption only, the exact lease in this launch's Monitor conflict."""
    if not prompt.startswith(_SUCCESSOR_LINE):
        return None
    predecessor, link_id = _predecessor(prompt)
    try:
        root = store.tasks_dir()
        with task_archive_lock(root):
            _, turn = _record(root, **predecessor)
    except (OSError, StateRootError):
        raise LineageRefusal("task_store_or_result_unreadable") from None
    if _stream(turn) != stream:
        raise LineageRefusal("stream_binding_mismatch")
    if not isinstance(turn.get("status"), str) or turn["status"] not in store.TERMINAL:
        raise LineageRefusal("predecessor_not_terminal")
    started = store.parse_utc_timestamp(turn.get("started_at"))
    if started is None:
        raise LineageRefusal("turn_timing_invalid")
    from lu_machinery.dispatcher.host_admission import TURN_LEASE_KEY, _record_matches_turn_lease, _turn_lease
    from lu_machinery.session_supervisor.remote import envelope_digest

    reason = turn.get("turn_lease_disposition_reason")
    if retry_generation is not None and isinstance(reason, str) and (
        reason == "adopted" or reason.startswith("adoption_aborted:")
    ):
        # "adopted" records release before the next claim. Only the next generation proves nobody claimed it.
        if not stream or turn.get("turn_lease_disposition") != "released":
            raise LineageRefusal("predecessor_not_last_holder")
        try:
            _, lease = _turn_lease(turn.get(TURN_LEASE_KEY), stream=stream, **predecessor)
        except (ValueError, TypeError):
            raise LineageRefusal("predecessor_lease_mismatch") from None
        if reason == "adopted":
            if retry_generation != lease.generation + 1:
                raise LineageRefusal("predecessor_already_adopted")
        elif reason != f"adoption_aborted:{retry_generation - 1}":
            raise LineageRefusal("predecessor_not_last_holder")
        lease_digest = envelope_digest(turn[TURN_LEASE_KEY]["lease"])
    matched = stream and lease_digest and _record_matches_turn_lease(turn, stream, lease_digest)
    if not matched and reason == "adopted":
        raise LineageRefusal("predecessor_already_adopted")
    if lease_digest is not None and not matched:
        raise LineageRefusal("predecessor_lease_mismatch")
    if _failed_turn(turn):
        if link_id != lease_digest:
            raise LineageRefusal("predecessor_lease_mismatch")
        finished = store.parse_utc_timestamp(turn.get("finished_at"))
        if finished is None or not started <= finished <= datetime.now(UTC):
            raise LineageRefusal("turn_timing_invalid")
        if store.handoff_receipt_refusal(turn) == "orchestrator_handoff_receipt_invalid":
            raise LineageRefusal("orchestrator_handoff_receipt_invalid")
    else:
        _verify_handoff(turn, started, datetime.now(UTC), link_id)
    return turn


def successor_line(turn: dict[str, Any], *, lease_digest: str | None = None) -> str | None:
    """The first line for a verified handoff or a failed holder matched by Monitor's digest."""
    refusal = store.handoff_receipt_refusal(turn)
    if refusal and (not _failed_turn(turn) or refusal != "orchestrator_handoff_receipt_missing"):
        return None
    tid = turn.get("task_id")
    nonce = turn.get("run_nonce")
    receipt_id = lease_digest if _failed_turn(turn) else turn[store.HANDOFF_RECEIPT_KEY]["receipt_id"]
    if isinstance(tid, str) and _TASK_ID_RE.fullmatch(tid) and _hex(nonce, 32) and _hex(receipt_id, 64):
        return f"Successor-of: {tid} {nonce} {receipt_id}"
    return None


def successor_adoption_hint(
    prompt: bytes, stream: str, turn: dict[str, Any], *, lease_digest: str,
) -> str | None:
    """Why ``prompt`` did not adopt ``turn``'s live children and the exact first line required, or None if valid."""
    expected = successor_line(turn, lease_digest=lease_digest)
    if expected is None:
        return None
    if not prompt:
        return f"to adopt live children, start the brief with first line: {expected}"
    if not prompt.startswith(_SUCCESSOR_LINE):
        if _SUCCESSOR_LINE_RE.search(prompt):
            return (
                "Successor-of must be the first line of the brief (found later or indented); "
                f"first line must be: {expected}"
            )
        return f"missing Successor-of first line; first line must be: {expected}"
    try:
        predecessor = handed_off_by(prompt, stream, lease_digest=lease_digest)
    except LineageRefusal as exc:
        return f"invalid Successor-of first line ({exc}); first line must be: {expected}"
    if predecessor is None or not all(predecessor[key] == turn.get(key) for key in ("task_id", "run_nonce")):
        return f"Successor-of names another turn; first line must be: {expected}"
    return None


def adopt(
    successor: dict[str, Any], prompt: bytes, *, lease_digest: str | None = None,
) -> dict[str, Any] | None:
    """List the predecessor's live children in ``successor``'s record; that predecessor, or None without a valid link."""
    try:
        predecessor = handed_off_by(prompt, _stream(successor), lease_digest=lease_digest)
    except LineageRefusal:
        if lease_digest is not None:
            raise
        return None
    if lease_digest is not None and predecessor is None:
        raise LineageRefusal("successor_link_missing_or_invalid")
    if predecessor is not None and (children := live_children(predecessor)):
        successor[ADOPTED_CHILDREN_KEY] = children
    return predecessor


def live_children(turn: dict[str, Any]) -> list[TaskIdentity]:
    """The exact runs still starting or working for ``turn``, those it adopted itself included.

    Each run is judged by its own record: a relaunched task id also has a run that ended.
    """
    from lu_machinery.orchestration import coordinator_handoff

    active, _settled, unproven = coordinator_handoff._child_inventory(turn)
    starting = [row for row in unproven if row["reason"] == "not_started" and row["run_nonce"]]
    return [{"task_id": row["task_id"], "run_nonce": row["run_nonce"]} for row in (*active, *starting)]


def _adoption_path(turn: dict[str, Any]) -> Path:
    # Beside the turn's context-handoff request. Its own supervisor still rewrites the record, which would drop a field.
    return store.record_path(turn["task_id"]).with_suffix(".artifacts") / f"adopted-by-{turn['run_nonce']}"


def record_adoption(predecessor: dict[str, Any], successor: TaskIdentity) -> None:
    """Send what ``predecessor``'s children report to ``successor`` from now on. A later successor replaces it."""
    path = _adoption_path(predecessor)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    temporary = path.with_name(f".{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(f"{successor['task_id']} {successor['run_nonce']}\n", encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def adopter(task_id: str) -> dict[str, Any] | None:
    """The record of the newest turn that took over ``task_id``'s children, or None when none did."""
    found, seen = None, set()
    current = store.read(task_id, missing_ok=True)
    while current is not None and "orchestrator" in current and current["task_id"] not in seen:
        seen.add(current["task_id"])
        try:
            successor, run_nonce = _adoption_path(current).read_text(encoding="utf-8").split()
        except FileNotFoundError:
            break
        # A successor whose launch was undone has no record, or another run's: it took nothing over.
        current = store.read(successor, missing_ok=True)
        if current is None or current.get("run_nonce") != run_nonce:
            break
        found = current
    return found


def prove(
    *,
    task_id: str,
    run_nonce: str,
    adopting_turn: str,
    adopting_run_nonce: str,
    stream: str,
    repository: str,
    target_sha: str,
    prompt_sha256: str,
    result_sha256: str,
) -> LineageProof:
    """Verify one batch against independently expected bindings and return its provenance.

    Read the configured dispatcher store and its sealed artifacts. Refuse with
    ``LineageRefusal`` on incomplete, inconsistent or inaccessible evidence.
    """
    repo_slug = ascii_repo_slug(repository, strip=False)
    if repo_slug is None:
        raise LineageRefusal("invalid_repository")
    if not isinstance(stream, str) or not stream.startswith("epic:") or not STREAM_ID_RE.fullmatch(stream):
        raise LineageRefusal("invalid_stream")
    if not (_hex(target_sha, 40) and _hex(prompt_sha256, 64) and _hex(result_sha256, 64)):
        raise LineageRefusal("invalid_expected_digest")

    child_ref: TaskIdentity = {"task_id": task_id, "run_nonce": run_nonce}
    adopter: TaskIdentity = {"task_id": adopting_turn, "run_nonce": adopting_run_nonce}
    handoffs: list[Handoff] = []
    try:
        root = store.tasks_dir()
        with task_archive_lock(root):
            child_path, child = _record(root, **child_ref)
            if child.get("mode") != "read-only" or "orchestrator" in child or child.get("status") != "done":
                raise LineageRefusal("child_not_done")
            if child.get("parent_stream") != stream:
                raise LineageRefusal("stream_binding_mismatch")
            repo = child.get("repo")
            if not isinstance(repo, str) or not repo or not _matches_repository(child, repo_slug):
                raise LineageRefusal("repository_binding_mismatch")
            if child.get("worktree_base_sha") != target_sha:
                raise LineageRefusal("target_sha_mismatch")
            if child.get("prompt_sha256") != prompt_sha256:
                raise LineageRefusal("prompt_digest_mismatch")
            if child.get("result_sha256") != result_sha256:
                raise LineageRefusal("result_digest_mismatch")
            child_started = store.parse_utc_timestamp(child.get("started_at"))
            child_finished = store.parse_utc_timestamp(child.get("finished_at"))
            if child_started is None or child_finished is None or child_finished < child_started:
                raise LineageRefusal("child_timing_invalid")

            current = adopter
            visited: set[str] = set()
            successor_started = None
            while True:
                if current["task_id"] in visited:
                    raise LineageRefusal("successor_link_cycle")
                visited.add(current["task_id"])
                _, turn = _record(root, **current)
                if _stream(turn) != stream:
                    raise LineageRefusal("stream_binding_mismatch")
                if not _matches_repository(turn, repo_slug) or turn.get("repo") != repo:
                    raise LineageRefusal("repository_binding_mismatch")
                started = store.parse_utc_timestamp(turn.get("started_at"))
                if started is None:
                    raise LineageRefusal("turn_timing_invalid")
                status = turn.get("status")
                if successor_started is not None:
                    _verify_handoff(turn, started, successor_started, handoffs[-1]["receipt_id"])
                elif not isinstance(status, str) or (status != "running" and status not in store.TERMINAL):
                    raise LineageRefusal("adopting_turn_not_started")
                if current["task_id"] == child.get("parent_task_id"):
                    if current["run_nonce"] != child.get("parent_run_nonce"):
                        raise LineageRefusal("parent_run_nonce_mismatch")
                    if child_started < started or (successor_started is not None and child_finished > successor_started):
                        raise LineageRefusal("child_timing_invalid")
                    break
                predecessor, receipt_id = _predecessor(_read_prompt(root, turn))
                handoffs.append({"predecessor": predecessor, "successor": current, "receipt_id": receipt_id})
                current, successor_started = predecessor, started

            _read_prompt(root, child)
            # Archive moves results with their records. Require that sibling even if the old hot name exists.
            if child.get("result_file") != str(root / f"{task_id}.result"):
                raise LineageRefusal("result_path_mismatch")
            with _open_task_file(child_path.with_suffix(".result")) as result:
                if hashlib.file_digest(result, "sha256").hexdigest() != result_sha256:
                    raise LineageRefusal("result_digest_mismatch")
    except (OSError, StateRootError):
        raise LineageRefusal("task_store_or_result_unreadable") from None

    return {
        "schema": "lu.dispatch.lineage-proof.v1",
        "child": child_ref,
        "original_parent": current,
        "adopting_turn": adopter,
        "stream": stream,
        "repository": repo_slug,
        "target_sha": target_sha,
        "prompt_sha256": prompt_sha256,
        "result_sha256": result_sha256,
        "handoffs": list(reversed(handoffs)),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Prove a finished dispatcher batch's lineage and emit JSON provenance.\n"
        "Use with trusted task-store access and independently pinned batch inputs.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Example:
  .venv/bin/python -m lu_machinery.dispatcher.lineage --task-id batch-01 \\
    --run-nonce "$BATCH_NONCE" --adopting-turn turn-02 --adopting-run-nonce "$TURN_NONCE" \\
    --stream epic:123 --repository owner/name --target-sha "$TARGET_SHA" \\
    --prompt-sha256 "$PROMPT_SHA256" --result-sha256 "$RESULT_SHA256"
Outputs: one JSON proof on stdout. No state or files are written.
Exit codes: 0 proof, 1 refusal with reason on stderr, 2 invalid CLI usage.
Related: docs/design/dispatch-v2.md; dispatcher handoff-receipt; machinery #2123.""",
        allow_abbrev=False,
    )
    parser.add_argument("--task-id", required=True, help="Finished batch task ID, e.g. batch-01")
    parser.add_argument("--run-nonce", required=True, help="Batch run nonce, 32 lowercase hex digits")
    parser.add_argument("--adopting-turn", required=True, help="Turn adopting the batch, e.g. turn-02")
    parser.add_argument("--adopting-run-nonce", required=True, help="Adopting run nonce, 32 lowercase hex digits")
    parser.add_argument("--stream", required=True, help="Expected stream, e.g. epic:123")
    parser.add_argument("--repository", required=True, help="Expected canonical dispatcher repository, e.g. owner/name")
    parser.add_argument("--target-sha", required=True, help="Expected batch target commit, 40 lowercase hex digits")
    parser.add_argument("--prompt-sha256", required=True, help="Expected batch prompt digest, 64 lowercase hex digits")
    parser.add_argument("--result-sha256", required=True, help="Digest of the batch reply to consume, 64 lowercase hex digits")
    try:
        proof = prove(**vars(parser.parse_args(argv)))
    except LineageRefusal as exc:
        print(f"lineage_refused: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(proof))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

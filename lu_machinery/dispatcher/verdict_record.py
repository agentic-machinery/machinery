"""Record a finished review's verdict on its pull request when the review settles (#3456).

Settlement runs the author's own command, ``record_cf_verdict``, so every check and refusal is the recorder's.
The task record keeps the outcome under ``verdict_record`` and the author gets one line through Fleet Comms.

``pending`` is written with the terminal record, before the attempt. If the supervisor dies before the end, the next
look at the task (``worker._observe``, so also its author's ``dispatch wait``) finishes the work. The hourly cleanup
(``worker.settle_left_worktrees``) does the same, tries again after GitHub's limit, and sends a line that Fleet Comms
did not take. Recording by hand at any time is safe: the recorder finds the verdict that is already there.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import logging
import sqlite3
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth, repo_root
from lu_machinery.dispatcher import git, item_owner, store

# {"state": <below>, "text": <the recorder's own words>, "at": <ISO-8601 UTC>, "told": <message id, None until sent>}
KEY = "verdict_record"
OPEN_NOTES_KEY = "open_notes_notice"
PENDING, RECORDED, REFUSED, LEFT = "pending", "recorded", "refused", "left_to_author"
_SENDER = "dispatcher"  # not-a-parameter: this component's own name on its messages
_FAILURES = (OSError, ValueError, LookupError, TypeError, AttributeError, RuntimeError, ImportError,
             sqlite3.Error, subprocess.SubprocessError)
_LOG = logging.getLogger(__name__)


def mark(record: dict[str, Any]) -> None:
    """Note on a record about to be published as terminal that its verdict is still to be recorded."""
    if (record.get("status") != "done" or record.get("mode") != "read-only"
            or record.get("require_review_verdict") is not True):
        return
    from lu_machinery.review.record_cf_verdict import is_pr_review_dispatch

    if is_pr_review_dispatch(record):
        record[KEY] = {"state": PENDING}


def _open_notes_due(record: Mapping[str, Any]) -> bool:
    notice = record.get(OPEN_NOTES_KEY)
    if not (isinstance(notice, dict) and notice.get("status") == "failed"):
        return False
    if notice.get("published") is True:
        return True
    receipt = _receipt(record) if isinstance(record.get(KEY), dict) and "text" in record[KEY] else None
    return isinstance(receipt, dict) and receipt.get("verdict") == "APPROVED" and bool(receipt.get("residuals"))


def due(record: dict[str, Any]) -> bool:
    """Whether the verdict is still to be recorded, its author told, or its open notes delivered."""
    noted = record.get(KEY)
    return (isinstance(noted, dict) and (noted.get("state") == PENDING or noted.get("told") is None)) or _open_notes_due(record)


def unfinished(record: dict[str, Any]) -> bool:
    """Whether settlement stopped halfway. What GitHub's limit stopped waits for the hourly cleanup instead."""
    noted = record.get(KEY)
    return due(record) and not (isinstance(noted, dict) and noted.get("state") == PENDING and "text" in noted)


def settle(record: dict[str, Any]) -> None:
    """Record the verdict of a finished review and tell its author, whichever is still due; never raises."""
    if not due(record):
        return
    try:
        key = hashlib.sha256(f"{record['repository']}\0{record.get('review_branch')}".encode()).hexdigest()
        # One attempt at a time, message included, so no attempt reports what another has already overtaken.
        with git._file_lock(store.tasks_dir().parent / "locks" / "verdict-record" / f"{key}.lock", create_parent=True,
                            busy_message="verdict record lock busy", timeout=git.WORKTREE_LOCK_TIMEOUT):
            current = store.read(record["task_id"], record["run_nonce"])
            if current is None:
                raise LookupError("the review's record is gone")
            if KEY in current:
                record[KEY] = current[KEY]
                if record[KEY]["state"] == PENDING:
                    state, text = _record(record)
                    if state != PENDING or "text" not in record[KEY]:  # a limit that lasts for hours is told once
                        rec = _receipt({"task_id": record["task_id"], KEY: {"text": text}}) if state == RECORDED else None
                        n = rec.get(OPEN_NOTES_KEY) if isinstance(rec, dict) else None
                        mid = n.get("message_id") if isinstance(n, dict) and n.get("status") == "sent" else None
                        told = mid if isinstance(mid, str) and mid else None
                        _save(record, {"state": state, "text": text, "at": store.now(), "told": told})
                if record[KEY]["told"] is None:
                    _save(record, {**record[KEY], "told": _tell(record)})
            latest = store.read(record["task_id"], record["run_nonce"])
            if isinstance(latest, dict) and _open_notes_due(latest):
                record[OPEN_NOTES_KEY] = latest[OPEN_NOTES_KEY]
                _retry_open_notes(record)
    except _FAILURES as exc:
        _LOG.warning("verdict of %s not settled: %s", record.get("task_id"), type(exc).__name__)


def _record(record: dict[str, Any]) -> tuple[str, str]:
    """Run the recorder for one review; the new state and what the recorder said."""
    from lu_machinery.common.github_client import GitHubRateLimited
    from lu_machinery.fleet_comms import peer_relay
    from lu_machinery.review import record_cf_verdict as recorder

    task_id, output = record["task_id"], io.StringIO()
    args = [f"--task-id={task_id}"]
    if record.get("pr") is not None:
        args.append(f"--pr={record['pr']}")
    if record.get("review_mode") == "red_team":
        args += ["--review-mode=red_team", f"--red-team-prompt={record.get('prompt_file')}"]
    try:
        with contextlib.suppress(recorder.RecordError):  # the recorder below refuses such a reply in its own words
            verdict, findings = recorder._item_judgments_or_review_verdict(*recorder._task(task_id, store.tasks_dir()))
            if verdict == "BLOCKED" and findings in (0, "unknown"):
                # Review policy: pending CI is not a verdict, and the CTO can classify a missing capability only
                # while the reply is unpublished.
                return LEFT, "BLOCKED without a counted finding is never recorded automatically"
        with peer_relay._login_bin_path():
            try:
                root, _repository = git.resolve_repo(record.get("repo"))
            except repo_root.MachineryConfigError:  # a placed author's wait arrives over SSH without a shell's roots
                repo_root.configure_native_hook_roots(Path.cwd())
                root, _repository = git.resolve_repo(record.get("repo"))
            with contextlib.chdir(root), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                code = recorder.main(args)
    except (GitHubRateLimited, ImportError) as exc:  # ImportError: the release changed under this supervisor
        return PENDING, str(exc)
    except (*_FAILURES, SystemExit) as exc:  # unlike a refusal, its text can carry paths
        return REFUSED, f"the recorder failed ({type(exc).__name__})"
    text = output.getvalue().strip()
    if code == 0:
        return RECORDED, text
    return (PENDING if GitHubRateLimited.code in text else REFUSED), text


def _save(record: dict[str, Any], outcome: dict[str, Any]) -> None:
    path = store.record_path(record["task_id"])
    with store.task_state_lock(path):
        current = store.read(record["task_id"], record["run_nonce"])
        if current is None:
            raise LookupError("the review's record is gone")
        store.replace({**current, KEY: outcome}, path, require_existing=True, settlement_retry=True)
    record[KEY] = outcome


def _receipt(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """What the recorder published, also when only the commit status failed; None after a refusal."""
    with contextlib.suppress(ValueError, LookupError, RecursionError):
        last = json_depth.loads(record[KEY]["text"].splitlines()[-1], max_depth=8)  # not-a-parameter: our own receipt
        if isinstance(last, dict) and last.get("task") == record["task_id"]:
            return last
    return None


def format_open_notes_message(task_id: str, pr: int, head: str, notes: Sequence[Mapping[str, Any]]) -> str:
    """One message with all open notes: ID, title, place, what goes wrong, smallest repair."""
    n = len(notes)
    prios = "/".join(sorted({str(note.get("priority") or "P2") for note in notes})) or "P2"
    act = "Fix it now or give it an owner." if n == 1 else "Fix them now or give each an owner."
    lines = [f"Review {task_id}, PR #{pr}: APPROVED with {n} open {'note' if n == 1 else 'notes'} ({prios}, not blocking) at {head}. {act}"]
    for note in notes:
        raw_loc = note.get("location")
        loc: Mapping[str, Any] = raw_loc if isinstance(raw_loc, Mapping) else {}
        path, start, end = loc.get("path") or "unknown", loc.get("start_line"), loc.get("end_line")
        place = f"{path}:{start}" if start and (not end or end == start) else (f"{path}:{start}-{end}" if start else str(path))
        lines.append(f"- [{note.get('priority', 'P2')}] {note.get('id', '?')}: {note.get('title') or ''}\n"
                     f"  Place: {place}\n  What goes wrong: {note.get('why_wrong') or ''}\n"
                     f"  Smallest repair: {note.get('smallest_fix') or ''}")
    return "\n".join(lines)


def _author_record(task_id: str) -> dict[str, Any] | None:
    if isinstance(hot := item_owner._task(task_id), dict):
        return hot
    from lu_machinery.orchestration.task_record_store import task_archive_lock
    from lu_machinery.review.record_cf_verdict import _hot_or_archived

    root = store.tasks_dir()
    with contextlib.suppress(*_FAILURES), task_archive_lock(root):
        path = _hot_or_archived(root, f"{task_id}.json")
        if path.is_file():
            raw = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=32)  # not-a-parameter: task record depth
            return raw if isinstance(raw, dict) else None
    return None


def _authorized_author_record(author_rec: Mapping[str, Any], record: Mapping[str, Any], pr: int | None) -> bool:
    """Require an authority-side task-store binding to this PR or reviewed branch before routing notes."""
    from lu_machinery.orchestration.fleet_repos import same_repository

    repo, author_repo = record.get("repository"), author_rec.get("repository")
    if not (isinstance(repo, str) and isinstance(author_repo, str) and same_repository(author_repo, repo)):
        return False
    if pr is not None and (author_rec.get("pr") == pr or author_rec.get("delivery_pr") == pr):
        return True
    branch = record.get("review_branch")
    return isinstance(branch, str) and bool(branch) and branch in (
        author_rec.get("worktree_branch"), author_rec.get("branch"), author_rec.get("review_branch"),
    )


def _seat(record: Mapping[str, Any], pr: int | None, author_tasks: Sequence[str] = ()) -> str:
    from lu_machinery.fleet_comms import peer_relay

    owner = None
    if pr is not None and isinstance(record.get("repository"), str):
        with contextlib.suppress(peer_relay.Refused, *_FAILURES):
            owner = peer_relay._ledger_owner(record["repository"], pr)
    if isinstance(owner, str) and owner:
        return item_owner.seat_for({**record, "owner": owner})
    for tid in author_tasks:
        if not isinstance(tid, str) or not tid or tid == record.get("task_id"):
            continue
        with contextlib.suppress(*_FAILURES):
            author_rec = _author_record(tid)
            if not isinstance(author_rec, dict) or not _authorized_author_record(author_rec, record, pr):
                continue
            if item_owner._live(tid):
                return tid
            return item_owner.seat_for({**author_rec, "task_id": tid})
    return item_owner.seat_for(dict(record))


def _publish(record: Mapping[str, Any], *, pr: int | None, body: str) -> tuple[str, str]:
    from lu_machinery.fleet_comms.authority import open_authority_service

    seat = _seat(record, pr)
    key = hashlib.sha256(json.dumps([record.get("run_nonce") or record.get("task_id") or "", seat, body]).encode()).hexdigest()
    with open_authority_service() as service:
        return seat, service.publish_message(
            sender=_SENDER, body=body, recipients=[seat], idempotency_key="verdict-record-" + key,
            provenance={"Source": "dispatcher", "Agent": "dispatcher", "Via": "fleet-comms"},
        ).message_id


def _committed_notice(service: Any, key: str) -> tuple[str, str] | None:
    conn = getattr(service, "_conn", None)
    if conn is None:
        return None
    row = conn.execute(
        "SELECT subject_id FROM authority_idempotency WHERE namespace = 'message' AND idempotency_key = ?", (key,),
    ).fetchone()
    if row is None:
        return None
    msg = service.get_message(str(row["subject_id"]))
    return str(msg.recipient or ""), msg.message_id


def _publish_open_notes(
    record: Mapping[str, Any], *, pr: int, target_head: str, body: str, author_tasks: Sequence[str] = (),
) -> tuple[str, str]:
    """Send open notes with a run/PR/head-bound key, reconciling any committed attempt before rerouting."""
    from lu_machinery.fleet_comms.authority import AuthorityServiceError, open_authority_service

    nonce = record.get("run_nonce") or record.get("task_id") or ""
    key = "verdict-open-notes-" + hashlib.sha256(json.dumps([nonce, pr, target_head]).encode()).hexdigest()
    with open_authority_service() as service:
        if committed := _committed_notice(service, key):
            return committed
        seat = _seat(record, pr, author_tasks)
        try:
            mid = service.publish_message(
                sender=_SENDER, body=body, recipients=[seat], idempotency_key=key,
                provenance={"Source": "dispatcher", "Agent": "dispatcher", "Via": "fleet-comms"},
            ).message_id
        except AuthorityServiceError as exc:
            if "idempotency_key_reused_with_different_payload" in str(exc) and (committed := _committed_notice(service, key)):
                return committed
            raise
        return seat, mid


def _notice_store(
    task_root: Path, task_id: str, task: Mapping[str, Any], outcome: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    from lu_machinery.orchestration.task_record_store import task_archive_lock
    from lu_machinery.review.record_cf_verdict import _hot_or_archived

    with contextlib.suppress(*_FAILURES):
        for _ in range(3):
            with task_archive_lock(task_root):
                path = _hot_or_archived(task_root, f"{task_id}.json")
                if not path.is_file():
                    return None
            with store.task_state_lock(path), task_archive_lock(task_root):
                if _hot_or_archived(task_root, f"{task_id}.json") != path or not path.is_file():
                    continue
                raw = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=32)  # not-a-parameter: task record depth
                if not isinstance(raw, dict) or (task.get("run_nonce") is not None and raw.get("run_nonce") != task["run_nonce"]):
                    return None
                cur = raw.get(OPEN_NOTES_KEY) if isinstance(raw.get(OPEN_NOTES_KEY), dict) else None
                if outcome is None:
                    return cur
                saved = dict(outcome)
                if isinstance(cur, dict) and cur.get("pr") == saved.get("pr") and cur.get("head") == saved.get("head"):
                    if cur.get("status") == "sent" and isinstance(cur.get("message_id"), str) and cur["message_id"]:
                        return cur
                    if cur.get("published") is True and saved.get("status") == "failed":
                        saved["published"] = True
                store.replace({**raw, OPEN_NOTES_KEY: saved}, path, require_existing=True, settlement_retry=True)
                return saved
    return None


def mark_open_notes_published(
    task: Mapping[str, Any], *, task_id: str, task_root: Path, notice: Mapping[str, Any],
) -> dict[str, Any]:
    """Bind a failed open-notes notice to a verified published approval comment so cleanup may retry it."""
    updated = {**notice, "published": True}
    return _notice_store(task_root, task_id, task, updated) or updated


def notify_open_notes(
    task: Mapping[str, Any], *, task_id: str, task_root: Path, pr: int, head: str,
    notes: Sequence[Mapping[str, Any]], reviewed_head: str | None = None,
    author_tasks: Sequence[str] = (), published: bool = False,
) -> dict[str, Any]:
    """Send open notes before publishing an approval; record failure on the task and never raise."""
    from lu_machinery.review.record_cf_verdict import RECORDER_COMMAND

    target_head = reviewed_head or head
    prior = _notice_store(task_root, task_id, task)
    if (prior and prior.get("status") == "sent" and prior.get("pr") == pr
            and prior.get("head") == target_head
            and isinstance(prior.get("message_id"), str) and prior["message_id"]):
        return prior
    if not author_tasks and isinstance(prior, dict) and isinstance(prior.get("author_tasks"), list):
        author_tasks = [t for t in prior["author_tasks"] if isinstance(t, str) and t]
    try:
        body = format_open_notes_message(task_id, pr, head, notes)
        seat, mid = _publish_open_notes({**task, "task_id": task_id}, pr=pr, target_head=target_head,
                                        body=body, author_tasks=author_tasks)
        outcome: dict[str, Any] = {"status": "sent", "pr": pr, "head": target_head, "recipient": seat, "message_id": mid, "at": store.now()}
    except _FAILURES as exc:
        outcome = {"status": "failed", "pr": pr, "head": target_head, "published": published, "error": type(exc).__name__,
                   "retry": f"{RECORDER_COMMAND} --task-id {task_id} --pr {pr}", "at": store.now()}
        if author_tasks:
            outcome["author_tasks"] = list(author_tasks)
    return _notice_store(task_root, task_id, task, outcome) or outcome


def _load_retry_notes(task_id: str) -> Sequence[Mapping[str, Any]]:
    """Read open notes using the same repository-relative normalization as initial publication."""
    from lu_machinery.review import record_cf_verdict as recorder

    with contextlib.suppress(recorder.RecordError):
        task, reply = recorder._task(task_id, store.tasks_dir())
        if isinstance(repo := task.get("repository"), str) and repo:
            with contextlib.suppress(recorder.RecordError):
                reply = recorder.repository_relative_reply(
                    reply, task=task, primary_root=recorder._review_repository_root(repo),
                )
        return recorder._open_note_findings(reply, carry_p2=recorder._carry_p2_profile(task))
    return ()


def _retry_open_notes(record: dict[str, Any]) -> None:
    """Retry a failed open-notes notice once an approval comment exists, regardless of commit-status outcome."""
    if not _open_notes_due(record):
        return
    raw_notice = record.get(OPEN_NOTES_KEY)
    notice: Mapping[str, Any] = raw_notice if isinstance(raw_notice, Mapping) else {}
    receipt = _receipt(record) if isinstance(record.get(KEY), dict) and "text" in record[KEY] else None
    if notice.get("published") is True and isinstance(notice.get("pr"), int) and isinstance(notice.get("head"), str):
        pr, head, reviewed_head = notice["pr"], notice["head"], notice["head"]
    elif isinstance(receipt, dict) and receipt.get("verdict") == "APPROVED" and receipt.get("residuals"):
        pr, head, reviewed_head = receipt.get("pr"), receipt.get("head"), receipt.get("carried_from") or receipt.get("head")
    else:
        return
    if not isinstance(pr, int) or not isinstance(head, str) or not head:
        return
    raw_authors = notice.get("author_tasks")
    author_tasks = [t for t in raw_authors if isinstance(t, str) and t] if isinstance(raw_authors, list) else []
    if notes := _load_retry_notes(record["task_id"]):
        record[OPEN_NOTES_KEY] = notify_open_notes(
            record, task_id=record["task_id"], task_root=store.tasks_dir(), pr=pr,
            head=head, notes=notes, reviewed_head=str(reviewed_head or head),
            author_tasks=author_tasks, published=True,
        )


def _tell(record: dict[str, Any]) -> str:
    """Send one line (or full open notes on retry) to the PR owner or live lead; its message id."""
    state, text, number = record[KEY]["state"], record[KEY]["text"], record.get("pr")
    receipt = _receipt(record)
    if receipt is not None:
        number = receipt["pr"]  # a review ordered for a branch names no pull request itself
        if state == RECORDED and receipt.get("residuals") and (notes := _load_retry_notes(record["task_id"])):
            res = notify_open_notes(
                record, task_id=record["task_id"], task_root=store.tasks_dir(), pr=number,
                head=receipt["head"], notes=notes, reviewed_head=receipt.get("carried_from") or receipt["head"],
                published=True,
            )
            if res.get("status") != "sent":
                raise RuntimeError(str(res.get("error") or "open_notes_send_failed"))
            return str(res["message_id"])
        said = f"{receipt['verdict']} is recorded at {receipt['head']}."
        if state != RECORDED:
            said = (f"{receipt['verdict']} is on the pull request at {receipt['head']}, but its commit status "
                    f"{receipt['status']}" + (" The hourly cleanup tries again." if state == PENDING else ""))
        commands = receipt.get("finding_outcome_commands")
        if isinstance(commands, list) and commands and all(isinstance(cmd, str) and cmd for cmd in commands):
            said += (
                " Before the next round, label each finding (or use --label wrong|invented|no_live_trigger|"
                "out_of_scope|duplicate --evidence '<one line>'): " + "; ".join(commands)
            )
    elif state == PENDING:
        said = f"the verdict is not recorded yet, the hourly cleanup tries again: {text}"
    else:
        said = f"the verdict is not recorded: {text}"
    target = f"branch {record.get('review_branch')}" if number is None else f"PR #{number}"
    return _publish(record, pr=number, body=f"Review {record['task_id']}, {target}: {said}")[1]

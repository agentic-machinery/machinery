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
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth, repo_root
from lu_machinery.dispatcher import git, item_owner, store

# {"state": <below>, "text": <the recorder's own words>, "at": <ISO-8601 UTC>, "told": <message id, None until sent>}
KEY = "verdict_record"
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


def due(record: dict[str, Any]) -> bool:
    """Whether the verdict is still to be recorded, or its author still to be told."""
    noted = record.get(KEY)
    return isinstance(noted, dict) and (noted.get("state") == PENDING or noted.get("told") is None)


def unfinished(record: dict[str, Any]) -> bool:
    """Whether settlement stopped halfway. What GitHub's limit stopped waits for the hourly cleanup instead."""
    return due(record) and not (record[KEY]["state"] == PENDING and "text" in record[KEY])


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
            record[KEY] = current[KEY]
            if record[KEY]["state"] == PENDING:
                state, text = _record(record)
                if state != PENDING or "text" not in record[KEY]:  # a limit that lasts for hours is told once
                    _save(record, {"state": state, "text": text, "at": store.now(), "told": None})
            if record[KEY]["told"] is None:
                _save(record, {**record[KEY], "told": _tell(record)})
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


def _receipt(record: dict[str, Any]) -> dict[str, Any] | None:
    """What the recorder published, also when only the commit status failed; None after a refusal."""
    with contextlib.suppress(ValueError, LookupError, RecursionError):
        last = json_depth.loads(record[KEY]["text"].splitlines()[-1], max_depth=8)  # not-a-parameter: our own receipt
        if isinstance(last, dict) and last.get("task") == record["task_id"]:
            return last
    return None


def _tell(record: dict[str, Any]) -> str:
    """Send one line to the pull request's owner of today, else to whoever ordered the review; its message id."""
    from lu_machinery.fleet_comms import peer_relay
    from lu_machinery.fleet_comms.authority import open_authority_service

    state, text, number, owner = record[KEY]["state"], record[KEY]["text"], record.get("pr"), None
    receipt = _receipt(record)
    if receipt is not None:
        number = receipt["pr"]  # a review ordered for a branch names no pull request itself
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
    if number is not None:
        with contextlib.suppress(peer_relay.Refused):  # an unreadable ownership ledger
            owner = peer_relay._ledger_owner(record["repository"], number)
    target = f"branch {record.get('review_branch')}" if number is None else f"PR #{number}"
    line = f"Review {record['task_id']}, {target}: {said}"
    seat = item_owner.seat_for({**record, "owner": owner} if owner else record)
    key = hashlib.sha256(json.dumps([record["run_nonce"], seat, line]).encode()).hexdigest()
    with open_authority_service() as service:
        # Alone, not in the digest: the author is waiting for this review.
        return service.publish_message(
            sender=_SENDER, body=line, recipients=[seat], idempotency_key="verdict-record-" + key,
            provenance={"Source": "dispatcher", "Agent": "dispatcher", "Via": "fleet-comms"},
        ).message_id

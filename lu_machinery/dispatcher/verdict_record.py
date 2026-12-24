"""Record a finished review's verdict on its pull request when the review settles (#3456).

Settlement runs the author's own command, ``record_cf_verdict``, so every check and refusal is the recorder's.
The task record keeps the outcome under ``verdict_record`` and the author gets one line through Fleet Comms.

``pending`` is written with the terminal record, before the attempt. It stays when GitHub's limit stopped the
recorder or the supervisor died first, and the hourly cleanup (``worker.settle_left_worktrees``) tries again.
Recording by hand at any time is safe: the recorder finds the verdict that is already there.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import logging
import sqlite3
import subprocess
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.dispatcher import git, item_owner, store

KEY = "verdict_record"  # {"state": <below>, "text": <the recorder's own words>, "at": <ISO-8601 UTC>}
PENDING, RECORDED, REFUSED, LEFT = "pending", "recorded", "refused", "left_to_author"
_SENDER = "dispatcher"  # not-a-parameter: this component's own name on its messages
_FAILURES = (OSError, ValueError, LookupError, TypeError, AttributeError, RuntimeError, sqlite3.Error,
             subprocess.SubprocessError)
_LOG = logging.getLogger(__name__)


def mark(record: dict[str, Any]) -> None:
    """Note on a record about to be published as terminal that its verdict is still to be recorded."""
    if (record.get("status") != "done" or record.get("mode") != "read-only"
            or record.get("require_review_verdict") is not True):
        return
    from lu_machinery.review.record_cf_verdict import is_pr_review_dispatch

    if is_pr_review_dispatch(record):
        record[KEY] = {"state": PENDING}


def pending(record: dict[str, Any]) -> bool:
    noted = record.get(KEY)
    return isinstance(noted, dict) and noted.get("state") == PENDING


def settle(record: dict[str, Any]) -> None:
    """Record the verdict of a review marked ``pending`` and tell its author; never raises."""
    if not pending(record):
        return
    try:
        state, text = _record(record)
        first = "text" not in record[KEY]
        _save(record, {"state": state, "text": text, "at": store.now()})
        if state != PENDING or first:  # a limit that lasts for hours is told once
            _tell(record, state, text)
    except _FAILURES as exc:
        _LOG.warning("verdict of %s not settled: %s", record.get("task_id"), type(exc).__name__)


def _record(record: dict[str, Any]) -> tuple[str, str]:
    """Run the recorder for one review; the new state and what the recorder said."""
    from lu_machinery.common.github_client import GitHubRateLimited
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
        root, _repository = git.resolve_repo(record.get("repo"))
        with contextlib.chdir(root), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = recorder.main(args)
    except (GitHubRateLimited, ImportError) as exc:  # ImportError: the release changed under this supervisor
        return PENDING, str(exc)
    except _FAILURES as exc:  # unlike a refusal, its text can carry paths
        return REFUSED, f"the recorder failed ({type(exc).__name__})"
    text = output.getvalue().strip()
    if code == 0:
        return RECORDED, text
    return (PENDING if GitHubRateLimited.code in text else REFUSED), text


def _save(record: dict[str, Any], outcome: dict[str, str]) -> None:
    path = store.record_path(record["task_id"])
    with store.task_state_lock(path):
        current = store.read(record["task_id"], record["run_nonce"])
        if current is not None:
            store.replace({**current, KEY: outcome}, path, require_existing=True, settlement_retry=True)
    record[KEY] = outcome


def _line(record: dict[str, Any], state: str, text: str) -> str:
    review = f"Review {record['task_id']}, PR #{record.get('pr') or 'unknown'}"
    if state == RECORDED:
        receipt = json_depth.loads(text.splitlines()[-1], max_depth=8)
        return f"{review}: {receipt['verdict']} is recorded at {receipt['head']}."
    if state == PENDING:
        return f"{review}: the verdict is not recorded yet, the hourly cleanup tries again: {text}"
    return f"{review}: the verdict is not recorded: {text}"


def _tell(record: dict[str, Any], state: str, text: str) -> None:
    from lu_machinery.fleet_comms.authority import open_authority_service

    line = _line(record, state, text)
    key = hashlib.sha256(json.dumps([record["run_nonce"], line]).encode()).hexdigest()
    with open_authority_service() as service:
        # Alone, not in the digest: the author is waiting for this review.
        service.publish_message(
            sender=_SENDER, body=line, recipients=[item_owner.seat_for(record)], idempotency_key="verdict-record-" + key,
            provenance={"Source": "dispatcher", "Agent": "dispatcher", "Via": "fleet-comms"},
        )

"""Guard and replenish GitHub merge queues from exact-head review and CI evidence."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
import zipfile
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import wraps
from pathlib import Path
from typing import Any, TextIO

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from lu_machinery import state_paths
from lu_machinery.common import json_depth
from lu_machinery.common.github_client import GitHubRateLimited, time_limit
from lu_machinery.common.pr_hold import on_hold as _hold
from lu_machinery.common.repo_root import MachineryConfigError, configured_github_slug, state_root
from lu_machinery.gh_merge_queue_status import extract_pr_number
from lu_machinery.github_check_rollup import (
    actions_run_id,
    bind_workflow_runs,
    group_collapsed_by_name,
    project_check_runs,
)
from lu_machinery.ops import verify_run as ops_verify_run
from lu_machinery.opsec.prepublish import (
    PublishBlocked,
    check_texts,
    normalize_repository,
    publication_boundary,
    publication_cli,
)
from lu_machinery.opsec.prepublish import (
    catalog as prepublish_catalog,
)
from lu_machinery.orchestration import pr_ownership
from lu_machinery.orchestration.fleet_repos import (
    ascii_repo_slug,
    learn_ukrainian_slug,
    parse_ascii_positive_int,
    registered_repo,
    same_repository,
)
from lu_machinery.orchestration.integration_sweep import (
    COMMENTS_UNAVAILABLE,
    NEEDS_COVERAGE,
    NEEDS_SEAT,
    REPLY_OPENER,
    TRUSTED_ASSOCIATIONS,
    Verdict,
    _author_login,
    _edited,
    _field,
    changes_learner_content,
    classify_pr,
    lookup_verdict,
    parse_marker,
    pr_file_paths,
    verdict_detail,
)
from lu_machinery.publish import recovery
from lu_machinery.publish.github import Request, request_run
from lu_machinery.review.tiers import ReviewTier, classify_pr_files, landing_review, review_satisfied
from lu_machinery.secret_redactor import redact_text

# This package's import name, from the unresolved file location: never from __package__, which a
# short import spelling (orchestration.x with scripts/ on sys.path) shortens. Its dotted parts
# are also its directories in checkout-relative paths.
_PACKAGE = f"{Path(os.path.abspath(__file__)).parents[1].name}.{Path(os.path.abspath(__file__)).parent.name}"
_MODULE = f"{_PACKAGE}.{Path(__file__).stem}"
_logger = logging.getLogger(__name__)

FLOOR = 500
# Unchanged errors are printed again once an hour. Steady PR lines print only when they change.
_SUMMARY = timedelta(hours=1)
MARKER = "<!-- mq-keeper head={head} reason={reason} -->"
# No recorded approval for the head that would merge, only some of a Ukrainian
# profile's seats (#12020), or a declared item denominator that is not fully
# covered (#12257). All of these surface as needs-CF, so a queued partial is revoked.
MISSING_CF_STATES = frozenset({"needs-CF", "CF-stale", "CF-unrecorded", NEEDS_SEAT, NEEDS_COVERAGE})
SHA = re.compile(r"[0-9a-f]{40}\Z")
# Armed auto-merge without a queue entry: GitHub holds the PR on a requirement the
# keeper's own checks do not see (a code-owner review, a ruleset), so it is never ready.
ARMED_UNMET = "armed-requirement-unmet"
# Slow mode: ``--apply`` skips a run that starts within this many seconds of
# the last recorded run, so a frequent timer can be throttled without a unit edit.
MIN_INTERVAL_ENV = "MQ_KEEPER_MIN_INTERVAL_SECONDS"
SLOW_FLAG_ENV = "MQ_KEEPER_SLOW_FLAG"
SLOW_INTERVAL_SECONDS = 300
# An --apply pass starts no further pull request after this many seconds; the next pass starts there (#3379).
READ_SECONDS = 120  # not-a-parameter: leaves the last pull request and the ownership check 50 seconds
# No GitHub request of an --apply run outlives this many seconds, so the run ends by itself and saves its state.
RUN_SECONDS = 170  # not-a-parameter: the three minutes a run may take, less ten seconds for local work
# In one round of all pull requests one enqueue may take the rest of a run; any other is stopped after SLOW_SECONDS. It is
# tried again only at the start of a run, one per SLOW_ENQUEUE_SECONDS for all, so the others are still read (#3198).
SLOW_SECONDS = 60  # not-a-parameter: an ordinary pull request needs 5, an enqueue with one or two pages up to 55
SLOW_ENQUEUE_SECONDS = 900  # not-a-parameter: at most two of the ten runs in half an hour
# The ci.result events take three requests each. They are written after the reading, up to this second of a run (#3198).
CI_RESULT_SECONDS = 145  # not-a-parameter: leaves the ownership check 25 seconds
CI_RESULT_KEEP_SECONDS = 7200  # not-a-parameter: one that cannot be written is given up after two hours
CI_RESULT_DONE = {"written", "duplicate", "skipped", "pending", "unregistered"}
PARTIAL_PASS = "merge queue keeper: time budget reached"
# Timer jitter allowance so a throttled minute timer still runs on the fifth minute.
INTERVAL_SLACK_SECONDS = 15
# Per ``"<pr>:<head>"`` state for queue exits (rules core P4): every exit a pass saw, with the
# merge_group runs found for it, and when the exit was alerted.
REQUEUE_STATE = ("ejections", "ejection_alerts")
AGGREGATE_JOBS = frozenset({"CI Gate"})
# A failed job with this in its name runs pytest; its log is read for failing test nodes.
TEST_JOB_MARKER = "pytest"
# A test node that failed merge_group runs of this many distinct PRs within 24 hours is
# reported to the CTO as a defect.
REPEATED_FAILURE_PRS = 2
# The CTO is told once when this many runs in a row failed or were killed.
FAILED_RUNS = 3
EJECTED_NOTE = (
    " The keeper enqueues only a pull request that has never been in the merge queue; every later"
    " enqueue is the owner's own pr-merge (rules core P4). A failing test is fixed, or the test is"
    " deleted with the reason in the commit and a note on its issue, before the owner re-enqueues."
    " A failure with no failing test node is re-enqueued once by the owner, with the recovery"
    " evidence recorded on the PR first."
)
# An exit with no failed merge_group run on record proves no ejection (#3149).
EXIT_UNKNOWN = "queue-exit-unknown"
EXIT_UNKNOWN_NOTE = (
    " The keeper has no failed merge_group run on record for this exit, so its cause is unknown: a run may still be"
    " finishing, or the pull request was taken out by hand or by GitHub. The keeper does not enqueue it again."
    " The owner reads the queue events and merge_group runs of the pull request before the next pr-merge."
)
# Job and check names and failed-test identifiers come from workflow files and CI
# logs, so any PR author controls them; gate reasons embed check names, and
# GitHub error text is unvetted. They reach public issue titles, issue bodies and
# PR comments only through ``display_text`` / ``code_span``, bounded here, and the
# HTML comment marker only through ``marker_value``. Decisions and local log
# lines keep the raw text.
DISPLAY_JOB_LIMIT = 100  # characters of a job name shown, before the id suffix
DISPLAY_TEST_LIMIT = 200  # characters of a failed-test identifier shown
DISPLAY_REASON_LIMIT = 200  # characters of a gate reason or GitHub error shown
DISPLAY_ID_LENGTH = 8  # hex digits of the raw-text digest appended to altered text
MARKER_ID_LENGTH = 16  # hex digits of the raw-text digest that replaces a disallowed marker value


# (pattern, replacement) pairs applied in order by ``display_text``.
_NEUTRALISERS = tuple(
    (re.compile(pattern), replacement)
    for pattern, replacement in (
        (r"@", "(at)"),  # user and team mentions, and bare addresses
        (r"#(?=\d)", "(#)"),  # issue and PR references
        (r"(?i)\bGH-(?=\d)", "GH(-)"),
        (r"\[", "("),  # inline links, images and references
        (r"\]", ")"),
        (r"<", "\u2039"),  # HTML and autolinks
        (r">", "\u203a"),
        (r"`", "'"),  # code spans and fences
        (r"~", "-"),  # tilde fences and strike-through
        (r"&(?=#?\w+;)", "(&)"),  # character references
        (r"://", ":(//)"),  # bare URLs
        (r"(?i)\bwww\.", "www(.)"),
    )
)
_DROPPED_CATEGORIES = frozenset({"Cf", "Cs", "Co", "Cn"})  # format, surrogate, private, unassigned
_SPACED_CATEGORIES = frozenset({"Cc", "Zl", "Zp"})  # control and line or paragraph separators
# Short ASCII without ``<``, ``>``, ``!``, ``@``, brackets, backticks or line breaks:
# such a value can neither end the HTML comment nor mention, link or format anything.
_MARKER_VALUE = re.compile(r"[A-Za-z0-9 _.,;:=+/()-]{1,200}\Z")


def display_text(raw: str, limit: int = DISPLAY_JOB_LIMIT) -> str:
    """Plain text safe for an issue title or Markdown body, deterministic in ``raw``.

    Neutralises mentions (including look-alike ``@`` signs and ``@org/team``),
    Markdown links and images, HTML, backticks and tildes, issue and PR
    auto-references, newlines and control or format characters, then bounds the
    length. Text that had to change gets a short digest of the raw text, so two
    different hostile names never collapse into one title. Benign names pass
    through unchanged, which keeps titles of already filed issues matching.
    """
    text = unicodedata.normalize("NFKC", raw)  # folds full-width and small ``@``, ``#``, backtick, ``<``
    categories = [(char, unicodedata.category(char)) for char in text]
    text = "".join(" " if cat in _SPACED_CATEGORIES else char for char, cat in categories if cat not in _DROPPED_CATEGORIES)
    text = " ".join(text.split())
    for pattern, replacement in _NEUTRALISERS:
        text = pattern.sub(replacement, text)
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "\u2026"
    text = text or "(unnamed)"
    if text != raw:
        text += f" (id:{hashlib.sha256(raw.encode('utf-8', 'surrogatepass')).hexdigest()[:DISPLAY_ID_LENGTH]})"
    return text


def code_span(raw: str, limit: int = DISPLAY_JOB_LIMIT) -> str:
    """``display_text`` inside an inline code span: inert Markdown even if a pattern slips through."""
    return f"`{display_text(raw, limit)}`"


def marker_value(raw: str) -> str:
    """``raw`` for an HTML comment marker when it is allowlisted, else a digest of it.

    Fixed reasons, head SHAs and plain check names keep the markers of comments
    already posted, so de-duplication still finds them. Any other text becomes
    ``sha256-<hex>``: deterministic in ``raw`` and unable to break out of the marker.
    """
    if _MARKER_VALUE.fullmatch(raw):
        return raw
    return f"sha256-{hashlib.sha256(raw.encode('utf-8', 'surrogatepass')).hexdigest()[:MARKER_ID_LENGTH]}"


class KeeperError(RuntimeError):
    """A GitHub response or mutation was incomplete or failed."""


class LandingRefused(KeeperError):
    """The publisher found an unmet requirement on this PR and knows it did not land."""


def _pr_refusal(reason: str) -> bool:
    # PublishBlocked also covers unreadable evidence, configuration and failed writes.
    # Only the publisher's positive decisions count. Every page condition must be known.
    if reason.startswith("ENQUEUE_REFUSED:"):
        return "disarm FAILED" not in reason
    if reason.startswith("PR_ON_HOLD:"):
        return True
    if reason.startswith("OPSEC: merge refused: "):
        return reason.removeprefix("OPSEC: merge refused: ").startswith((
            "merge state BLOCKED", "merge state DIRTY", "merge state BEHIND", "merge state UNSTABLE",
            "PR is a DRAFT", "reviewed head changed", "FAILING checks", "checks still running", "NO_CHECKS:",
            "a Ukrainian review seat", "all three eligible", "recorded review verdict", "no cross-family",
            "no non-author", "this head's review status",
        ))
    return bool(reason) and all(
        line.endswith(" — correct the record or repeat this step") or "  teacher conditions  resolve " in line
        for line in reason.splitlines()
    )


@dataclass(frozen=True)
class DirectLandingConfig:
    """Opt-in configuration for keeper direct landing and/or infrastructure re-enqueue.

    Dormant by default (``direct_config=None``). Every field fails closed when malformed.
    """

    repository: str
    bases: frozenset[str]
    required_checks: tuple[str, ...] = ("CI Gate",)
    verdict_recorder_login: str | None = None
    require_custody: bool = False
    allow_infra_reenqueue: bool = False

    def __post_init__(self) -> None:
        if normalize_repository(self.repository) == "unknown":
            raise KeeperError(f"invalid direct-landing repository: {self.repository!r}")
        if not self.bases or any(
            not isinstance(base, str) or not base or base != base.strip() or any(ord(c) <= 32 for c in base)
            for base in self.bases
        ):
            raise KeeperError("direct-landing configuration requires at least one valid base branch")
        if not self.required_checks or any(
            not isinstance(name, str) or not name.strip() or "\n" in name or "\r" in name
            for name in self.required_checks
        ):
            raise KeeperError("direct-landing configuration requires non-empty single-line required_checks")
        if self.verdict_recorder_login is not None and (
            not isinstance(self.verdict_recorder_login, str)
            or not re.fullmatch(r"\S+", self.verdict_recorder_login)
        ):
            raise KeeperError("invalid verdict_recorder_login")


def _auto_merge_armed(row: Mapping[str, Any]) -> bool:
    request = row.get("autoMergeRequest")
    return isinstance(request, Mapping) and bool(request.get("enabledAt"))


class GitHub:
    def __init__(self, root: Path, repository: str) -> None:
        self.root, self.repository = root, repository
        self.queue_jump = False
        self._run_reads: dict[int, Any] = {}  # Actions runs read this pass, by id (``checks`` binds through them)

    @publication_boundary(KeeperError)
    def call(self, *args: str | Request) -> str:
        try:
            result = request_run(
                args[0] if len(args) == 1 and isinstance(args[0], Request) else ["gh", *args],
                cwd=self.root,
                text=True,
                capture_output=True,
                timeout=60,
                check=False,
            )
        except PublishBlocked as exc:
            if isinstance(args[0], Request) and args[0].verb == "pr-merge" and _pr_refusal(str(exc)):
                raise LandingRefused(f"publish_blocked: {exc}") from exc
            raise
        except subprocess.TimeoutExpired as exc:
            raise KeeperError("GitHub request timed out") from exc
        observation = getattr(result, "github_result", None)
        if observation is not None and (observation.stale or observation.error == "github_rate_limited"):
            raise GitHubRateLimited(observation.reset_at)
        if result.returncode:
            raise KeeperError((result.stderr or result.stdout or "GitHub request failed").strip()[:500])
        cleanup = getattr(result, "enqueue_cleanup", None)
        if cleanup is not None:
            print(f"enqueue-cleanup removed={cleanup['removed']} retained={cleanup['retained']} receipt={cleanup['receipt']}", file=sys.stderr)
        self.queue_jump = getattr(result, "queue_jump", False) is True
        return result.stdout

    def json(self, *args: str | Request) -> Any:
        try:
            return json_depth.loads(self.call(*args), max_depth=512)
        except ValueError as exc:
            raise KeeperError("invalid GitHub JSON") from exc

    def paged(self, request: Request) -> list[dict[str, Any]]:
        request.fields.update(paginate=True, slurp=True)
        pages = self.json(request)
        if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
            raise KeeperError(f"partial pagination: {request.verb}")
        rows = [row for page in pages for row in page]
        if not all(isinstance(row, dict) for row in rows):
            raise KeeperError(f"malformed pagination: {request.verb}")
        return rows

    def identity(self) -> str:
        value = self.json(Request("read-identity")).get("login", "").strip()
        if not value:
            raise KeeperError("authenticated identity unknown")
        return value

    def branch_names(self) -> set[str]:
        rows = self.json(
            "pr", "list", "-R", self.repository, "--state", "open", "--limit", "1000", "--json", "baseRefName"
        )
        if (
            not isinstance(rows, list)
            or len(rows) >= 1000
            or not all(isinstance(row, dict) and isinstance(row.get("baseRefName"), str) for row in rows)
        ):
            raise KeeperError("open PR branch list incomplete")
        return {row["baseRefName"] for row in rows}

    def snapshot(self, branches: set[str]) -> dict[str, Any]:
        data = self.json(Request("read-queue-snapshot", repo=self.repository, branches=branches))
        if not isinstance(data, dict) or data.get("errors"):
            raise KeeperError("partial GraphQL snapshot")
        payload = data.get("data")
        repo = payload.get("repository") if isinstance(payload, dict) else None
        rate = payload.get("rateLimit") if isinstance(payload, dict) else None
        prs = repo.get("pullRequests") if isinstance(repo, dict) else None
        if (
            not isinstance(rate, dict)
            or not isinstance(rate.get("remaining"), int)
            or not isinstance(rate.get("cost"), int)
            or not isinstance(prs, dict)
            or not isinstance(prs.get("nodes"), list)
        ):
            raise KeeperError("incomplete GraphQL snapshot")
        if prs.get("pageInfo", {}).get("hasNextPage") or prs.get("totalCount") != len(prs["nodes"]):
            raise KeeperError("partial open PR page")
        queues = {branch: repo.get(f"q{i}") is not None for i, branch in enumerate(sorted(branches))}
        if any(f"q{i}" not in repo for i in range(len(branches))):
            raise KeeperError("queue configuration unknown")
        return {
            "prs": prs["nodes"],
            "queues": queues,
            "remaining": rate["remaining"],
            "cost": rate["cost"],
            "reset_at": rate.get("resetAt"),
        }

    def comments(self, number: int) -> list[dict[str, Any]]:
        return self.paged(Request("read-comments", repo=self.repository, number=number))

    def pr_file_rows(self, number: int) -> list[dict[str, Any]]:
        try:
            rows = self.paged(Request("read-pr-files", repo=self.repository, number=number))
            pr_file_paths(rows)
            return rows
        except ValueError as exc:
            raise KeeperError(str(exc)) from exc

    def pr_files(self, number: int) -> list[str]:
        return pr_file_paths(self.pr_file_rows(number))

    def checks(self, head: str) -> list[dict[str, Any]]:
        data = self.json(Request("read-checks", repo=self.repository, sha=head))
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("total_count"), int)
            or not isinstance(data.get("check_runs"), list)
            or data["total_count"] != len(data["check_runs"])
        ):
            raise KeeperError("check-runs page incomplete")
        repo = self.repository.removeprefix("github.com/")
        located = {actions_run_id(row, repo) for row in data["check_runs"] if isinstance(row, dict)} - {None}
        if not located <= self._run_reads.keys():
            with contextlib.suppress(KeeperError):  # the binding below then reads each run by itself
                self._read_head_runs(head)
        # The rows are fresh. A run's head, suite and workflow never change, so one read of it binds them all pass.
        rows = bind_workflow_runs(data["check_runs"], head, repo, self.run)
        if rows is None:
            raise KeeperError("check workflow provenance unknown")
        return rows

    def _read_head_runs(self, head: str) -> None:
        """Read the Actions runs of ``head`` in one request; ``run`` reads one the list does not have by itself."""
        pages = self.json(Request("read-head-runs", repo=self.repository, sha=head, paginate=True, slurp=True))
        if not isinstance(pages, list) or not all(
            isinstance(page, dict) and isinstance(page.get("workflow_runs"), list) for page in pages
        ):
            raise KeeperError("workflow run page incomplete")
        listed = [run for page in pages for run in page["workflow_runs"] if isinstance(run, dict)]
        self._run_reads.update({run["id"]: run for run in listed if type(run.get("id")) is int})

    def _read_run(self, run_id: int) -> Any:
        self._run_reads[run_id] = self.json(Request("read-run", repo=self.repository, number=run_id))
        return self._run_reads[run_id]

    def run(self, run_id: int) -> Any:
        """The Actions run as this pass first read it."""
        return self._run_reads[run_id] if run_id in self._run_reads else self._read_run(run_id)

    def head_commit_message(self, sha: str) -> str:
        """The full message of commit ``sha``; fails closed when the read names another commit."""
        data = self.json(Request("read-commit", repo=self.repository, sha=sha))
        commit = data.get("commit") if isinstance(data, dict) else None
        message = commit.get("message") if isinstance(commit, dict) else None
        if not isinstance(data, dict) or data.get("sha") != sha or not isinstance(message, str):
            raise KeeperError("head commit message unknown")
        return message

    def check_annotations(self, check_run_id: int) -> list[dict[str, Any]]:
        """Every annotation of one check run, through the publisher's projection (one JSON array per page)."""
        text = self.call(Request("read-check-annotations", repo=self.repository, number=check_run_id))
        rows: list[dict[str, Any]] = []
        at = pages = 0
        try:
            while (at := len(text) - len(text[at:].lstrip())) < len(text):
                page, at = json_depth.raw_decode(text, at, max_depth=3)
                if not isinstance(page, list) or not all(isinstance(row, dict) for row in page):
                    raise KeeperError("check annotation page incomplete")
                rows.extend(page)
                pages += 1
        except (ValueError, RecursionError) as exc:
            raise KeeperError("invalid check annotation JSON") from exc
        if not pages:
            raise KeeperError("check annotation read returned no page")  # even no annotations is one page, []
        return rows

    def current(self, number: int) -> dict[str, Any]:
        row = self.json(
            "pr",
            "view",
            str(number),
            "-R",
            self.repository,
            "--json",
            "number,title,isDraft,headRefOid,isCrossRepository,baseRefName,autoMergeRequest,mergeStateStatus,state",
        )
        if not isinstance(row, dict):
            raise KeeperError("current PR lookup incomplete")
        row["labels"] = self.paged(Request("read-labels", repo=self.repository, number=number))
        return row

    def membership(self, number: int) -> bool:
        data = self.json(Request("read-membership", repo=self.repository, number=number))
        if not isinstance(data, dict) or data.get("errors"):
            raise KeeperError("queue membership lookup failed")
        node = ((data.get("data") or {}).get("repository") or {}).get("pullRequest")
        if not isinstance(node, dict) or not isinstance(node.get("isInMergeQueue"), bool):
            raise KeeperError("queue membership unknown")
        return node["isInMergeQueue"]

    def squash_blocked(self, number: int, head: str) -> bool | None:
        """Whether the squash text a queued PR will publish has a blocking finding; None when unverified.

        The enqueue mutation takes no commit text: GitHub composes the queued
        squash from the PR's current title and body. pr-merge scanned that text
        at enqueue, and every agent title or body edit is scanned by the
        publisher; this re-reads the current default text, and the message of
        the queue entry's head commit once GitHub reports one, so an edit made
        any other way after enqueue is caught at the next run.
        """
        try:
            data = self.json(Request("read-squash-text", repo=self.repository, number=number))
            pull = data["data"]["repository"]["pullRequest"]
            texts = [pull["viewerMergeHeadlineText"], pull["viewerMergeBodyText"]]
            names = ["default_subject", "default_body"]
            commit = (pull.get("mergeQueueEntry") or {}).get("headCommit")
            if commit is not None:
                texts.append(commit["message"])
                names.append("queue_entry_commit.message")
            if data.get("errors") or pull["headRefOid"] != head or not all(isinstance(text, str) for text in texts):
                return None
        except (KeeperError, KeyError, TypeError, AttributeError):
            return None
        try:
            check_texts(normalize_repository(self.repository), texts, environment={}, field_names=names)
        except PublishBlocked as error:
            return True if error.indices else None
        except Exception:
            return None
        return False

    def enqueue(self, number: int, head: str) -> bool:
        """Enqueue through pr-merge; True when the publisher put the PR at the front of the queue.

        ``expect_queue`` pins the landing kind: the keeper only ever enqueues here, so a base
        branch whose merge queue was turned off is refused instead of squash-merged directly.
        """
        self.call(Request("pr-merge", repo=self.repository, number=number, match_head=head, expect_queue="true"))
        return self.queue_jump

    def direct_merge(self, number: int, head: str) -> None:
        """Direct squash-merge through pr-merge pinned to ``expect_queue="false"`` and exact head."""
        self.call(Request("pr-merge", repo=self.repository, number=number, match_head=head, expect_queue="false"))

    def re_enqueue(self, number: int, head: str, recovery_run_id: int) -> bool:
        """Same-head infrastructure recovery re-enqueue through the publisher's atomic reservation."""
        self.call(
            Request(
                "pr-merge",
                repo=self.repository,
                number=number,
                match_head=head,
                expect_queue="true",
                recovery_run_id=recovery_run_id,
            )
        )
        return self.queue_jump

    def branch_head(self, branch: str) -> str:
        """Return the current 40-hex head SHA of ``branch``; fail closed on unreadable output."""
        data = self.json(Request("read-branch", repo=self.repository, branch=branch))
        commit = data.get("commit") if isinstance(data, dict) else None
        sha = commit.get("sha") if isinstance(commit, dict) else None
        if not isinstance(sha, str) or not SHA.fullmatch(sha):
            raise KeeperError(f"base branch head unknown for {branch}")
        return sha

    def head_runs(self, sha: str) -> list[dict[str, Any]]:
        """Return the complete Actions workflow runs page for commit ``sha``."""
        data = self.json(Request("read-head-runs", repo=self.repository, sha=sha))
        if (
            not isinstance(data, dict)
            or type(data.get("total_count")) is not int
            or not isinstance(data.get("workflow_runs"), list)
            or data["total_count"] != len(data["workflow_runs"])
            or not all(isinstance(item, dict) for item in data["workflow_runs"])
        ):
            raise KeeperError("base branch workflow runs incomplete")
        return list(data["workflow_runs"])

    def dequeue(self, node_id: str) -> None:
        data = self.json(Request("pr-dequeue", repo=self.repository, node_id=node_id))
        if not isinstance(data, dict) or data.get("errors") or not (data.get("data") or {}).get("dequeuePullRequest"):
            raise KeeperError("dequeue failed")

    def disarm(self, number: int) -> None:
        self.call(Request("pr-disarm", repo=self.repository, number=number))

    def comment(self, number: int, body: str) -> None:
        self.call(Request("pr-comment", repo=self.repository, number=number, body=body))

    def timeline(self, number: int) -> list[dict[str, Any]]:
        return self.paged(Request("read-timeline", repo=self.repository, number=number))

    def created_at(self, number: int) -> str:
        """PR creation is a complete lower bound when its queue-entry event is absent."""
        pull = self.json(Request("read-pull", repo=self.repository, number=number))
        stamp = pull.get("created_at") if isinstance(pull, dict) else None
        if not isinstance(stamp, str):
            raise KeeperError("PR creation time unknown")
        try:
            datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError as exc:
            raise KeeperError("PR creation time invalid") from exc
        return stamp

    def runs(self, since: str) -> list[dict[str, Any]]:
        end = datetime.now(UTC).replace(microsecond=0)
        try:
            start = datetime.fromisoformat(since.replace("Z", "+00:00")).astimezone(UTC).replace(microsecond=0)
        except ValueError:
            start = end - timedelta(days=1)
        return self._runs_window(start, end)

    def _runs_window(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        if start > end:
            return []
        pages = self.json(
            Request(
                "read-runs",
                repo=self.repository,
                start=start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                end=end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                paginate=True,
                slurp=True,
            )
        )
        if not isinstance(pages, list) or not all(
            isinstance(page, dict) and isinstance(page.get("workflow_runs"), list) for page in pages
        ):
            raise KeeperError("merge_group run pagination incomplete")
        runs = [item for page in pages for item in page["workflow_runs"]]
        total = pages[0].get("total_count") if pages else None
        if type(total) is int and total > 1000:
            if start == end:
                raise KeeperError("merge_group run cap exceeded within one second")
            middle = start + timedelta(seconds=int((end - start).total_seconds()) // 2)
            return self._runs_window(start, middle) + self._runs_window(middle + timedelta(seconds=1), end)
        if not all(isinstance(item, dict) for item in runs) or not pages or pages[0].get("total_count") != len(runs):
            raise KeeperError("merge_group run page incomplete")
        return runs

    def jobs(self, run_id: int) -> list[dict[str, Any]]:
        data = self.json(Request("read-jobs", repo=self.repository, number=run_id))
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("jobs"), list)
            or not all(isinstance(job, dict) for job in data["jobs"])
        ):
            raise KeeperError("merge_group job page incomplete")
        if "total_count" in data:
            total = data["total_count"]
            if type(total) is not int or total > 100 or total != len(data["jobs"]):
                raise KeeperError("merge_group job page incomplete")
        return list(data["jobs"])

    def attempt_jobs(self, run_id: int, attempt: int) -> list[dict[str, Any]]:
        """The jobs of exactly one run attempt (GitHub's attempt-specific read); a rerun's are never another's."""
        data = self.json(Request("read-attempt-jobs", repo=self.repository, number=run_id, attempt=attempt))
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("jobs"), list)
            or not all(isinstance(job, dict) for job in data["jobs"])
            or type(data.get("total_count")) is not int
            or data["total_count"] > 100
            or data["total_count"] != len(data["jobs"])
        ):
            raise KeeperError("merge_group attempt job page incomplete")
        return list(data["jobs"])

    def job_failure(self, job_id: int) -> tuple[list[str], str | None]:
        """Test nodes and the first setup-error line from the one log fetch this call already makes.

        Node identifiers stay relative source paths. The error line is one bounded line for an
        infrastructure report, or ``None`` when that log has no setup-error marker. The runner
        exit line is not a marker.
        """
        log = self.call("run", "view", "-R", self.repository, "--job", str(job_id), "--log")
        if not isinstance(log, str):
            raise KeeperError("job log incomplete")
        return _failed_test_nodes(log), _first_setup_error_line(log)

    def failed_tests(self, job_id: int) -> list[str]:
        """Failing test node identifiers from the job log. See ``job_failure``."""
        return self.job_failure(job_id)[0]


_SYSTEMD_UNIT_SUFFIXES = (".service", ".timer", ".target", ".service.j2", ".timer.j2", ".target.j2")
_SOURCES_UNIT_SUFFIXES = (".service", ".timer", ".service.j2", ".timer.j2")
_VERIFY_WORD_RE = re.compile(r"\bverify_words?\b")
_VERIFY_WORD_CODE_SUFFIXES = (".py", ".sh", ".ts", ".js", ".mjs")
_VERIFY_SOURCE_READ_LIMIT = 262_144
_UNSAFE_REF_CHARS = frozenset(":~^?*\\[\x7f")


def _str_in(value: object, allowed: Collection[str]) -> bool:
    """Safe string set-membership check; never raises TypeError on unhashable JSON values."""
    return isinstance(value, str) and value in allowed


def _local_git_env() -> dict[str, str]:
    """Sanitized environment for local Git inspections, stripped of ambient ``GIT_*`` overrides."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update({
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_GRAFT_FILE": os.devnull,
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_TERMINAL_PROMPT": "0",
    })
    return env


def _safe_git_branch(base_name: str | None) -> bool:
    return (
        isinstance(base_name, str)
        and bool(base_name)
        and not base_name.startswith(("-", "/"))
        and not base_name.endswith(("/", "."))
        and ".." not in base_name
        and "@{" not in base_name
        and not any(ch.isspace() or ord(ch) < 32 or ch in _UNSAFE_REF_CHARS for ch in base_name)
    )


def _safe_remote_origin(repo_root: Path) -> str | None:
    try:
        origin = subprocess.run(
            ["git", "-C", str(repo_root), "config", "--get", "remote.origin.url"],
            env=_local_git_env(),
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    remote_url = origin.stdout.strip() if origin.returncode == 0 else ""
    if not remote_url or remote_url.startswith("-") or any(ord(ch) < 32 or ord(ch) == 127 for ch in remote_url):
        return None
    return remote_url


def _cat_bounded_git_blob(
    spec: str,
    *,
    repo_root: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Read one Git blob by ``<rev>:<path>`` if and only if its size is within ``_VERIFY_SOURCE_READ_LIMIT``."""
    run_env = dict(env) if env is not None else _local_git_env()
    if repo_root is not None:
        size_proc = subprocess.run(
            ["git", "-C", str(repo_root), "--no-replace-objects", "cat-file", "-s", spec],
            env=run_env,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    else:
        size_proc = subprocess.run(
            ["git", "--no-replace-objects", "cat-file", "-s", spec],
            env=run_env,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    if size_proc.returncode != 0:
        return None
    try:
        size = int(size_proc.stdout.strip())
    except ValueError:
        return None
    if size < 0 or size > _VERIFY_SOURCE_READ_LIMIT:
        return None
    if repo_root is not None:
        blob_proc = subprocess.run(
            ["git", "-C", str(repo_root), "--no-replace-objects", "cat-file", "-p", spec],
            env=run_env,
            capture_output=True,
            check=False,
            timeout=10,
        )
    else:
        blob_proc = subprocess.run(
            ["git", "--no-replace-objects", "cat-file", "-p", spec],
            env=run_env,
            capture_output=True,
            check=False,
            timeout=10,
        )
    if blob_proc.returncode != 0:
        return None
    return blob_proc.stdout.decode("utf-8", errors="ignore")


def _fetch_isolated_pr_refs(
    remote_url: str,
    iso_env: Mapping[str, str],
    *,
    number: int,
    base_name: str | None = None,
    approved: str | None = None,
) -> bool:
    """Fetch PR head (plus optional base branch and approved commit) into an isolated object store."""
    env = dict(iso_env)
    if base_name is not None:
        fetched = subprocess.run(
            [
                "git",
                "fetch",
                "--no-tags",
                "--quiet",
                "--no-recurse-submodules",
                remote_url,
                f"+refs/pull/{number}/head:refs/keeper/pr",
                f"+refs/heads/{base_name}:refs/keeper/base",
            ],
            env=env,
            capture_output=True,
            check=False,
            timeout=30,
        )
    else:
        fetched = subprocess.run(
            [
                "git",
                "fetch",
                "--no-tags",
                "--quiet",
                "--no-recurse-submodules",
                remote_url,
                f"+refs/pull/{number}/head:refs/keeper/pr",
            ],
            env=env,
            capture_output=True,
            check=False,
            timeout=30,
        )
    if fetched.returncode != 0:
        return False
    if approved is not None:
        have_approved = subprocess.run(
            ["git", "--no-replace-objects", "cat-file", "-e", f"{approved}^{{commit}}"],
            env=env,
            capture_output=True,
            check=False,
            timeout=10,
        )
        if have_approved.returncode != 0:
            subprocess.run(
                ["git", "fetch", "--no-tags", "--quiet", "--no-recurse-submodules", remote_url, approved],
                env=env,
                capture_output=True,
                check=False,
                timeout=30,
            )
    return True


class _VerifyBlobReader:
    """Lazily populated single-fetch Git blob reader scoped to one ``verify_run`` pass."""

    def __init__(
        self,
        repo_root: Path | None,
        *,
        number: int | None,
        head: str | None,
        base_name: str | None,
    ) -> None:
        self.repo_root = repo_root
        self.number = number if type(number) is int and number > 0 else None
        self.head = head if isinstance(head, str) and SHA.fullmatch(head) else None
        self.base_name = base_name if _safe_git_branch(base_name) else None
        self._stack = contextlib.ExitStack()
        self._iso_attempted = False
        self._iso_env: dict[str, str] | None = None
        self._diff_base_resolved = False
        self._diff_base_sha: str | None = None
        self._diff_base_isolated = False

    def __enter__(self) -> _VerifyBlobReader:
        return self

    def __exit__(self, *exc: object) -> None:
        self._stack.close()

    def _ensure_isolated(self) -> dict[str, str] | None:
        if self._iso_attempted:
            return self._iso_env
        self._iso_attempted = True
        if self.repo_root is None or self.number is None or self.head is None:
            return None
        remote_url = _safe_remote_origin(self.repo_root)
        if not remote_url:
            return None
        from lu_machinery.review import record_cf_verdict

        try:
            env = self._stack.enter_context(record_cf_verdict.isolated_object_store(self.repo_root))
            iso_env = {**env, "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1"}
            if not _fetch_isolated_pr_refs(remote_url, iso_env, number=self.number, base_name=self.base_name):
                return None
            have_head = subprocess.run(
                ["git", "--no-replace-objects", "cat-file", "-e", f"{self.head}^{{commit}}"],
                env=iso_env,
                capture_output=True,
                check=False,
                timeout=10,
            )
            if have_head.returncode != 0:
                return None
            self._iso_env = iso_env
            return self._iso_env
        except (OSError, subprocess.SubprocessError, ValueError):
            return None

    def _proven_diff_base(self) -> tuple[str | None, bool]:
        """Return ``(merge_base_sha, use_isolated_store)``; fail closed (``None``) when unproven."""
        if self._diff_base_resolved:
            return self._diff_base_sha, self._diff_base_isolated
        self._diff_base_resolved = True
        if self.repo_root is None or self.head is None or self.base_name is None:
            return None, False
        # When a PR number and remote origin exist, prove merge-base against the live fetched
        # remote base and exact PR head in the isolated store (never a stale local tracking ref).
        if self.number is not None and _safe_remote_origin(self.repo_root) is not None:
            iso_env = self._ensure_isolated()
            if iso_env is None:
                return None, False
            mb = subprocess.run(
                ["git", "--no-replace-objects", "merge-base", "refs/keeper/base", self.head],
                env=iso_env,
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            candidate = mb.stdout.strip()
            if mb.returncode == 0 and SHA.fullmatch(candidate):
                self._diff_base_sha = candidate
                self._diff_base_isolated = True
                return candidate, True
            return None, False
        # Local-only repository fallback (no PR number/remote): still requires a proven merge-base.
        local_env = _local_git_env()
        for base_ref in (f"refs/remotes/origin/{self.base_name}", f"refs/heads/{self.base_name}"):
            mb = subprocess.run(
                ["git", "-C", str(self.repo_root), "--no-replace-objects", "merge-base", base_ref, self.head],
                env=local_env,
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            candidate = mb.stdout.strip()
            if mb.returncode == 0 and SHA.fullmatch(candidate):
                self._diff_base_sha = candidate
                self._diff_base_isolated = False
                return candidate, False
        return None, False

    def read(self, path: str, removed: bool) -> str | None:
        """Read a bounded Git blob at the exact PR ``head`` (or proven diff base for removals)."""
        if (
            self.repo_root is None
            or self.head is None
            or not path
            or path.startswith(("/", "-"))
            or ".." in Path(path).parts
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in path)
        ):
            return None
        try:
            if not removed:
                local_blob = _cat_bounded_git_blob(f"{self.head}:{path}", repo_root=self.repo_root)
                if local_blob is not None:
                    return local_blob
                iso_env = self._ensure_isolated()
                if iso_env is None:
                    return None
                return _cat_bounded_git_blob(f"{self.head}:{path}", env=iso_env)
            base_sha, use_iso = self._proven_diff_base()
            if base_sha is None:
                return None
            if use_iso:
                return _cat_bounded_git_blob(f"{base_sha}:{path}", env=self._iso_env)
            return _cat_bounded_git_blob(f"{base_sha}:{path}", repo_root=self.repo_root)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None


def _repo_verify_run_areas(repository: str) -> tuple[str, ...]:
    """Return the verify_run areas ``repository`` marks as required (default: all verify_run areas).

    Reads the optional ``verify_run_areas`` list from the matching repository row in
    ``lu_machinery/config/fleet_repos.yaml`` (via ``prepublish.catalog``). An unreadable
    catalog or malformed area list fails closed with ``KeeperError``.
    """
    target = normalize_repository(repository)
    try:
        catalog = prepublish_catalog()
    except PublishBlocked as exc:
        raise KeeperError(f"verify_run repository catalog unavailable: {exc}") from exc
    if not isinstance(catalog, Mapping):
        raise KeeperError("verify_run repository catalog malformed")
    matches: list[Mapping[str, Any]] = []
    for row in catalog.values():
        if not isinstance(row, Mapping):
            continue
        slugs = [row.get("github"), row.get("alternate_github")]
        if any(isinstance(slug, str) and normalize_repository(slug) == target for slug in slugs):
            matches.append(row)
    if len(matches) > 1:
        raise KeeperError(f"ambiguous repository catalog entry for {repository}")
    if not matches or "verify_run_areas" not in matches[0]:
        return ops_verify_run.AREAS
    configured = matches[0]["verify_run_areas"]
    if (
        not isinstance(configured, list)
        or not all(isinstance(area, str) and area in ops_verify_run.AREAS for area in configured)
        or len(set(configured)) != len(configured)
    ):
        raise KeeperError(f"invalid verify_run_areas configuration for {repository}")
    return tuple(area for area in ops_verify_run.AREAS if area in configured)


def _norm_pr_path(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    norm = raw.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


def _verify_run_areas_for_files(
    files: Sequence[str],
    *,
    repository: str,
    file_rows: Sequence[Mapping[str, Any]] | None = None,
    repo_root: Path | None = None,
    head: str | None = None,
    base_name: str | None = None,
    number: int | None = None,
    blob_reader: Callable[[str, bool], str | None] | None = None,
) -> tuple[str, ...]:
    """Map PR diff paths (and exact-tree ``verify_word`` callers) to required ``verify_run`` areas."""
    allowed = set(_repo_verify_run_areas(repository))
    if not allowed:
        return ()
    patches_by_path: dict[str, str] = {}
    status_by_path: dict[str, str] = {}
    previous_by_path: dict[str, str] = {}
    if file_rows:
        for row in file_rows:
            if not isinstance(row, Mapping):
                continue
            cleaned_name = _norm_pr_path(row.get("filename"))
            cleaned_prev = _norm_pr_path(row.get("previous_filename"))
            status = row.get("status")
            if cleaned_name and isinstance(status, str):
                status_by_path[cleaned_name] = status.casefold()
            if cleaned_name and cleaned_prev:
                previous_by_path[cleaned_name] = cleaned_prev
            patch = row.get("patch")
            if isinstance(patch, str):
                if cleaned_name:
                    patches_by_path[cleaned_name] = patch
                if cleaned_prev:
                    patches_by_path[cleaned_prev] = patch

    matched: set[str] = set()
    previous_paths = set(previous_by_path.values())
    blob_candidates: list[tuple[str, bool]] = []
    seen_candidates: set[tuple[str, bool]] = set()
    for raw_path in files:
        norm = _norm_pr_path(raw_path)
        if not norm or norm.startswith(("tests/", "docs/")):
            continue
        lower = norm.casefold()
        base = norm.rsplit("/", 1)[-1]
        base_lower = base.casefold()
        if "api" in allowed and (
            norm.startswith(("lu_machinery/api/", "scripts/api/", "scripts/project_api/", "dashboards/"))
            or base in {"route_contracts.py", "page_contracts.py"}
            or (lower.endswith(".html") and "dashboard" in lower)
        ):
            matched.add("api")
        if "host" in allowed and (
            norm.startswith(("packaging/systemd/", "lu_machinery/packaging/systemd/"))
            or "/systemd/" in f"/{norm}"
            or base == "learn-ukrainian-loopback.target"
            or base_lower.endswith(_SYSTEMD_UNIT_SUFFIXES)
        ):
            matched.add("host")
        if "sources" in allowed and "sources" not in matched:
            if (
                norm.startswith((".mcp/servers/sources/", "lu_machinery/sources/", "scripts/verification/"))
                or norm == "lu_machinery/ops/verify_run.py"
                or ("sources" in base_lower and base_lower.endswith(_SOURCES_UNIT_SUFFIXES))
            ):
                matched.add("sources")
            else:
                # A path that appears only as a rename's previous_filename does not exist at PR head;
                # inspect it at the proven diff base (removed=True), never at PR head.
                is_removed = status_by_path.get(norm) == "removed" or (
                    norm in previous_paths and norm not in status_by_path
                )
                for cand_path, cand_removed in (
                    (norm, is_removed),
                    *((previous_by_path[norm], True) for _ in (0,) if norm in previous_by_path),
                ):
                    if not cand_path.casefold().endswith(_VERIFY_WORD_CODE_SUFFIXES):
                        continue
                    patch = patches_by_path.get(cand_path)
                    if isinstance(patch, str) and _VERIFY_WORD_RE.search(patch):
                        matched.add("sources")
                        break
                    pair = (cand_path, cand_removed)
                    if pair not in seen_candidates:
                        seen_candidates.add(pair)
                        blob_candidates.append(pair)

    if "sources" in allowed and "sources" not in matched and blob_candidates:
        with contextlib.ExitStack() as stack:
            reader = (
                blob_reader
                if blob_reader is not None
                else stack.enter_context(
                    _VerifyBlobReader(repo_root, number=number, head=head, base_name=base_name)
                ).read
            )
            for cand_path, cand_removed in blob_candidates:
                blob = reader(cand_path, cand_removed)
                # Fail closed: an unreadable PR-head or proven-base blob requires Sources verification.
                if blob is None or _VERIFY_WORD_RE.search(blob):
                    matched.add("sources")
                    break

    return tuple(area for area in ops_verify_run.AREAS if area in matched and area in allowed)


def _run_verify_gate(
    files: Sequence[str],
    *,
    repository: str,
    verify_runner: Callable[[Sequence[str]], Mapping[str, Any]] | None,
    file_rows: Sequence[Mapping[str, Any]] | None = None,
    gh: GitHub | None = None,
    number: int | None = None,
    head: str | None = None,
    base_name: str | None = None,
) -> tuple[bool, tuple[str, ...], str]:
    """Run ``verify_run`` for every touched required area; fail closed on error or bad receipt."""
    blob_reader: Callable[[str, bool], str | None] | None = None
    gh_reader = getattr(gh, "read_source_blob", None) if gh is not None else None
    if callable(gh_reader) and number is not None and isinstance(head, str):
        reader_fn = gh_reader
        num_ref = number
        head_ref = head
        base_ref = base_name

        def _gh_blob_reader(path: str, removed: bool) -> str | None:
            result = reader_fn(num_ref, head_ref, path, base_name=base_ref, removed=removed)
            return result if isinstance(result, str) else None

        blob_reader = _gh_blob_reader
    try:
        areas = _verify_run_areas_for_files(
            files,
            repository=repository,
            file_rows=file_rows,
            repo_root=gh.root if gh is not None else None,
            head=head,
            base_name=base_name,
            number=number,
            blob_reader=blob_reader,
        )
    except KeeperError as exc:
        return False, ops_verify_run.AREAS, str(exc)
    if not areas:
        return True, (), ""
    runner = verify_runner or ops_verify_run.run
    try:
        receipt = runner(areas)
    except (ops_verify_run.VerifyFailure, KeeperError, OSError, ValueError, TypeError) as exc:
        return False, areas, f"{type(exc).__name__}: {exc}"
    if not isinstance(receipt, Mapping) or receipt.get("ok") is not True or not isinstance(receipt.get("areas"), list):
        failed_areas: list[str] = []
        if isinstance(receipt, Mapping) and isinstance(receipt.get("areas"), list):
            for entry in receipt["areas"]:
                if isinstance(entry, Mapping) and isinstance(entry.get("area"), str) and entry.get("ok") is not True:
                    failed_areas.append(entry["area"])
        reported = tuple(a for a in areas if a in failed_areas) if failed_areas else areas
        return False, reported, "verify_run receipt not ok"
    by_area: dict[str, Mapping[str, Any]] = {
        entry["area"]: entry
        for entry in receipt["areas"]
        if isinstance(entry, Mapping) and isinstance(entry.get("area"), str)
    }
    bad = tuple(area for area in areas if area not in by_area or by_area[area].get("ok") is not True)
    if bad:
        return False, bad, "verify_run area missing or failed"
    return True, areas, ""


def _exit_unreported(previous: Mapping[str, Any], number: int, head: str) -> bool:
    """Whether the keeper still owes PR ``number`` a queue-exit report or a removal comment."""
    key = f"{number}:{head}"
    return (
        str(number) in previous["queued"]
        or (
            key not in previous.get("ejection_alerts", {})
            and any(key in previous.get(name, {}) for name in ("ejections", "undiagnosed"))
        )
        or any(item.startswith(f"{number}:") for item in previous.get("pending_comments", {}))
    )


def _reading_order(rows: Sequence[dict[str, Any]], resume_at: object) -> list[dict[str, Any]]:
    """``rows`` as the snapshot lists them, or from ``resume_at`` down and then from the highest number down."""
    if type(resume_at) is not int:
        return list(rows)
    numbered = [(row["number"] if isinstance(row.get("number"), int) else 0, row) for row in rows]
    return [row for _number, row in sorted(numbered, key=lambda item: (item[0] > resume_at, -item[0]))]


def _latest(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return max(rows, key=lambda item: item.get("started_at") or item.get("created_at") or "")


def _check_state(checks: list[dict[str, Any]], head: str) -> str:
    """``ok``, a pending reason or ``CI-red-<check>`` for ``CI Gate`` at ``head``."""
    for row in checks:
        if not isinstance(row, dict) or row.get("head_sha") != head or not isinstance(row.get("name"), str):
            return "CI-unknown"
    names, _ = group_collapsed_by_name(project_check_runs(checks))
    required = ["CI Gate"]
    pending: str | None = None
    for name in required:
        rows = names.get(name, [])
        if not rows:
            pending = pending or f"CI-pending-{name}"
            continue
        for row in rows:
            if row.get("status") != "COMPLETED":
                pending = pending or f"CI-pending-{name}"
                continue
            if row.get("conclusion") != "SUCCESS":
                return f"CI-red-{name}"
    return pending or "ok"


def _direct_check_state(
    checks: list[dict[str, Any]], head: str, required_checks: Sequence[str] = ("CI Gate",)
) -> str:
    """Exact-head check state for opt-in direct landing.

    Every configured required check must exist, be COMPLETED and SUCCESS, and every
    other check run on ``head`` must be COMPLETED with SUCCESS, SKIPPED or NEUTRAL.
    Zero checks, missing required checks, cancelled checks or malformed rows fail closed.
    """
    for row in checks:
        if not isinstance(row, dict) or row.get("head_sha") != head or not isinstance(row.get("name"), str):
            return "CI-unknown"
    if not checks:
        return "CI-missing"
    names, _ = group_collapsed_by_name(project_check_runs(checks))
    pending: str | None = None
    for name in required_checks:
        rows = names.get(name, [])
        if not rows:
            pending = pending or f"CI-pending-{name}"
            continue
        for row in rows:
            if row.get("status") != "COMPLETED":
                pending = pending or f"CI-pending-{name}"
                continue
            conclusion = row.get("conclusion")
            if conclusion == "CANCELLED":
                return f"CI-cancelled-{name}"
            if conclusion != "SUCCESS":
                return f"CI-red-{name}"
    required_set = set(required_checks)
    for name, rows in sorted(names.items()):
        if name in required_set:
            continue
        for row in rows:
            if row.get("status") != "COMPLETED":
                pending = pending or f"CI-pending-{name}"
                continue
            conclusion = row.get("conclusion")
            if conclusion == "CANCELLED":
                return f"CI-cancelled-{name}"
            if conclusion not in {"SUCCESS", "SKIPPED", "NEUTRAL"}:
                return f"CI-red-{name}"
    return pending or "ok"


def _failed_check_run_ids(check_rows: Sequence[Mapping[str, Any]], head: str) -> list[int]:
    """Extract positive Actions run or check-run IDs for failing/cancelled checks on ``head``."""
    found: set[int] = set()
    for row in check_rows:
        if not isinstance(row, Mapping) or row.get("head_sha") != head:
            continue
        conclusion = str(row.get("conclusion") or "").lower()
        if conclusion not in {"failure", "cancelled", "timed_out", "action_required", "startup_failure"}:
            continue
        wf_id = row.get("workflow_run_id")
        if type(wf_id) is int and wf_id > 0:
            found.add(wf_id)
            continue
        for field in ("details_url", "html_url"):
            url = row.get(field)
            if isinstance(url, str):
                match = re.search(r"/actions/runs/([^/?#]+)", url)
                if match:
                    parsed = parse_ascii_positive_int(match[1])
                    if parsed is not None:
                        found.add(parsed)
                        break
        else:
            row_id = row.get("id")
            if type(row_id) is int and row_id > 0:
                found.add(row_id)
    return sorted(found)


def _base_ci_state(gh: GitHub, base: str) -> tuple[str, str | None, list[int]]:
    """Return ``(status, base_sha, run_ids)`` for the latest completed CI run(s) on ``base`` head.

    ``status`` is one of ``"green"``, ``"red"``, ``"pending"``, ``"none"`` or ``"unknown"``.
    A red latest completed run for any workflow on ``base_sha`` blocks all direct merges on
    ``base`` and returns those failing run IDs so the keeper alerts ``claude-cto`` once.
    """
    try:
        base_sha = gh.branch_head(base)
        runs = gh.head_runs(base_sha)
    except KeeperError:
        return "unknown", None, []
    relevant: list[dict[str, Any]] = []
    for item in runs:
        if item.get("head_sha") != base_sha:
            continue
        event = item.get("event")
        if event in {"pull_request", "pull_request_target"}:
            continue
        if event == "push" and item.get("head_branch") not in {None, base}:
            continue
        relevant.append(item)
    if not relevant:
        return "none", base_sha, []
    completed_by_workflow: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    pending_ids: set[int] = set()
    for item in relevant:
        status = item.get("status")
        run_id = item.get("id")
        if status == "completed":
            wf_key = item.get("workflow_id") if type(item.get("workflow_id")) is int else (
                item.get("name") if isinstance(item.get("name"), str) and item.get("name") else run_id
            )
            completed_by_workflow[wf_key].append(item)
        elif status in {"queued", "in_progress", "waiting", "pending", "requested"}:
            if type(run_id) is int and run_id > 0:
                pending_ids.add(run_id)
        else:
            return "unknown", base_sha, []
    if completed_by_workflow:
        red_ids: set[int] = set()
        for group in completed_by_workflow.values():
            latest = max(
                group,
                key=lambda r: (
                    str(r.get("updated_at") or r.get("created_at") or ""),
                    r["id"] if type(r.get("id")) is int else 0,
                ),
            )
            conclusion = latest.get("conclusion")
            if not isinstance(conclusion, str) or not conclusion:
                return "unknown", base_sha, []
            if conclusion not in {"success", "neutral", "skipped"}:
                if type(latest.get("id")) is int and latest["id"] > 0:
                    red_ids.add(latest["id"])
                else:
                    return "red", base_sha, sorted(red_ids)
        if red_ids:
            return "red", base_sha, sorted(red_ids)
        return "green", base_sha, []
    return "pending", base_sha, sorted(pending_ids)


def _landing_tier(row: Mapping[str, Any], files: object, repository: str | None) -> ReviewTier:
    tier = classify_pr_files(
        files, repository=repository, pr_number=row.get("number"), expected_head=row.get("headRefOid"),
    )
    return landing_review(tier, is_cross_repository=row.get("isCrossRepository")).tier


def _direct_reason(
    row: Mapping[str, Any],
    verdict: Verdict,
    check_state: str,
    *,
    tier: ReviewTier,
    repo_matches: bool,
    base_matches: bool,
    base_ci_status: str,
    custody_error: str | None = None,
) -> str:
    """Why a head may not direct-land, or ``ready``."""
    if not repo_matches:
        return "direct-land-repo-mismatch"
    if not base_matches:
        return "direct-land-base-not-configured"
    if not isinstance(row.get("headRefOid"), str) or not SHA.fullmatch(row["headRefOid"]):
        return "head-unknown"
    if row.get("isDraft") is not False:
        return "draft" if row.get("isDraft") is True else "draft-unknown"
    hold = _hold(row)
    if hold is not False:
        return "hold" if hold else "hold-unknown"
    if custody_error:
        return custody_error
    if not review_satisfied(tier, verdict.state):
        return "needs-CF" if verdict.state in MISSING_CF_STATES else f"CF-{verdict.state.lower()}"
    if check_state != "ok":
        return check_state
    merge_state = row.get("mergeStateStatus")
    if not isinstance(merge_state, str) or not merge_state:
        return "merge-state-unknown"
    if merge_state == "DIRTY":
        return "merge-conflict"
    if merge_state not in {"CLEAN", "HAS_HOOKS"}:
        return f"merge-state-{merge_state.lower()}"
    if base_ci_status == "red":
        return "base-ci-red"
    if base_ci_status == "pending":
        return "base-ci-pending"
    if base_ci_status == "unknown":
        return "base-ci-unknown"
    return "ready"


def _reason(
    row: Mapping[str, Any],
    verdict: Verdict,
    check_state: str,
    ejected: bool,
    queue_enabled: bool | None,
    *,
    tier: ReviewTier = "high",
) -> str:
    """Why the head may not enter the queue, or ``ready``.

    A Trivial ``tier`` head needs no recorded review (``review_satisfied``).

    The keeper enqueues only a PR that has never been in the merge queue (``ejected``
    otherwise; rules core P4): whether a test failed is the owner's diagnosis, and every
    later enqueue, including the one P4 allows after a failure with no failing test node,
    is the owner's, with the recovery evidence recorded on the PR first.
    """
    if queue_enabled is not True:
        return "no-merge-queue" if queue_enabled is False else "queue-unknown"
    if not isinstance(row.get("headRefOid"), str) or not SHA.fullmatch(row["headRefOid"]):
        return "head-unknown"
    if row.get("isDraft") is not False:
        return "draft" if row.get("isDraft") is True else "draft-unknown"
    hold = _hold(row)
    if hold is not False:
        return "hold" if hold else "hold-unknown"
    if not review_satisfied(tier, verdict.state):
        return "needs-CF" if verdict.state in MISSING_CF_STATES else f"CF-{verdict.state.lower()}"
    if check_state != "ok":
        return check_state
    if row.get("mergeStateStatus") in {"DIRTY", "UNKNOWN"} or not isinstance(row.get("mergeStateStatus"), str):
        return "merge-state-unknown" if row.get("mergeStateStatus") != "DIRTY" else "merge-conflict"
    if ejected:
        return "ejected"
    return "ready"


def _gate_hold(gh: GitHub, number: int, head: str, previous: Mapping[str, Any]) -> str | None:
    """Retain the published-text safeguard after a squash-text revocation."""
    if f"{number}:{head}" in previous.get("squash_revoked", {}) and gh.squash_blocked(number, head) is not False:
        return "squash-text-blocked"
    return None


def _min_interval(environ: Mapping[str, str]) -> int:
    """Seconds an ``--apply`` run must wait after the last one (0 = every timer tick)."""
    seconds = 0
    raw = environ.get(MIN_INTERVAL_ENV, "").strip()
    if raw:
        try:
            seconds = max(0, int(raw))
        except ValueError:
            seconds = SLOW_INTERVAL_SECONDS
    flag = environ.get(SLOW_FLAG_ENV, "").strip()
    if flag and Path(flag).exists():
        seconds = max(seconds, SLOW_INTERVAL_SECONDS)
    return seconds


def _throttled(state_path: Path, seconds: int, now: datetime | None = None) -> bool:
    """True when the last recorded run is younger than ``seconds`` (minus timer slack)."""
    if seconds <= 0:
        return False
    try:
        observed = datetime.fromisoformat(json_depth.loads(state_path.read_text(), max_depth=512)["observed"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    if observed.tzinfo is None:
        return False
    elapsed = ((now or datetime.now(UTC)) - observed).total_seconds()
    return 0 <= elapsed < seconds - INTERVAL_SLACK_SECONDS


def _valid_outbox_entry(entry: object) -> bool:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("key"), str)
        and bool(entry["key"].strip())
        and isinstance(entry.get("kind"), str)
        and bool(entry["kind"].strip())
        and isinstance(entry.get("body"), str)
        and bool(entry["body"].strip())
    )


def _load(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"queued": {}}
    try:
        data = json_depth.loads(path.read_text(), max_depth=512)
    except (OSError, ValueError) as exc:
        raise KeeperError("keeper state unreadable") from exc
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("queued"), dict)
        or not isinstance(data.get("drops", {}), dict)
        or not isinstance(data.get("approved", {}), dict)
        or not isinstance(data.get("undiagnosed", {}), dict)
        or not isinstance(data.get("squash_revoked", {}), dict)
        or not isinstance(data.get("pending_comments", {}), dict)
        or not isinstance(data.get("defect_reports", {}), dict)
        or not isinstance(data.get("tracked", {}), dict)
        or not all(
            isinstance(k, str) and parse_ascii_positive_int(k) is not None and isinstance(v, dict)
            for k, v in data.get("tracked", {}).items()
        )
        or not isinstance(data.get("pending_closeout", {}), dict)
        or not all(
            isinstance(k, str) and parse_ascii_positive_int(k) is not None and isinstance(v, dict)
            for k, v in data.get("pending_closeout", {}).items()
        )
        or not isinstance(data.get("hold_alerts", {}), dict)
        or not all(
            isinstance(k, str) and isinstance(v, str)
            for k, v in data.get("hold_alerts", {}).items()
        )
        or not isinstance(data.get("base_ci_alerts", {}), dict)
        or not all(isinstance(data.get(name, {}), dict) for name in ("slow", "ci_results", "priority_read"))
        or not all(isinstance(v, str) for name in ("slow", "ci_results", "priority_read") for v in (*data.get(name, {}).values(), data.get("slow_turn_at", "")))
        or not all(re.fullmatch(r"[1-9][0-9]*:[0-9a-f]{40}", item) for item in data.get("ci_results", {}))
        or not isinstance(data.get("report_heads", {}), dict)
        or not all(
            isinstance(k, str) and parse_ascii_positive_int(k) is not None and isinstance(v, str) and SHA.fullmatch(v)
            for k, v in data.get("report_heads", {}).items()
        )
        or not isinstance(data.get("repaired_reenqueues", {}), dict)
        or not all(
            isinstance(k, str) and parse_ascii_positive_int(k) is not None and isinstance(v, dict)
            for k, v in data.get("repaired_reenqueues", {}).items()
        )
        or not all(isinstance(data.get(name, {}), dict) for name in REQUEUE_STATE)
        or not isinstance(data.get("cto_outbox", []), list)
        or not all(_valid_outbox_entry(entry) for entry in data.get("cto_outbox", []))
    ):
        raise KeeperError("keeper state malformed")
    # Records of the deleted recovery-evidence and grant ceremony (#11648). They
    # carried that ceremony's "spent" reasons, so loading them would hold heads
    # nothing can clear. ``keeper_requeues`` recorded the retired one keeper re-enqueue per
    # head, and ``flake_issue_updates`` paced the retired flaky-test issue comments.
    # Preserve legacy queue history without claiming a diagnosed exit or a delivered alert.
    drops = data.get("drops")
    for key, count in drops.items() if isinstance(drops, dict) else ():
        if isinstance(key, str) and type(count) is int and count > 0:
            if (
                key.partition(":")[0] in data["queued"]
                or key in data.get("ejections", {})
                or key in data.get("undiagnosed", {})
            ):
                continue  # Existing observations retain history and must still report a real exit.
            data.setdefault("ejection_alerts", {}).setdefault(key, data.get("observed", ""))
    for name in (
        "requeued", "shared_pass", "shared_requeues", "keeper_requeues", "flake_issue_updates", "last_removal", "drops",
    ):
        data.pop(name, None)
    return data


def _save(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, sort_keys=True))
    os.replace(temp, path)


def _save_report_delta(
    state_path: Path,
    *,
    lock_path: Path | None,
    held_lock: TextIO | None,
    hold_alerts: Mapping[str, str],
    cto_outbox: Sequence[Mapping[str, Any]],
    report_heads: Mapping[str, tuple[str | None, str]],
) -> None:
    """Serialize report-mode alert/head-observation writes against apply ticks via lock + CAS merge.

    Head observations advance only when the on-disk predecessor still matches what this report
    read before acquiring the lock; closed-PR pruning is left exclusively to serialized apply ticks.
    """
    with contextlib.ExitStack() as stack:
        # Reopening the CLI's lock here would wait on our own report.
        if held_lock is None:
            effective_lock = lock_path or state_path.with_suffix(".lock")
            effective_lock.parent.mkdir(parents=True, exist_ok=True)
            lock = stack.enter_context(effective_lock.open("a+"))
            fcntl.flock(lock, fcntl.LOCK_EX)
        latest = _load(state_path)
        if hold_alerts:
            sent = latest.setdefault("hold_alerts", {})
            for alert_key, stamp in hold_alerts.items():
                sent.setdefault(alert_key, stamp)
        if cto_outbox:
            outbox = latest.setdefault("cto_outbox", [])
            existing_keys = {entry["key"] for entry in outbox}
            for entry in cto_outbox:
                entry_key = entry.get("key")
                if isinstance(entry_key, str) and entry_key not in existing_keys:
                    outbox.append(dict(entry))
                    existing_keys.add(entry_key)
        if report_heads:
            heads = latest.setdefault("report_heads", {})
            for pr_num, (expected_prior, new_sha) in report_heads.items():
                if heads.get(pr_num) == expected_prior:
                    heads[pr_num] = new_sha
        _save(state_path, latest)


def _ever_approved(comments: list[dict[str, Any]], login: str) -> bool:
    heads = set()
    for row in comments:
        body = row.get("body")
        marker = parse_marker(body) if isinstance(body, str) else None
        if marker:
            heads.add(marker["sha"])
    return any(lookup_verdict(comments, head, login).state == "APPROVED" for head in heads)


def _recorded_approval_for_head(
    comments: list[dict[str, Any]], head: str, login: str, *, low_tier: bool | None = None,
) -> bool:
    """Find a recorder-approved head even when a later marker changed the verdict.

    One Ukrainian seat's approval counts, so a queued head whose other seat is
    missing is still revoked when later evidence makes its verdict unknown (#12020).
    """
    return any(
        isinstance(row, dict)
        and isinstance(row.get("body"), str)
        and (marker := parse_marker(row["body"])) is not None
        and marker["sha"] == head
        and lookup_verdict([row], head, login, low_tier=low_tier).state in {"APPROVED", NEEDS_SEAT}
        for row in comments
    )


def _prior_approved_heads(comments: Sequence[Mapping[str, Any]], head: str, login: str) -> list[str]:
    """Newest-first distinct prior heads with a trusted unedited recorded ``APPROVED`` marker."""
    priors: list[str] = []
    for row in reversed(comments):
        if not isinstance(row, Mapping):
            continue
        if (
            _author_login(row) != login
            or _field(row, "author_association", "authorAssociation") not in TRUSTED_ASSOCIATIONS
            or _edited(row)
        ):
            continue
        body = row.get("body")
        if not isinstance(body, str):
            continue
        marker = parse_marker(body)
        if marker and marker["sha"] != head and marker["verdict"] == "APPROVED" and marker["sha"] not in priors:
            priors.append(marker["sha"])
    return priors


def _unreviewed_move_source(
    comments: Sequence[Mapping[str, Any]],
    head: str,
    login: str,
    *,
    previous_approved: object,
    tracked_head: object,
    previous_observed: object = None,
) -> str | None:
    """Return the prior head SHA when a previously approved/tracked/observed PR moved to ``head``."""
    if isinstance(previous_approved, str) and SHA.fullmatch(previous_approved) and previous_approved != head:
        return previous_approved
    if isinstance(tracked_head, str) and SHA.fullmatch(tracked_head) and tracked_head != head:
        return tracked_head
    if isinstance(previous_observed, str) and SHA.fullmatch(previous_observed) and previous_observed != head:
        return previous_observed
    priors = _prior_approved_heads(comments, head, login)
    return priors[0] if priors else None


def _ejected_predecessor_heads(previous: Mapping[str, Any], number: int, head: str) -> set[str]:
    """Return confirmed ejected predecessor SHAs (distinct from ``head``) recorded for PR ``number``."""
    prefix = f"{number}:"
    found: set[str] = set()
    raw_ejections = previous.get("ejections")
    if isinstance(raw_ejections, Mapping):
        for item in raw_ejections:
            if isinstance(item, str) and item.startswith(prefix):
                prior = item.split(":", 1)[1]
                if prior != head and SHA.fullmatch(prior):
                    found.add(prior)
    return found


def _comment_repair_verified_digests(comments: Sequence[Mapping[str, Any]], head: str, login: str) -> set[str]:
    """Return ``REPAIR_VERIFIED`` SHA-256 digests from trusted unedited exact-head ``APPROVED`` comments."""
    from lu_machinery.review.repair_round import REPAIR_VERIFIED
    from lu_machinery.review.verdict_parser import _structured_explanation

    digests: set[str] = set()
    for row in reversed(comments):
        if not isinstance(row, Mapping):
            continue
        if (
            _author_login(row) != login
            or _field(row, "author_association", "authorAssociation") not in TRUSTED_ASSOCIATIONS
            or _edited(row)
        ):
            continue
        body = row.get("body")
        if not isinstance(body, str):
            continue
        marker = parse_marker(body)
        if not marker or marker["sha"] != head or marker["verdict"] != "APPROVED":
            continue
        _, opened, rest = body.partition(REPLY_OPENER)
        if not opened:
            continue
        reply = rest.partition("\n</details>")[0]
        explanation = _structured_explanation(reply)
        for match in REPAIR_VERIFIED.findall(reply if explanation is None else explanation):
            if isinstance(match, str):
                digests.add(match.lower())
    return digests


def _prove_repair_delta_digest(
    repo_root: Path,
    *,
    number: int,
    approved: str,
    head: str,
    expected_digests: Collection[str],
) -> bool:
    """Verify ``sha256(git diff --binary --full-index <approved> <head>)`` matches ``expected_digests``.

    Checks local Git objects first; when missing locally, fetches PR head and ``approved`` into an
    isolated throwaway object store without mutating ``repo_root``.
    """
    from lu_machinery.review import record_cf_verdict

    if not expected_digests or not SHA.fullmatch(approved) or not SHA.fullmatch(head):
        return False
    local_env = _local_git_env()
    try:
        local_diff = subprocess.run(
            [
                "git",
                "-C",
                str(repo_root),
                "--no-replace-objects",
                "diff",
                "--binary",
                "--full-index",
                "--no-renames",
                "--no-ext-diff",
                "--no-textconv",
                approved,
                head,
            ],
            env=local_env,
            capture_output=True,
            check=False,
            timeout=30,
        )
        if local_diff.returncode == 0:
            return hashlib.sha256(local_diff.stdout).hexdigest() in expected_digests
        remote_url = _safe_remote_origin(repo_root)
        if not remote_url:
            return False
        with record_cf_verdict.isolated_object_store(repo_root) as env:
            iso_env = {**env, "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1"}
            if not _fetch_isolated_pr_refs(remote_url, iso_env, number=number, approved=approved):
                return False
            iso_diff = subprocess.run(
                [
                    "git",
                    "--no-replace-objects",
                    "diff",
                    "--binary",
                    "--full-index",
                    "--no-renames",
                    "--no-ext-diff",
                    "--no-textconv",
                    approved,
                    head,
                ],
                env=iso_env,
                capture_output=True,
                check=False,
                timeout=30,
            )
            if iso_diff.returncode != 0:
                return False
            return hashlib.sha256(iso_diff.stdout).hexdigest() in expected_digests
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def _prove_clean_base_merge(
    repo_root: Path,
    *,
    number: int,
    base_name: str,
    approved: str,
    head: str,
    base_tip: str,
) -> bool:
    """Prove ``head`` is a clean base merge of ``approved`` and ``base_tip``.

    First checks local Git objects in ``repo_root``; when objects are missing locally, fetches
    the base ref and PR head ref into an isolated throwaway bare object store without mutating
    ``repo_root``, then runs ``clean_base_merge_descent`` checks directly inside that isolated store.
    """
    from lu_machinery.review import record_cf_verdict

    if not SHA.fullmatch(approved) or not SHA.fullmatch(head) or not SHA.fullmatch(base_tip):
        return False
    if record_cf_verdict.clean_base_merge_descent(
        repo_root, approved=approved, head=head, base_tip=base_tip,
    ):
        return True
    try:
        remote_url = _safe_remote_origin(repo_root)
        if not remote_url or not _safe_git_branch(base_name):
            return False
        with record_cf_verdict.isolated_object_store(repo_root) as env:
            iso_env = {**env, "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1"}
            if not _fetch_isolated_pr_refs(remote_url, iso_env, number=number, base_name=base_name, approved=approved):
                return False
            parents_proc = subprocess.run(
                ["git", "--no-replace-objects", "rev-list", "--parents", "-n", "1", head],
                env=iso_env,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            if parents_proc.returncode != 0:
                return False
            parts = parents_proc.stdout.strip().split()
            if len(parts) != 3 or parts[0] != head or parts[1] != approved or not SHA.fullmatch(parts[2]):
                return False
            second_parent = parts[2]
            ancestry = subprocess.run(
                ["git", "--no-replace-objects", "merge-base", "--is-ancestor", second_parent, base_tip],
                env=iso_env,
                capture_output=True,
                check=False,
                timeout=30,
            )
            if ancestry.returncode != 0:
                return False
            merge = subprocess.run(
                [
                    "git",
                    "--no-replace-objects",
                    "merge-tree",
                    "--write-tree",
                    "--name-only",
                    "-z",
                    "--no-messages",
                    approved,
                    second_parent,
                ],
                env=iso_env,
                capture_output=True,
                check=False,
                timeout=30,
            )
            if merge.returncode != 0:
                return False
            fields = merge.stdout.decode("utf-8").split("\0")
            if len(fields) != 2 or fields[1] != "" or not SHA.fullmatch(fields[0]):
                return False
            diff = subprocess.run(
                [
                    "git",
                    "--no-replace-objects",
                    "show",
                    "--remerge-diff",
                    "--format=",
                    "--name-only",
                    "-z",
                    "--no-renames",
                    "--no-ext-diff",
                    "--no-textconv",
                    head,
                    "--",
                ],
                env=iso_env,
                capture_output=True,
                check=True,
                timeout=30,
            )
            return not (set(diff.stdout.decode("utf-8").split("\0")) - {""})
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError):
        return False


def _default_repair_proof(
    gh: GitHub,
    *,
    canonical_repo: str,
    number: int,
    head: str,
    base_name: str | None,
    head_branch: str | None,
    comments: Sequence[Mapping[str, Any]],
    verdict_login: str,
    repair_receipt_root: Path | None,
    ejected_heads: Collection[str],
) -> str | None:
    """Return ``'repair-verified'`` or ``'clean-base-merge'`` bound to an ejected predecessor head, else None."""
    from lu_machinery.review import repair_round

    ejected_set = {sha for sha in ejected_heads if isinstance(sha, str) and SHA.fullmatch(sha) and sha != head}
    if not ejected_set:
        return None
    if repair_receipt_root is not None and repair_receipt_root.is_dir():
        try:
            receipt = repair_round.receipt_at(
                repair_receipt_root,
                repository=canonical_repo,
                number=number,
                branch=head_branch or "",
                head=head,
            )
        except repair_round.RepairRefused:
            receipt = None
        if (
            isinstance(receipt, Mapping)
            and receipt.get("state") == "consumed"
            and receipt.get("candidate_head") == head
            and receipt.get("pr") == number
            and (receipt_repo := ascii_repo_slug(receipt.get("repository"), strip=False)) is not None
            and same_repository(receipt_repo, canonical_repo)
            and _str_in(receipt.get("approved_head"), ejected_set)
        ):
            return "repair-verified"
    priors = _prior_approved_heads(comments, head, verdict_login)
    ejected_priors = [prior for prior in priors if prior in ejected_set]
    digests = _comment_repair_verified_digests(comments, head, verdict_login)
    if ejected_priors and digests:
        for prior in ejected_priors:
            if _prove_repair_delta_digest(
                gh.root,
                number=number,
                approved=prior,
                head=head,
                expected_digests=digests,
            ):
                return "repair-verified"
    if ejected_priors and isinstance(base_name, str) and base_name:
        try:
            base_tip = gh.branch_head(base_name)
        except KeeperError:
            return None
        for prior in ejected_priors:
            if _prove_clean_base_merge(
                gh.root,
                number=number,
                base_name=base_name,
                approved=prior,
                head=head,
                base_tip=base_tip,
            ):
                return "clean-base-merge"
    return None


def _cf_unknown_detail(cause: str, verdict: Verdict) -> str:
    """Name the typed reason and comment behind a CF-unknown hold or revocation (#11127)."""
    if not cause.startswith("CF-unknown") or verdict.state != "unknown":
        return ""
    return verdict_detail(verdict.reason, verdict.comment_id)


def _revoke_reason(
    row: Mapping[str, Any],
    verdict: Verdict,
    checks: str,
    approved_before: bool,
    verdict_lookup_ok: bool,
    *,
    queued: bool,
    tier: ReviewTier = "high",
) -> str | None:
    """Fresh, positive blockers that may remove a queued or armed PR.

    A queued head with no cross-family approval at that head is removed, unless its
    ``tier`` is Trivial, which needs none; a queued Trivial head whose verdict is
    unreadable is removed.
    """
    if row.get("isDraft") is True:
        return "draft"
    if _hold(row) is True:
        return "hold"
    if checks.startswith("CI-red-"):
        return checks
    if verdict.state in {"CHANGES_REQUESTED", "BLOCKED"}:
        return f"CF-{verdict.state.lower()}"
    if verdict_lookup_ok and verdict.state == "unknown" and approved_before:
        return "CF-unknown-after-approval"
    if queued and verdict_lookup_ok and verdict.state == "unknown" and tier == "trivial":
        # No review status backs a Trivial head in the queue gate, so unreadable evidence removes it here.
        return "CF-unknown"
    if queued and verdict_lookup_ok and verdict.state in MISSING_CF_STATES and not review_satisfied(tier, verdict.state):
        return "needs-CF"
    return None


def _flush_pending_comments(
    gh: GitHub,
    number: int,
    comments: list[dict[str, Any]],
    login: str,
    previous: dict[str, Any],
    *,
    comment_safe: bool,
) -> None:
    """Post an owed removal note, including after the pull request has left the queue."""
    pending = previous.get("pending_comments")
    if not isinstance(pending, dict) or not pending or not comment_safe:
        return
    prefix = f"{number}:"
    for key, reason in list(pending.items()):
        if not isinstance(key, str) or not key.startswith(prefix):
            continue
        head = key.split(":", 1)[1]
        if not isinstance(reason, str) or not SHA.fullmatch(head):
            pending.pop(key, None)
            continue
        _comment_once(gh, number, head, reason, comments, login)
        pending.pop(key, None)
    if not pending:
        previous.pop("pending_comments", None)


def _comment_once(
    gh: GitHub, number: int, head: str, reason: str, comments: list[dict[str, Any]], login: str, detail: str = ""
) -> None:
    """Post a hold reason or prior removal diagnosis once; ``detail`` is already display-safe."""
    marker = MARKER.format(head=marker_value(head), reason=marker_value(reason))
    if any(marker in str(row.get("body", "")) and _author_login(row, rest_only=True) == login for row in comments):
        return
    shown = display_text(reason, DISPLAY_REASON_LIMIT)
    message = {
        "queue-drop": "was previously removed from the queue",
        EXIT_UNKNOWN: "left the merge queue, cause unknown",
    }.get(reason, f"was not queued because {shown}")
    gh.comment(number, f"Merge queue keeper: #{number} {message}.{detail}\n\n{marker}")
    comments.append({"body": marker, "user": {"login": login}})


def _run_ids(runs: Sequence[int]) -> str:
    return ", ".join(map(str, runs)) or "unknown"


def _queue_cto_alert(previous: dict[str, Any], number: int, head: str, runs: Sequence[int]) -> None:
    """Freeze one CTO inbox request for a queue exit of ``head`` in the keeper state.

    Without a failed merge_group run the cause is unknown, and the request says so instead of
    naming an ejection.

    ``_deliver_alerts`` sends it after the queue pass through the ownership alert's
    ``pr_ownership.deliver``. The key is minted only here, from the PR and head, so a
    retry is the same request and is never a second alert.
    """
    if not runs:
        _queue_cto_report(
            previous, EXIT_UNKNOWN, f"merge-queue-keeper:{EXIT_UNKNOWN}:{number}:{head}",
            f"Merge queue keeper: #{number} head {head[:12]} left the merge queue, cause unknown.{EXIT_UNKNOWN_NOTE}",
        )
        return
    key = f"merge-queue-keeper:ejected:{number}:{head}"
    body = (
        f"Merge queue keeper: #{number} head {head[:12]} left the merge queue without merging "
        f"(merge_group runs found: {_run_ids(runs)}; a run still finishing may be missing), so the keeper "
        "holds it out of the queue (rules core P4). A failing test is fixed, or the test is deleted with "
        "the reason in the commit and a note on its issue, and the owner enqueues the fixed head. A failure with no "
        "failing test node is re-enqueued once by the owner, with the recovery evidence on the PR first."
    )
    _queue_cto_report(previous, "queue-ejection", key, body)


def _queue_cto_report(previous: dict[str, Any], kind: str, key: str, body: str) -> None:
    """Freeze one CTO inbox request; ``key`` is its idempotency key, so a retry is never a second report."""
    outbox = previous.setdefault("cto_outbox", [])
    if all(entry.get("key") != key for entry in outbox):
        outbox.append({"kind": kind, "key": key, "body": body})


def _canonical_slug(repository: str) -> str:
    normalized = normalize_repository(repository)
    if normalized != "unknown":
        return normalized.split("/", 1)[1]
    return repository.strip().casefold() if isinstance(repository, str) and repository.isascii() else "unknown"


def _classifier_repository(repository: str) -> str | None:
    """Repository identifier for fleet-scoped classifiers: only ``github.com`` slugs resolve."""
    normalized = normalize_repository(repository)
    host, sep, slug = normalized.partition("/")
    if host != "github.com" or not sep or not slug:
        return None
    return slug


def _queue_hold_alert(
    previous: dict[str, Any],
    *,
    repo: str,
    number: int,
    kind: str,
    old_head: str,
    current_head: str,
    reason: str,
    run_ids: Sequence[int],
    observed: str,
    dedup_reason: str | None = None,
    in_custody: bool = True,
) -> bool:
    """Freeze one deduplicated CTO inbox alert for a held or unreviewed-moved PR with SHAs and run IDs."""
    key_reason = dedup_reason if dedup_reason is not None else reason
    alert_key = f"merge-queue-keeper:{kind}:{repo}:{number}:{old_head}:{current_head}:{marker_value(key_reason)}"
    sent = previous.setdefault("hold_alerts", {})
    if alert_key in sent:
        return False
    if in_custody:
        body = (
            f"Merge queue keeper: {repo}#{number} held ({display_text(reason, DISPLAY_REASON_LIMIT)}). "
            f"old_sha={old_head} current_sha={current_head} run_ids={_run_ids(run_ids)}. "
            "Keeper repair custody stays held until a claude-cto successor accepts ownership."
        )
    else:
        body = (
            f"Merge queue keeper: {repo}#{number} alert ({display_text(reason, DISPLAY_REASON_LIMIT)}). "
            f"old_sha={old_head} current_sha={current_head} run_ids={_run_ids(run_ids)}. "
            "No keeper repair custody is held; inspect and dispatch as needed."
        )
    _queue_cto_report(previous, kind, alert_key, body)
    sent[alert_key] = observed
    return True


def _queue_base_ci_red_alert(
    previous: dict[str, Any],
    *,
    repo: str,
    base: str,
    base_sha: str,
    run_ids: Sequence[int],
    observed: str,
) -> bool:
    """Freeze one deduplicated CTO alert when the latest completed CI run on ``base`` head is red."""
    alert_key = f"merge-queue-keeper:base-ci-red:{repo}:{base}:{base_sha}"
    sent = previous.setdefault("base_ci_alerts", {})
    if alert_key in sent:
        return False
    body = (
        f"Merge queue keeper: direct landing paused for {repo} base={base} head={base_sha}: "
        f"latest completed base CI run is red (run_ids={_run_ids(run_ids)}). "
        "No PR will direct-land until base CI recovers."
    )
    _queue_cto_report(previous, "base-ci-red", alert_key, body)
    sent[alert_key] = observed
    return True


def _default_closeout(number: int, repo: str, root: Path) -> tuple[str, str]:
    """Run ``merge_closeout`` only after confirming MERGED and worktree settlement."""
    from lu_machinery.orchestration import merge_closeout

    try:
        dry = merge_closeout.run_merge_closeout(root, number, repo=repo, apply=False)
    except merge_closeout.MergeCloseoutError as exc:
        return "not_merged", str(exc)
    if dry.pr.state != "MERGED":
        return "not_merged", f"state={dry.pr.state}"
    if dry.matched_worktrees:
        return "awaiting_worktree", f"worktrees={len(dry.matched_worktrees)}"
    try:
        applied = merge_closeout.run_merge_closeout(root, number, repo=repo, apply=True)
    except merge_closeout.MergeCloseoutError as exc:
        return "failed", str(exc)
    if applied.ok:
        return "closed_out", ""
    return "failed", "; ".join(applied.errors) or "closeout residual"


def _repair_reason(raw: str) -> str:
    """Single printable line safe for ``pr_ownership.record_keeper_repair``."""
    cleaned = display_text(raw, DISPLAY_REASON_LIMIT)
    cleaned = "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in cleaned)
    return " ".join(cleaned.split()) or "unknown"


def _reconcile_closed_tracked(
    gh: GitHub,
    previous: dict[str, Any],
    open_numbers: set[str],
    *,
    canonical_repo: str,
    observed: str,
    ownership_path: Path | None,
    closeout_runner: Callable[[int, str, Path], tuple[str, str]],
) -> tuple[list[str], bool]:
    """Reconcile tracked PRs that left the open list so fast merges and restarts still reach closeout."""
    lines: list[str] = []
    failed = False
    raw_tracked = previous.get("tracked")
    tracked: dict[str, Any] = raw_tracked if isinstance(raw_tracked, dict) else {}
    raw_pending = previous.get("pending_closeout")
    pending: dict[str, Any] = raw_pending if isinstance(raw_pending, dict) else {}
    custody_map: dict[int, dict[str, Any]] = {}
    if ownership_path is not None:
        try:
            custody_map = pr_ownership.keeper_custodies_for_repo(ownership_path, canonical_repo)
        except (pr_ownership.OwnershipError, OSError) as exc:
            failed = True
            lines.append(
                f"pr ownership reconciliation FAILED: custody-unknown ({display_text(str(exc), DISPLAY_REASON_LIMIT)})"
            )
    candidates: dict[str, dict[str, Any]] = {}
    for key, entry in tracked.items():
        if not isinstance(key, str) or parse_ascii_positive_int(key) is None:
            continue
        if key not in open_numbers or (isinstance(entry, dict) and entry.get("status") == "merge-sent"):
            candidates[key] = dict(entry) if isinstance(entry, dict) else {"number": int(key)}
    for key, entry in pending.items():
        if not isinstance(key, str) or parse_ascii_positive_int(key) is None:
            continue
        if key not in open_numbers:
            candidates.setdefault(key, dict(entry) if isinstance(entry, dict) else {"number": int(key)})
    for number, handoff in custody_map.items():
        key = str(number)
        if key not in open_numbers:
            candidates.setdefault(key, {"number": number, "head": handoff.get("head"), "base": handoff.get("base")})
    if not candidates:
        return lines, failed
    for key in sorted(candidates, key=int):
        number = int(key)
        entry = candidates[key]
        raw_head = entry.get("head")
        head: str = raw_head if isinstance(raw_head, str) else "unknown"
        try:
            current = gh.current(number)
        except KeeperError as exc:
            failed = True
            previous.setdefault("pending_closeout", {})[key] = {**entry, "status": "lookup_failed", "updated_at": observed}
            lines.append(f"#{number} reconciled: lookup failed ({display_text(str(exc), DISPLAY_REASON_LIMIT)})")
            continue
        state = current.get("state")
        if state == "OPEN":
            if key in pending:
                previous["pending_closeout"].pop(key, None)
            continue
        if state == "CLOSED":
            if isinstance(previous.get("tracked"), dict):
                previous["tracked"].pop(key, None)
            if isinstance(previous.get("pending_closeout"), dict):
                previous["pending_closeout"].pop(key, None)
            if ownership_path is not None:
                try:
                    pr_ownership.release_closed_keeper_custody(
                        ownership_path, repo=canonical_repo, number=number, how="closed without merge",
                    )
                except (pr_ownership.OwnershipError, OSError) as exc:
                    failed = True
                    lines.append(f"#{number} FAILED: custody-unknown ({display_text(str(exc), DISPLAY_REASON_LIMIT)})")
            _queue_hold_alert(
                previous,
                repo=canonical_repo,
                number=number,
                kind="closed-unmerged",
                old_head=head,
                current_head=str(current.get("headRefOid") or head),
                reason="closed-without-merge",
                run_ids=(),
                observed=observed,
            )
            lines.append(f"#{number} reconciled: closed without merge")
            continue
        if state != "MERGED":
            failed = True
            previous.setdefault("pending_closeout", {})[key] = {**entry, "status": "state_unknown", "updated_at": observed}
            lines.append(f"#{number} reconciled: state unknown ({display_text(str(state), DISPLAY_REASON_LIMIT)})")
            continue
        status, detail = closeout_runner(number, canonical_repo, gh.root)
        if status == "closed_out":
            if isinstance(previous.get("tracked"), dict):
                previous["tracked"].pop(key, None)
            if isinstance(previous.get("pending_closeout"), dict):
                previous["pending_closeout"].pop(key, None)
            if ownership_path is not None:
                try:
                    pr_ownership.release_closed_keeper_custody(
                        ownership_path, repo=canonical_repo, number=number, how="merged and closed out",
                    )
                except (pr_ownership.OwnershipError, OSError) as exc:
                    failed = True
                    lines.append(f"#{number} FAILED: custody-unknown ({display_text(str(exc), DISPLAY_REASON_LIMIT)})")
            lines.append(f"#{number} reconciled: merged and closed out")
        elif status == "awaiting_worktree":
            previous.setdefault("pending_closeout", {})[key] = {
                **entry, "status": "awaiting_worktree", "updated_at": observed,
            }
            if isinstance(previous.get("tracked"), dict):
                previous["tracked"].pop(key, None)
            lines.append(f"#{number} reconciled: merged, awaiting worktree settlement")
        else:
            failed = True
            previous.setdefault("pending_closeout", {})[key] = {
                **entry, "status": "closeout_failed", "detail": detail, "updated_at": observed,
            }
            _queue_hold_alert(
                previous,
                repo=canonical_repo,
                number=number,
                kind="closeout-failed",
                old_head=head,
                current_head=str(current.get("headRefOid") or head),
                reason=f"closeout-{status}:{detail}" if detail else f"closeout-{status}",
                run_ids=(),
                observed=observed,
            )
            lines.append(f"#{number} reconciled: closeout failed ({display_text(detail or status, DISPLAY_REASON_LIMIT)})")
    return lines, failed


def _ever_queued(gh: GitHub, number: int) -> bool:
    """Whether the PR's timeline shows any queue stay, by anyone, at any head.

    GitHub binds no queue stay to a PR head (a merge_group ref names the base commit), so
    the keeper makes no per-head judgement: a PR that was ever queued is the owner's to
    re-enqueue. An unreadable timeline raises.
    """
    return any(
        isinstance(item, dict) and item.get("event") in {"added_to_merge_queue", "removed_from_merge_queue"}
        for item in gh.timeline(number)
    )


def _alert_service() -> Any:
    from lu_machinery.fleet_comms.authority import AuthorityService

    return AuthorityService(root=None)


def _deliver_alerts(state_path: Path, service_factory: Callable[[], Any] = _alert_service) -> list[str]:
    """Send the keeper's frozen CTO inbox requests; an undelivered one stays for the next run."""
    state = _load(state_path)
    outbox = state.get("cto_outbox")
    if not outbox:
        return []
    try:
        with service_factory() as service:
            errors = pr_ownership.deliver(outbox, service)
    except Exception as exc:  # the inbox being down never hides the queue pass
        errors = [f"CTO inbox unavailable: {type(exc).__name__}"]
    if not outbox:
        state.pop("cto_outbox")
    _save(state_path, state)
    return [f"CTO alert delivery FAILED: {error}" for error in errors]


def _failed_runs_path(state_path: Path) -> Path:
    return state_path.with_suffix(".failed-runs.json")


def _begin_run(state_path: Path, repository: str) -> None:
    """Count this run as failed until ``_end_run`` clears it, so a killed run counts itself (#3379).

    When the ``FAILED_RUNS`` runs before this one all failed or were killed, the CTO is told once.
    """
    path = _failed_runs_path(state_path)
    try:
        record = _load(path)
    except KeeperError:
        record = {"queued": {}}
    count = record["failed_runs"] if type(record.get("failed_runs")) is int else 0
    since = record.setdefault("since", datetime.now(UTC).isoformat(timespec="seconds"))
    if count == FAILED_RUNS:
        slug = _canonical_slug(repository)
        _queue_cto_report(record, "keeper-runs-failed", f"merge-queue-keeper:runs-failed:{slug}:{since}", (
            f"Merge queue keeper for {slug}: {count} runs in a row failed or were killed since {since}. Until a run ends"
            " well, no approved pull request of this repository may enter the queue by itself. Read the unit's journal."
        ))
    record["failed_runs"] = count + 1
    _save(path, record)
    for line in _deliver_alerts(path, _alert_service):
        print(line)


def _end_run(state_path: Path, code: int) -> int:
    """The run's exit ``code``; a run that ended well clears the count, but no message still to be sent."""
    if code == 0:
        path = _failed_runs_path(state_path)
        unsent = _load(path).get("cto_outbox")
        if unsent:
            _save(path, {"queued": {}, "cto_outbox": unsent})
        else:
            path.unlink(missing_ok=True)
    return code


_SETUP_LINE_MARKERS = ("E: Failed to fetch", "HTTP 503", "503 Service Unavailable")
_LOG_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\S+Z\s+")
_GENERIC_RUNNER_ERROR = "Process completed with exit code"


def _failed_test_nodes(log: str) -> list[str]:
    """Relative source identifiers of pytest ``FAILED`` or ``ERROR`` nodes. Never log values."""
    tests: list[str] = []
    for match in re.finditer(r"\b(?:FAILED|ERROR)\s+(tests/[^\r\n]+?)(?:\s+-\s|\r?$)", log, re.M):
        # Pytest parameter IDs can contain arbitrary private runtime data.
        # Project only the source path and Python identifiers; decline any
        # unrecognized text instead of forwarding it into a public comment.
        identifier = match[1].partition("[")[0]
        if re.fullmatch(
            r"tests/(?:[A-Za-z_][A-Za-z0-9_]*/)*[A-Za-z_][A-Za-z0-9_]*\.py"
            r"(?:::[A-Za-z_][A-Za-z0-9_]*)+",
            identifier,
        ) and identifier not in tests:
            tests.append(identifier)
    return tests


def _log_message(line: str) -> str:
    """Drop a ``gh run view --log`` job, step and timestamp prefix when it is present."""
    text = line.strip()
    if text.count("\t") >= 2:
        text = text.split("\t", 2)[2].strip()
    return _LOG_STAMP.sub("", text, count=1).strip()


def _first_setup_error_line(log: str) -> str | None:
    """First setup-error line in a log already in memory.

    ``Process completed with exit code`` is the runner's own exit line, not a
    setup error, so a log that contains only that line returns ``None``. A
    marker matches only an apt ``E:`` line, so a pytest assertion that quotes
    a status code is not labeled a setup error.
    """
    if not log:
        return None
    for raw in log.splitlines():
        message = _log_message(raw)
        if not message:
            continue
        if "##[error]" in message:
            message = message.split("##[error]", 1)[1].strip()
            if not message or message.startswith(_GENERIC_RUNNER_ERROR):
                continue
            return message[:DISPLAY_REASON_LIMIT]
        if message.startswith("E:") and any(marker in message for marker in _SETUP_LINE_MARKERS):
            return message[:DISPLAY_REASON_LIMIT]
    return None


def _annotation_setup_error(job: Mapping[str, Any]) -> str | None:
    """First annotation message already on ``job``. This does not fetch annotations."""
    raw = job.get("annotations")
    if isinstance(raw, str):
        items: list[object] = [raw]
    elif isinstance(raw, list):
        items = list(raw)
    else:
        return None
    for item in items:
        if isinstance(item, str):
            text: object = item
        elif isinstance(item, dict):
            text = item.get("message")
        else:
            continue
        if isinstance(text, str) and text.strip():
            line = text.strip().splitlines()[0][:DISPLAY_REASON_LIMIT]
            if line:
                return line
    return None


def _method_func(method: object) -> object:
    return getattr(method, "__func__", method)


def _read_job_failure(gh: Any, job_id: int) -> tuple[list[str], str | None]:
    """Nodes and a setup line from the log reader already in use.

    A fake or test that replaces ``failed_tests`` keeps that reader and has no setup line.
    The stock client reads the log once through ``job_failure``.
    """
    current = getattr(gh, "failed_tests", None)
    stock = getattr(type(gh), "failed_tests", None)
    if callable(current) and (not callable(stock) or _method_func(current) is not _method_func(stock)):
        nodes = current(job_id)
        if not isinstance(nodes, list):
            raise KeeperError("failed test list incomplete")
        return list(nodes), None
    reader = getattr(gh, "job_failure", None)
    if callable(reader):
        found = reader(job_id)
        if not (isinstance(found, tuple) and len(found) == 2 and isinstance(found[0], list)):
            raise KeeperError("job log diagnosis incomplete")
        error = found[1]
        if error is not None and not isinstance(error, str):
            raise KeeperError("job log diagnosis incomplete")
        text = error.strip() if isinstance(error, str) else ""
        return list(found[0]), text or None
    nodes = gh.failed_tests(job_id)
    if not isinstance(nodes, list):
        raise KeeperError("failed test list incomplete")
    return list(nodes), None


def _drop_detail(
    gh: GitHub, number: int, head: str, since: str
) -> tuple[str, list[str], dict[str, list[str]], int | None, list[int], dict[str, str]]:
    """Return the diagnosis text, the failed job names, failed tests per job, the latest run ID,
    every matching failed run (oldest first), and one setup-error line per job that had no test node.
    ``head`` is the PR head the queue held when it dropped the PR; it binds the merge-group telemetry event.
    The PR comment and the repeated-failure records use it. Setup lines come only from the log fetch
    this diagnosis already makes, or from annotations already on the job payload."""
    timeline = gh.timeline(number)
    events = [
        item
        for item in timeline
        if item.get("event") == "removed_from_merge_queue" and item.get("created_at", "") >= since
    ]
    entries = [
        item["created_at"]
        for item in timeline
        if item.get("event") == "added_to_merge_queue"
        and isinstance(item.get("created_at"), str)
        and item["created_at"] <= since
    ]
    # A run starts at queue entry, often long before the keeper last saw the
    # PR queued. When the entry is known, it also bounds failures: queue
    # ejection can lag a failure beyond the keeper's last observation.
    start = max(entries) if entries else gh.created_at(number)
    runs = [
        item
        for item in gh.runs(start)
        if item.get("event") == "merge_group"
        and item.get("conclusion") == "failure"
        and (item.get("updated_at") or item.get("created_at", "")) >= (start if entries else since)
        and item.get("created_at", "") >= start
        and extract_pr_number(str(item.get("head_branch", ""))) == number
    ]
    if not runs:
        return (" Queue removal confirmed; failing merge_group run unknown." if events else ""), [], {}, None, [], {}
    run = max(runs, key=lambda item: item.get("created_at", ""))
    if not isinstance(run.get("id"), int):
        raise KeeperError("matching merge_group run has no valid id")
    run_ids = [item["id"] for item in sorted(runs, key=lambda item: item.get("created_at", "")) if type(item.get("id")) is int]
    run_detail = f" Failing merge_group: {run.get('html_url') or run['id']}"
    _emit_merge_group_result(gh, run, number, head)
    try:
        jobs = gh.jobs(run["id"])
    except KeeperError as exc:
        return (
            f"{run_detail}; failing job lookup failed: {display_text(str(exc), DISPLAY_REASON_LIMIT)}.",
            [], {}, run["id"], run_ids, {},
        )
    failed = sorted(
        {str(job["name"]) for job in jobs if job.get("conclusion") == "failure" and isinstance(job.get("name"), str)}
    )
    names = ", ".join(code_span(name) for name in failed) or "none reported"
    detail = f"{run_detail}; failing jobs: {names}."
    tests: dict[str, list[str]] = {}
    setup_errors: dict[str, str] = {}
    for job in jobs:
        if job.get("conclusion") != "failure" or not isinstance(job.get("name"), str) or job["name"] in AGGREGATE_JOBS:
            continue
        name = str(job["name"])
        nodes: list[str] = []
        log_error: str | None = None
        if TEST_JOB_MARKER in name and type(job.get("id")) is int:
            # A log failure must not hide the run and job names already read.
            with contextlib.suppress(KeeperError):
                nodes, log_error = _read_job_failure(gh, job["id"])
        if nodes:
            detail += f" First FAILED test: {code_span(nodes[0], DISPLAY_TEST_LIMIT)}."
            tests[name] = nodes
            continue
        error = log_error or _annotation_setup_error(job)
        if error:
            setup_errors[name] = error
    return detail, failed, tests, run["id"], run_ids, setup_errors


def _emit_merge_group_result(gh: Any, run: Mapping[str, Any], number: int | None = None, head: str | None = None) -> str:
    """Write the ``merge_group.result`` telemetry event of one failing run attempt (TRACETEL-1128 Slice 3).

    Its jobs come from that attempt's own read. The keeper holds no receipt binding the group's constituent PR
    heads to the tested candidate, so the event says so (``receipt_state: "missing"``) and keeps the failure at
    candidate level: the PR whose queue branch names the run is not blamed for it. The event is bound to that PR
    and the head the keeper observed for it (``number``, ``head``; #1780; without them it is ``unbound``), with the ticket of that head's owner
    when one is proven; an owner lookup that fails leaves the ticket null and still writes the event. Never raises.
    """
    try:
        from lu_machinery.telemetry import emit

        key, visibility = emit.fleet_repo_of(_canonical_slug(gh.repository))  # any accepted spelling
        jobs: object = None
        attempt = run.get("run_attempt")
        if type(run.get("id")) is int and type(attempt) is int and attempt > 0:
            with contextlib.suppress(KeeperError):
                jobs = gh.attempt_jobs(run["id"], attempt)
        if key is None:
            return "unregistered"
        owners: list[dict[str, Any]] = []
        try:
            owners = _head_owners(gh, head, key) if head is not None else []
        except Exception as exc:  # the ticket is optional: the event is written without it
            _logger.warning("merge_group.result owner lookup failed: %s", type(exc).__name__)
        event = emit.merge_group_event(repo=key, visibility=visibility, run=run, jobs=jobs,
                                       jobs_attempt=attempt if jobs is not None else None, receipt=None,
                                       owners=owners, pr=number, head_sha=head)
        return emit.emit_v2(event)
    except Exception as exc:  # telemetry never changes the diagnosis
        return f"error: {type(exc).__name__}"


CI_GATE = "CI Gate"
TESTED_COMMIT_KIND = "ci-tested-commit"
_TESTED_COMMIT_KEYS = frozenset({"kind", "head_sha", "tested_sha", "run_id", "run_attempt"})
_PR_PROOFS = {
    "PR changed tests and guards": ("pr-affected-proof", "pr-affected.xml"),
    "PR repository invariants": ("pr-invariants-proof", "pr-repo-wide.xml"),
}
_PR_PYTEST_SHARD_JOB = re.compile(r"pytest \(([1-9][0-9]*)\)")
_PR_PYTEST_UPLOAD_STEPS = ("Upload pytest JUnit report", "Retry pytest JUnit report upload")
_GITHUB_STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


def _tested_commit(gh: Any, run: Mapping[str, Any], jobs: object) -> str | None:
    """The commit this run attempt checked out, from its own CI Gate job's ``ci-tested-commit`` notice, or None.

    A pull-request run tests GitHub's merge commit, which no run, suite or check field names; the CI Gate job of
    each attempt records it (``.github/workflows/ci-gate.yml``). The CI Gate job comes from this attempt's own job
    list, never from the check-run list read earlier: those endpoints can disagree while a rerun completes. That
    job missing or still running is such a disagreement and raises (nothing is written; the next pass retries).
    The notice counts only once, and only when it names this run, attempt and PR head.
    """
    from lu_machinery.telemetry import emit  # lazy-ok: telemetry stays off the keeper's import path

    if not isinstance(jobs, list):
        return None
    gates = [job for job in jobs if isinstance(job, Mapping) and job.get("name") == CI_GATE]
    if not gates:
        raise KeeperError("the attempt's job list has no CI Gate job yet")
    if len(gates) != 1 or type(gates[0].get("id")) is not int:
        return None  # several or unidentifiable gate jobs: no one notice is this attempt's
    if gates[0].get("status") != "completed":
        raise KeeperError("the attempt's CI Gate job has not completed yet")
    notes = []
    for note in gh.check_annotations(gates[0]["id"]):  # an Actions job id is its check-run id
        message = note.get("message") if isinstance(note, Mapping) else None
        if not (isinstance(message, str) and TESTED_COMMIT_KIND in message):
            continue
        try:
            notes.append(json_depth.loads(message, max_depth=2, object_pairs_hook=emit.unique_members))
        except (ValueError, RecursionError):
            return None  # a damaged record proves nothing
    if len(notes) != 1:
        return None
    note = notes[0]
    tested = note.get("tested_sha") if isinstance(note, dict) else None
    if not (isinstance(note, dict) and set(note) == _TESTED_COMMIT_KEYS and note["kind"] == TESTED_COMMIT_KIND
            and note["head_sha"] == run.get("head_sha") and type(note["run_id"]) is int
            and note["run_id"] == run.get("id") and type(note["run_attempt"]) is int
            and note["run_attempt"] == run.get("run_attempt") and isinstance(tested, str) and SHA.fullmatch(tested)):
        return None
    return tested


def _head_owners(gh: Any, head: str, repo_key: str) -> list[dict[str, Any]]:
    """The task records that own ``head``: the tasks its commit's ``X-Agent`` trailers name, in this repository.

    The trailer only locates a candidate: the PR author writes the commit message, so a trailer can name any task.
    Each record is returned unchanged, and ``emit.ci_result_event`` counts it only when its own ``pr`` and
    ``head_sha`` are this PR and head; the observed PR and head are never written into it. A head with no trailer
    (a GitHub update-branch merge, say) has no owner, never a guessed one. A record that cannot be read now raises
    (nothing is written; the next pass retries), and a damaged one makes the whole answer empty (ownership
    unknown), never a smaller owner set.
    """
    from lu_machinery.dispatcher import store  # lazy-ok: only the CI telemetry join reads the task store

    headline, _, body = gh.head_commit_message(head).partition("\n")
    named = pr_ownership._head_task_ids(
        {"headRefOid": head, "commits": [{"oid": head, "messageHeadline": headline, "messageBody": body}]}
    )
    owners = []
    for task_id in dict.fromkeys(named):
        try:
            store.record_path(task_id)
        except ValueError:
            continue  # a trailer naming no id the task store can hold names no owner
        try:
            record = store.read(task_id, missing_ok=True)
        except store.TaskRecordError as exc:
            if exc.code == "TASK_RECORD_UNREADABLE":
                raise
            return []
        if isinstance(record, dict) and record.get("task_id") == task_id and record.get("repo") == repo_key:
            owners.append(record)
    return owners


def _run_names_pr(run: Mapping[str, Any], number: int) -> bool | None:
    """Whether the Actions run's own ``pull_requests[]`` names PR ``number``: True when it names only this PR,
    False when it names no such PR (another PR's run on the same head), None when it cannot tell (the list is
    missing or malformed, or it names this PR together with others, as for two PRs from one branch)."""
    rows = run.get("pull_requests")
    if not isinstance(rows, list):
        return None
    numbers = {row.get("number") if isinstance(row, Mapping) else None for row in rows}
    if any(type(value) is not int for value in numbers):
        return None
    if number not in numbers:
        return False
    return True if numbers == {number} else None


def _proof_upload_window(job: Mapping[str, Any], step_names: tuple[str, str] | None = None) -> tuple[str, str] | None:
    """GitHub's recorded interval for the successful upload in this attempt's job."""
    steps = job.get("steps")
    if not isinstance(steps, list):
        return None
    named_steps = [step for step in steps if isinstance(step, dict) and isinstance(step.get("name"), str)]
    if step_names is None:
        uploads = [step for step in named_steps if step["name"].startswith("Run actions/upload-artifact@")
                   and step.get("conclusion") == "success"]
    else:
        primary, retry = step_names
        # A retry runs after a primary failure. GitHub may report that primary as successful
        # because of continue-on-error, so the retry is authoritative if it ran.
        uploads = [step for step in named_steps if step["name"] == retry and step.get("conclusion") != "skipped"]
        if not uploads:
            uploads = [step for step in named_steps if step["name"] == primary]
    if len(uploads) != 1 or uploads[0].get("conclusion") != "success":
        return None
    job_start, job_end = job.get("started_at"), job.get("completed_at")
    start, end = uploads[0].get("started_at"), uploads[0].get("completed_at")
    if (isinstance(job_start, str) and isinstance(start, str) and isinstance(end, str) and isinstance(job_end, str)
            and all(_GITHUB_STAMP.fullmatch(stamp) for stamp in (job_start, start, end, job_end))
            and job_start < start <= end <= job_end):
        return start, end
    return None


def _proof_artifact(
    artifacts: Sequence[Mapping[str, Any]], run: Mapping[str, Any], name: str, window: tuple[str, str], limit: int,
) -> int | None:
    # GitHub lists artifacts by run, including archives from previous attempts. Both the run identity and this
    # attempt's successful upload interval must match. A retained artifact from an earlier job predates it.
    matches = []
    for row in artifacts:
        owner, created = row.get("workflow_run"), row.get("created_at")
        if (row.get("name") == name and isinstance(owner, dict) and type(owner.get("id")) is int
                and owner["id"] == run["id"] and owner.get("head_sha") == run["head_sha"]
                and isinstance(created, str) and _GITHUB_STAMP.fullmatch(created) and window[0] <= created <= window[1]):
            matches.append(row)
    if len(matches) != 1:
        return None
    artifact = matches[0]
    identifier, size = artifact.get("id"), artifact.get("size_in_bytes")
    if (artifact.get("expired") is False and type(identifier) is int and 0 < identifier < 2**63
            and type(size) is int and 0 < size <= limit):
        return identifier
    return None


def _write_attempt_file(path: Path, content: bytes) -> None:
    with tempfile.TemporaryDirectory(dir=path.parent) as scratch:
        temporary = Path(scratch) / path.name
        temporary.touch(mode=0o600)
        with temporary.open("wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)


def _stage_proof_xml(gh: Any, artifact_id: int, path: Path, limit: int) -> None:
    """Read one expected ZIP member without extracting any path or ancillary data."""
    with tempfile.TemporaryFile(dir=path.parent) as stream:
        result = request_run(Request("read-artifact-archive", repo=gh.repository, number=artifact_id),
                             cwd=gh.root, stdout=stream, stderr=subprocess.PIPE, timeout=30, check=False)
        if result.returncode or not 0 < stream.tell() <= limit:
            raise KeeperError("PR proof archive unavailable")
        with zipfile.ZipFile(stream) as archive:
            members = [member for member in archive.infolist() if member.filename == path.name]
            if len(members) != 1 or not 0 < members[0].file_size <= limit:
                # The exact archive is available, so another read cannot supply its missing report.
                return
            content = archive.read(members[0])
    _write_attempt_file(path, content)


def _stage_pr_failure(gh: Any, batch_state: Path, repo: str, run: Mapping[str, Any],
                      jobs: list[dict[str, Any]] | None) -> None:
    """Stage an exact observed failure, with one retry on a subsequent deduped observation."""
    from lu_machinery.telemetry import emit, query  # lazy-ok: telemetry stays off the keeper's import path

    try:
        root = query.junit_root(batch_state)
        parts = (query._repo(repo), str(run["id"]), str(run["run_attempt"]))
        directory = query._attempt_directory(root, parts, create=True)
        if directory is None:
            return
        receipt_path = directory / query.CI_FAILURE_FILE
        receipt = query._ci_failure_receipt(directory)
        if receipt is not None and not receipt["retry_pending"]:
            return
        retrying = jobs is None
        if jobs is None:
            # Spend the retry before a GitHub read can fail, including a duplicate with no receipt after a crash.
            terminal = {"kind": receipt["kind"] if receipt else "unknown", "retry_pending": False}
            _write_attempt_file(receipt_path, json.dumps(terminal, ensure_ascii=False).encode())
            jobs = gh.attempt_jobs(run["id"], run["run_attempt"])
            if not emit.attempt_jobs_bound(run, jobs, run["run_attempt"]):
                return
            if receipt is None and _tested_commit(gh, run, jobs) is None:
                return
            receipt = terminal
        failed = [job for job in jobs if job.get("status") == "completed" and _str_in(job.get("conclusion"), query._FAILED_CI)
                  and isinstance(job.get("name"), str) and job["name"] not in AGGREGATE_JOBS]
        uploads = {
            job["name"]: (*_PR_PROOFS[job["name"]], window)
            for job in jobs if _str_in(job.get("name"), _PR_PROOFS)
            and (window := _proof_upload_window(job)) is not None
        }
        for job in failed:
            shard = _PR_PYTEST_SHARD_JOB.fullmatch(job["name"])
            if shard is not None and (window := _proof_upload_window(job, _PR_PYTEST_UPLOAD_STEPS)) is not None:
                number = shard[1]
                uploads[job["name"]] = (f"pytest-junit-shard-{number}", f"pytest-shard-{number}.xml", window)

        def save(pending: Collection[str]) -> None:
            nonlocal receipt
            kind = "unknown"
            if failed and all(job["conclusion"] == "startup_failure" for job in failed):
                kind = "infrastructure"
            else:
                checks = sorted({display_text(redact_text(job["name"]) or "") for job in failed
                                 if job["name"] not in pending and job["conclusion"] != "startup_failure"})
                if checks:
                    kind = "check: " + ", ".join(checks)
            staged = {"kind": kind, "retry_pending": bool(pending) and not retrying}
            if staged != receipt:
                _write_attempt_file(receipt_path, json.dumps(staged, ensure_ascii=False).encode())
                receipt = staged

        settings = query.DEFAULT_SETTINGS
        staged_files = {file.name for file in query._junit_files(root, parts, settings) or ()}
        pending = {name for name, (_, filename, _) in uploads.items() if filename not in staged_files}
        save(pending)
        if not pending:
            return
        if len(staged_files) + len(pending) > settings.junit_max_files:
            raise KeeperError("PR proof inventory exceeds the telemetry JUnit file bound")
        limit = settings.junit_max_file_bytes
        space = emit.disk_space(batch_state)
        if space.available < emit._reserve(space, emit.DEFAULT_LIMITS) + len(pending) * limit:
            raise KeeperError("PR proof XML would consume the telemetry disk reserve")
        listing = gh.json(Request("read-run-artifacts", repo=gh.repository, number=run["id"]))
        rows = listing.get("artifacts") if isinstance(listing, dict) else None
        if (not isinstance(rows, list) or type(listing.get("total_count")) is not int
                or listing["total_count"] != len(rows) or not all(isinstance(row, dict) for row in rows)):
            raise KeeperError("PR proof artifact list incomplete")
        for name in sorted(pending):
            artifact_name, filename, window = uploads[name]
            artifact_id = _proof_artifact(rows, run, artifact_name, window, limit)
            if artifact_id is None:
                continue
            try:
                _stage_proof_xml(gh, artifact_id, directory / filename, limit)
            except (OSError, ValueError, KeeperError, zipfile.BadZipFile, subprocess.SubprocessError) as exc:
                _logger.warning("PR proof XML was not staged: %s", type(exc).__name__)
            else:
                pending.remove(name)
        save(pending)
    except Exception as exc:  # evidence collection never changes the keeper's gate or the CI result write
        _logger.warning("PR CI failure evidence was not staged: %s", type(exc).__name__)


@dataclass
class _CIHistory:
    """One pass's open and deferred PRs, and their retained ci.result keys by scope."""

    prs: frozenset[int]
    by_scope: dict[str, set[Any]]


def _emit_ci_result(gh: Any, number: int, head: str, check_rows: Sequence[Mapping[str, Any]],
                    seen: _CIHistory | None = None) -> str:
    """Write one ``ci.result`` telemetry event per completed CI Gate run attempt of this PR head (TRACETEL Slice 3b).

    The check runs are read by commit, so a head shared by several PRs shows every PR's runs. Each Actions run is
    therefore its own event, and only for the PR its own ``pull_requests[]`` names (``_run_names_pr``): a run
    naming no such PR is skipped, never credited here, and one that cannot tell is written ``ambiguous``, never
    ``exact``. A CI Gate check that is no Actions run is one run-less ``ambiguous`` event. A run emits only once
    its CI Gate checks and the run itself have completed, at most once per ``(repository, PR, head, run,
    attempt)`` (``emit.CI_RESULT_KEY``, checked in the event log). Failed attempts' evidence can be staged again
    even when the event already exists. Never raises: each
    run's failure is one typed log line and changes nothing the keeper decides. ``seen`` caches the log's keys
    for one keeper pass; the write itself re-checks under the log's lock. Returns each run's result, in run order.
    """
    try:
        gates = [row for row in check_rows
                 if isinstance(row, Mapping) and row.get("name") == CI_GATE and row.get("head_sha") == head]
        if not gates:
            return "pending"
        slug = _canonical_slug(gh.repository)  # owner/name for every spelling the keeper accepts
        by_run: dict[int | None, list[Mapping[str, Any]]] = {}
        for row in gates:
            by_run.setdefault(actions_run_id(dict(row), slug), []).append(row)
    except Exception as exc:  # telemetry never changes what the keeper decides
        by_run, slug = {}, ""
        results = [f"error: {type(exc).__name__}"]
    else:
        seen = seen or _CIHistory(frozenset({number}), {})
        results = [_emit_run_ci_result(gh, number, head, slug, run_id, rows, seen)
                   for run_id, rows in sorted(by_run.items(), key=lambda item: (item[0] is None, item[0] or 0))]
    for result in results:
        if result not in {"written", "duplicate", "skipped"}:
            _logger.warning("telemetry ci.result for PR %s not written: %s", number, result)
    return "; ".join(results)


def _emit_run_ci_result(gh: Any, number: int, head: str, slug: str, run_id: int | None,
                        gates: Sequence[Mapping[str, Any]], seen: _CIHistory) -> str:
    """The ``ci.result`` write of one CI Gate run of ``head`` for PR ``number`` (see ``_emit_ci_result``)."""
    try:
        from lu_machinery.telemetry import emit, query, reader  # lazy-ok: telemetry stays off the keeper's import path

        if any(row.get("status") != "completed" for row in gates):
            return "pending"
        key, visibility = emit.fleet_repo_of(slug)
        if key is None:
            return "unregistered"
        run: Mapping[str, Any] | None = None
        names: bool | None = None
        if run_id is not None:
            read = gh.run(run_id)
            if not isinstance(read, Mapping):
                raise KeeperError("Actions run unreadable")
            run = read
            if run.get("status") != "completed":
                return "pending"  # a rerun is under way: its attempt is not an outcome yet
            names = _run_names_pr(run, number)
            if names is False:
                return "skipped"  # another PR's run on this head
        failed_run = (run if run is not None and names is True and run.get("event") == "pull_request"
                      and type(run.get("id")) is int and run["id"] == run_id and run.get("head_sha") == head
                      and emit._field_ok("run_attempt", run.get("run_attempt"))
                      and _str_in(run.get("conclusion"), query._FAILED_CI) else None)
        runs: list[Mapping[str, Any]] = [run if run is not None else {}]  # no Actions run: ambiguous
        # The builder alone decides the identity: the same call without the attempt's evidence names the same key.
        probe = emit.event_key(emit.ci_result_event(repo=key, visibility=visibility, pr=number, pr_head_sha=head,
                                                    runs=runs, tested_sha=None, jobs=None, jobs_attempt=None,
                                                    owners=()), emit.CI_RESULT_KEY)
        batch_state = emit.default_batch_state()
        if visibility not in seen.by_scope:
            seen.by_scope[visibility] = reader.event_keys(
                batch_state, visibility, emit.CI_EVENT, emit.CI_RESULT_KEY, prs=seen.prs,
            )
        keys = seen.by_scope[visibility]
        if probe in keys:
            if failed_run is not None:
                _stage_pr_failure(gh, batch_state, key, failed_run, None)
            return "duplicate"
        # Every read below that fails raises: a written event is final, so a transient failure writes nothing and
        # the next pass observes the attempt again. A run not provably this PR's reads no attempt evidence, so the
        # builder can only write it ambiguous.
        jobs: list[dict[str, Any]] | None = None
        tested = None
        attempt = run.get("run_attempt") if run is not None else None
        if run is not None and names and type(run.get("id")) is int and type(attempt) is int and attempt > 0:
            jobs = gh.attempt_jobs(run["id"], attempt)
            tested = _tested_commit(gh, run, jobs)
        event = emit.ci_result_event(repo=key, visibility=visibility, pr=number, pr_head_sha=head,
                                     runs=runs, tested_sha=tested, jobs=jobs,
                                     jobs_attempt=attempt if jobs is not None else None,
                                     owners=_head_owners(gh, head, key), run_names_pr=names)
        result = emit.emit_v2(event, batch_state, unique_key=emit.CI_RESULT_KEY)
        if result in {"written", "duplicate"}:
            keys.add(probe)
            if failed_run is not None and event.get("ci_binding") == "exact":
                _stage_pr_failure(gh, batch_state, key, failed_run, jobs)
    except Exception as exc:  # telemetry never changes what the keeper decides
        result = f"error: {type(exc).__name__}"
    return str(result)


def _repeated_failures(failures: Any) -> dict[tuple[str, str], tuple[list[int], list[str]]]:
    """Group by failed node ID, falling back to the job only without a node; keep the keys
    that failed on at least ``REPEATED_FAILURE_PRS`` distinct PRs."""
    prs: dict[tuple[str, str], set[int]] = defaultdict(set)
    tests: dict[tuple[str, str], set[str]] = defaultdict(set)
    for item in failures if isinstance(failures, list) else []:
        if not isinstance(item, dict):
            continue
        job, number, test = item.get("job"), item.get("pr"), item.get("test")
        if not isinstance(job, str) or job in AGGREGATE_JOBS or type(number) is not int:
            continue
        key = ("test", test) if isinstance(test, str) and test else ("job", job)
        prs[key].add(number)
        if isinstance(test, str) and test:  # Node evidence, even when a job is named like its node.
            tests[key].add(test)
    return {
        job: (sorted(numbers), sorted(tests[job])) for job, numbers in prs.items() if len(numbers) >= REPEATED_FAILURE_PRS
    }


def _failure_identity(item: Mapping[str, Any]) -> tuple[str, str]:
    """``("test", node)`` when a failing node was read, else ``("job", job name)``."""
    test = item.get("test")
    if isinstance(test, str) and test:
        return ("test", test)
    job = item.get("job")
    return ("job", job if isinstance(job, str) else "")


def _failure_run_ids(items: Sequence[Mapping[str, Any]]) -> list[int]:
    return sorted({item["run_id"] for item in items if type(item.get("run_id")) is int})


def _stored_setup_error(items: Sequence[Mapping[str, Any]]) -> str | None:
    """First setup line already stored on these records, in job, PR, time order."""
    ordered = sorted(
        items,
        key=lambda row: (
            row.get("job") if isinstance(row.get("job"), str) else "",
            row.get("pr") if type(row.get("pr")) is int else 0,
            row.get("at") if isinstance(row.get("at"), str) else "",
        ),
    )
    for item in ordered:
        text = item.get("setup_error")
        if isinstance(text, str) and text.strip():
            return text.strip()
    return None


def _repeated_line(kind: str, shown: str, numbers: Sequence[int], run_ids: Sequence[int]) -> str:
    runs = ",".join(str(item) for item in run_ids) or "unknown"
    prs = ",".join(str(item) for item in numbers)
    return f"repeated {kind} failure: {shown}; PRs={prs}; runs={runs}"


def _repeat_kind(line: str) -> str:
    """``steady`` reprints on change, ``error`` also reprints after an hour, ``once`` always prints."""
    if line.startswith(
        (
            "invalid PR identity:",
            "repeated ",
            "GraphQL budget stop:",
            "merge queue keeper failed:",
            "merge queue keeper: skipped reset_at=",
            "CTO alert delivery FAILED:",
        )
    ):
        return "error"
    if line.startswith("merge queue keeper: slow mode,"):
        return "steady"
    number, _, rest = line.partition(" ")
    if not (number.startswith("#") and parse_ascii_positive_int(number[1:]) is not None and rest):
        return "once"
    if rest.startswith("held: publish_blocked:"):
        return "once"
    if rest.startswith("FAILED:") or rest == "squash text unverified":
        return "error"
    if (
        rest == "remains queued"
        or rest.startswith("slow: ")
        or rest.startswith("held: ")
        or rest == "armed: requirement unmet"
        or rest == "deferred: direct-land-tick-limit"
        or rest == "reconciled: merged, awaiting worktree settlement"
    ):
        return "steady"
    if rest.startswith("head=") and " state=" in rest and " queued=" in rest and " armed=" in rest:
        return "steady"
    return "once"


def _journal_cursor(previous: dict[str, Any]) -> tuple[list[str], dict[str, str], list[str]]:
    """Steady lines and error stamps. A malformed cursor is dropped and named, not trusted."""
    if "journal_steady" not in previous and "journal_errors" not in previous:
        return [], {}, []
    steady = previous.get("journal_steady")
    errors = previous.get("journal_errors")
    if (
        isinstance(steady, list)
        and all(type(item) is str for item in steady)
        and isinstance(errors, dict)
        and all(type(key) is str and type(value) is str for key, value in errors.items())
    ):
        return list(steady), dict(errors), []
    return [], {}, ["merge queue keeper: journal reset (malformed)"]


def _quiet_lines(
    lines: list[str], previous: dict[str, Any], observed: str, *, full_pass: bool
) -> list[str]:
    """Drop lines that repeat the previous apply. The cursor keeps what this pass did not read."""
    try:
        now = datetime.fromisoformat(observed)
    except ValueError as exc:
        raise KeeperError("keeper state malformed") from exc
    if now.tzinfo is None:
        raise KeeperError("keeper state malformed")
    steady, errors, emitted = _journal_cursor(previous)
    seen_steady: list[str] = []
    seen_errors: dict[str, str] = {}
    for line in lines:
        kind = _repeat_kind(line)
        if kind == "steady":
            seen_steady.append(line)
            if line not in steady:
                emitted.append(line)
        elif kind == "error":
            stamp = errors.get(line)
            due = stamp is None
            if stamp is not None:
                try:
                    then = datetime.fromisoformat(stamp)
                except ValueError:
                    then = None
                due = then is None or then.tzinfo is None or now - then >= _SUMMARY
            seen_errors[line] = observed if due or type(stamp) is not str else stamp
            if due:
                emitted.append(line)
        else:
            emitted.append(line)
    read = {line.partition(" ")[0] for line in lines if line.startswith("#")}

    def observed_again(line: str) -> bool:
        return full_pass or line.partition(" ")[0] in read

    emitted.extend(f"cleared: {line}" for line in errors if observed_again(line) and line not in seen_errors)
    previous["journal_steady"] = [
        *(line for line in steady if not observed_again(line) and line not in seen_steady), *seen_steady,
    ]
    previous["journal_errors"] = {
        **{line: stamp for line, stamp in errors.items() if not observed_again(line)}, **seen_errors,
    }
    return emitted


def quiet_for_journal(
    path: Path, lines: list[str], observed: str | None = None, *, full_pass: bool = True
) -> list[str]:
    """What ``--apply`` prints. ``run`` still returns every line; the journal keeps the cursor.

    A missing or unreadable state file is printed in full and left untouched.
    """
    observed = observed or datetime.now(UTC).isoformat()
    if not path.exists():
        return lines
    try:
        data = json_depth.loads(path.read_text(), max_depth=512)
    except (OSError, ValueError):
        return lines
    if type(data) is not dict or type(data.get("queued")) is not dict:
        return lines
    try:
        quiet = _quiet_lines(lines, data, observed, full_pass=full_pass)
    except KeeperError:
        return lines
    _save(path, data)
    return quiet


def run(
    gh: GitHub,
    state_path: Path,
    *,
    apply: bool = False,
    direct_config: DirectLandingConfig | None = None,
    ownership_path: Path | None = None,
    closeout_runner: Callable[[int, str, Path], tuple[str, str]] | None = None,
    verify_runner: Callable[[Sequence[str]], Mapping[str, Any]] | None = None,
    repair_prover: Callable[..., str | None] | None = None,
    repair_receipt_root: Path | None = None,
    lock_path: Path | None = None,
    held_lock: TextIO | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[list[str], bool]:
    started = clock()
    branches = gh.branch_names()
    snap = gh.snapshot(branches)
    lines: list[str] = []
    failed = False
    estimated_remaining = snap["remaining"]
    budget = estimated_remaining - 30 >= FLOOR
    if not budget:
        return [
            f"GraphQL budget stop: skipped remaining={snap['remaining']} cost={snap['cost']} floor={FLOOR} reset_at={snap.get('reset_at')}"
        ], False
    previous = _load(state_path)
    approved_now: dict[str, str] = {}
    login = gh.identity()
    verdict_login = direct_config.verdict_recorder_login or login if direct_config is not None else login
    canonical_repo = _canonical_slug(gh.repository)
    classifier_repo = _classifier_repository(gh.repository)
    repo_matches_direct = (
        direct_config is not None
        and normalize_repository(gh.repository) == normalize_repository(direct_config.repository)
    )
    detach_active = direct_config is not None or ownership_path is not None
    report_state_dirty = False
    report_alerts_delta: dict[str, str] = {}
    report_outbox_delta: list[dict[str, Any]] = []
    report_heads_delta: dict[str, tuple[str | None, str]] = {}
    direct_merged_this_tick = 0
    base_ci_cache: dict[str, tuple[str, str | None, list[int]]] = {}
    # The heads whose ci.result is still to be written, with their check rows; None for one an earlier run left.
    ci_results: dict[str, list[dict[str, Any]] | None] = dict.fromkeys(previous.get("ci_results", ()))
    observed = datetime.now(UTC).isoformat()
    open_numbers = {str(pr.get("number")) for pr in snap["prs"]}
    # Unknown membership or an incomplete row cannot erase a previously observed queue stay.
    queued_now: dict[str, str] = {
        number: head for number, head in previous["queued"].items() if number in open_numbers
    }

    def note_refusal(exc: LandingRefused, number: int, head: str, comments: list[dict[str, Any]]) -> None:
        nonlocal failed
        lines.append(f"#{number} held: {exc}")
        try:
            _comment_once(gh, number, head, str(exc), comments, login)
        except KeeperError as error:
            failed = True
            lines.append(f"#{number} FAILED: {error}")

    def cached_base_ci(base_name: str) -> tuple[str, str | None, list[int]]:
        if base_name not in base_ci_cache:
            base_ci_cache[base_name] = _base_ci_state(gh, base_name)
        return base_ci_cache[base_name]

    def custody_for(number: int) -> dict[str, Any] | None:
        if ownership_path is None:
            return None
        return pr_ownership.keeper_custody_for(ownership_path, canonical_repo, number)

    def decision_custody_for(number: int) -> bool:
        if ownership_path is None or not ownership_path.exists():
            return False
        return pr_ownership.decision_custody(
            pr_ownership.load(ownership_path)["handoffs"].get(pr_ownership.pr_key(canonical_repo, number))
        )

    def hold_in_repair(
        number: int,
        *,
        reason: str,
        old_head: str,
        current_head: str,
        run_ids: Sequence[int],
        dedup_reason: str | None = None,
    ) -> None:
        nonlocal failed
        safe_reason = _repair_reason(reason)
        has_custody = False
        if ownership_path is not None and ownership_path.exists():
            try:
                recorded_handoff = pr_ownership.record_keeper_repair(
                    ownership_path,
                    repo=canonical_repo,
                    number=number,
                    reason=safe_reason,
                    head=current_head,
                    run_ids=list(run_ids),
                )
                has_custody = recorded_handoff is not None
            except (pr_ownership.OwnershipError, OSError) as exc:
                failed = True
                lines.append(f"#{number} FAILED: custody-unknown ({display_text(str(exc), DISPLAY_REASON_LIMIT)})")
        _queue_hold_alert(
            previous,
            repo=canonical_repo,
            number=number,
            kind="repair-hold",
            old_head=old_head,
            current_head=current_head,
            reason=safe_reason,
            run_ids=run_ids,
            observed=observed,
            dedup_reason=dedup_reason,
            in_custody=has_custody,
        )

    def observe_head_move(
        number: int,
        *,
        pr_row: Mapping[str, Any],
        key: str,
        head: str,
        comments: Sequence[Mapping[str, Any]],
        comment_safe: bool,
        verdict: Verdict,
        tier: ReviewTier,
        custody: Mapping[str, Any] | None,
        custody_error: str | None,
        old_head: str,
        tracked_head: object,
        check_rows: Sequence[Mapping[str, Any]],
    ) -> tuple[str | None, str | None]:
        nonlocal report_state_dirty
        prior_observed = previous.get("report_heads", {}).get(key)
        if SHA.fullmatch(head) and ((comment_safe and verdict.state != "unknown") or custody_error == "head-moved"):
            if apply:
                previous.setdefault("report_heads", {})[key] = head
            elif prior_observed != head:
                report_heads_delta[key] = (prior_observed, head)
                report_state_dirty = True
        eligible_non_custody = pr_row.get("isDraft") is False and _hold(pr_row) is False
        unreviewed_old = (
            _unreviewed_move_source(
                comments,
                head,
                verdict_login,
                previous_approved=previous.get("approved", {}).get(key),
                tracked_head=tracked_head,
                # Only report mode treats observed-only heads as a move source; apply mode requires
                # keeper custody, tracking, or a prior recorded APPROVED so WIP pushes never spam CTO.
                previous_observed=prior_observed if not apply else None,
            )
            if eligible_non_custody and comment_safe and verdict.state in MISSING_CF_STATES and not review_satisfied(tier, verdict.state)
            else None
        )
        repair_old = (
            str(custody.get("observed_head") or custody["head"])
            if (
                custody is not None
                and custody["keeper_state"] == "repair"
                and custody["head"] != head
                and custody.get("observed_head") != head
                and comment_safe
                and verdict.state in MISSING_CF_STATES
                and not review_satisfied(tier, verdict.state)
            )
            else None
        )
        if not apply:
            if custody_error == "head-moved":
                prev_len = len(previous.get("cto_outbox", []))
                if _queue_hold_alert(
                    previous,
                    repo=canonical_repo,
                    number=number,
                    kind="repair-hold",
                    old_head=old_head,
                    current_head=head,
                    reason="head-moved",
                    run_ids=_failed_check_run_ids(check_rows, head),
                    observed=observed,
                    in_custody=custody is not None,
                ):
                    report_state_dirty = True
                    for entry in previous.get("cto_outbox", [])[prev_len:]:
                        report_outbox_delta.append(dict(entry))
                        report_alerts_delta[entry["key"]] = observed
                    lines.append(f"#{number} unreviewed head move alerted to the CTO: {old_head[:12]}->{head[:12]}")
            elif repair_old is not None or (custody is None and unreviewed_old is not None):
                alert_old = repair_old or unreviewed_old
                assert alert_old is not None
                prev_len = len(previous.get("cto_outbox", []))
                if _queue_hold_alert(
                    previous,
                    repo=canonical_repo,
                    number=number,
                    kind="head-moved-unreviewed",
                    old_head=alert_old,
                    current_head=head,
                    reason="head-moved-unreviewed",
                    run_ids=(),
                    observed=observed,
                    in_custody=repair_old is not None,
                ):
                    report_state_dirty = True
                    for entry in previous.get("cto_outbox", [])[prev_len:]:
                        report_outbox_delta.append(dict(entry))
                        report_alerts_delta[entry["key"]] = observed
                    lines.append(f"#{number} unreviewed head move alerted to the CTO: {alert_old[:12]}->{head[:12]}")
        return unreviewed_old, repair_old

    def check_verify_or_hold(
        number: int,
        *,
        files: Sequence[str],
        file_rows: Sequence[Mapping[str, Any]],
        head: str,
        old_head: str,
        base_name: object,
        run_ids: Sequence[int] = (),
    ) -> bool:
        verify_ok, verify_areas, _verify_detail = _run_verify_gate(
            files,
            repository=canonical_repo,
            verify_runner=verify_runner,
            file_rows=file_rows,
            gh=gh,
            number=number,
            head=head,
            base_name=base_name if isinstance(base_name, str) else None,
        )
        if not verify_ok:
            verify_reason = f"verify-run-failed:{','.join(verify_areas)}"
            hold_in_repair(
                number,
                reason=verify_reason,
                old_head=old_head,
                current_head=head,
                run_ids=run_ids,
            )
            lines.append(f"#{number} held: {verify_reason}")
            return False
        return True

    resume_at: int | None = None  # the first pull request this pass had no time to read
    read = 0
    slow = {number: last for number, last in previous.get("slow", {}).items() if number in open_numbers}
    turn = None  # the slow one whose enqueue this run tries first: the one that waited longest, after a whole round
    now = datetime.fromisoformat(observed)
    due, expired = ((now - timedelta(seconds=age)).isoformat() for age in (SLOW_ENQUEUE_SECONDS, CI_RESULT_KEEP_SECONDS))
    if slow and apply and previous.get("round_done", True) is True and previous.get("slow_turn_at", "") <= due:
        turn = min(slow, key=lambda number: slow[number])

    # Give a head one promotion per rotation. Otherwise even a few queued PRs
    # with slow reads, or a publisher refusal on every pass, can consume every pass.
    served = {n: stamp for n, stamp in previous.get("priority_read", {}).items() if n in open_numbers}
    rotation = _reading_order(snap["prs"], previous.get("resume_at"))
    round_complete = True

    def priority(row: dict[str, Any]) -> int:
        n, sha = row.get("number"), row.get("headRefOid")
        if not isinstance(n, int) or not isinstance(sha, str):
            return 3
        k = str(n)
        if row.get("isInMergeQueue") is False and k in previous["queued"]:
            return 0  # an exit is always due, even after this head's queue read
        if row.get("isInMergeQueue") is True or _exit_unreported(previous, n, sha):
            return 4 if served.get(k) == "queue:" + sha else 0
        if k == turn:
            return 1
        # CLEAN and HAS_HOOKS are the publisher's acceptable snapshot states.
        # Neither the hint nor an earlier approval substitutes for the live reads.
        if (
            k not in slow and previous.get("approved", {}).get(k) == sha
            and row.get("mergeStateStatus") in ("CLEAN", "HAS_HOOKS")
            and served.get(k) not in ("clean:" + sha, "queue:" + sha)
        ):
            return 2
        return 4 if served.get(k) in (sha, "clean:" + sha, "queue:" + sha) else 3

    def timed(rows: Iterable[dict[str, Any]]) -> Iterator[dict[str, Any]]:
        """Each row, and a line that names the pull request when it held the run for long."""
        for row in rows:
            began, before = clock(), read
            yield row
            k = str(row.get("number"))
            if read > before and k in queued_now:
                served[k] = "queue:" + queued_now[k]  # includes the enqueue just confirmed
            if clock() - began >= SLOW_SECONDS:
                lines.append(f"#{row.get('number')} slow: held the run for more than {SLOW_SECONDS} s")

    for pr in timed(sorted(rotation, key=priority)):
        number, head, node_id = pr.get("number"), pr.get("headRefOid"), pr.get("id")
        if not isinstance(number, int) or not isinstance(head, str) or not isinstance(node_id, str):
            lines.append("invalid PR identity: unknown, no mutation")
            continue
        key = str(number)
        base_name = pr.get("baseRefName")
        approved_before = previous.get("approved", {}).get(key) == head
        queued = pr.get("isInMergeQueue")
        armed = _auto_merge_armed(pr)
        if queued is True:
            queued_now[key] = head
            if f"{number}:{head}" not in previous.get("ejections", {}):
                # Owner reentry ends a keeper-removal suppression; a later real exit may alert.
                previous.get("ejection_alerts", {}).pop(f"{number}:{head}", None)
        elif queued is False:
            queued_now.pop(key, None)
        queue_enabled = snap["queues"].get(base_name)
        direct_candidate = direct_config is not None and queue_enabled is False
        blocked_as = "draft" if pr.get("isDraft") is True else "hold" if _hold(pr) is True else None
        if (
            blocked_as is not None
            and queued is False
            and not armed
            and not detach_active  # custody and head-move alerts also cover drafts and held PRs
            and not _exit_unreported(previous, number, head)
        ):
            # No evidence could let this PR in, so none is read (#3379). A recorded approval stays on
            # record for the pass that reads the PR again.
            served.pop(key, None)
            slow.pop(key, None)  # a blocked PR must yield its retry slot
            if key in previous.get("approved", {}):
                approved_now[key] = previous["approved"][key]
            lines.append(
                f"#{number} head={head[:12]} state=blocked {blocked_as} reason={blocked_as} queued=False armed=False"
            )
            continue
        if apply and resume_at is None and read and clock() - started >= READ_SECONDS:
            resume_at = number
            round_complete = priority(pr) == 4  # only previously read rows left
        if resume_at is not None and not (queued is False and key in previous["queued"]):
            # Put off to the next pass. A pull request that just left the queue never is: its exit is owed now.
            if key in previous.get("approved", {}):
                approved_now[key] = previous["approved"][key]
            continue
        read += 1
        if key == turn:
            del slow[key]  # put back when it is still slow
        if queued is True or _exit_unreported(previous, number, head):
            served[key] = "queue:" + head
        elif pr.get("mergeStateStatus") in ("CLEAN", "HAS_HOOKS"):
            served[key] = "clean:" + head
        else:
            served[key] = head
        comment_safe = True
        # Whether the PR changes learner content, which takes the Ukrainian seats; None when unread.
        learner_content: bool | None = None
        file_rows: list[dict[str, Any]] = []
        files: list[str] = []
        tier: ReviewTier = "high"
        low_tier = False
        try:
            comments = gh.comments(number)
            file_rows = gh.pr_file_rows(number)
            files = pr_file_paths(file_rows)
            tier = _landing_tier(pr, file_rows, classifier_repo)
            low_tier = tier in {"trivial", "low"}
            learner_content = changes_learner_content(files, repository=classifier_repo)
            verdict = lookup_verdict(
                comments, head, verdict_login, learner_content=learner_content, low_tier=low_tier,
            )
        except KeeperError:
            comments = []
            verdict = Verdict("unknown", reason=COMMENTS_UNAVAILABLE)
            comment_safe = False
        try:
            check_rows = gh.checks(head)
            checks = (
                _direct_check_state(check_rows, head, direct_config.required_checks)
                if direct_candidate and direct_config is not None
                else _check_state(check_rows, head)
            )
        except KeeperError:
            check_rows, checks = [], "CI-unknown"
        # Both modes observe this head's CI: the once-only telemetry write is no keeper decision.
        ci_results[f"{number}:{head}"] = check_rows or ci_results.get(f"{number}:{head}", [])  # one left earlier stays
        if comment_safe and _recorded_approval_for_head(comments, head, verdict_login, low_tier=low_tier):
            approved_before = True
        if approved_before:
            approved_now[key] = head
        if direct_candidate and direct_config is not None:
            base_matches = isinstance(base_name, str) and base_name in direct_config.bases
            try:
                custody = custody_for(number)
                has_decision_custody = decision_custody_for(number)
            except (pr_ownership.OwnershipError, OSError) as exc:
                custody = None
                has_decision_custody = False
                custody_error: str | None = "custody-unknown"
                failed = True
                lines.append(f"#{number} FAILED: custody-unknown ({display_text(str(exc), DISPLAY_REASON_LIMIT)})")
            else:
                custody_error = None
            tracked_entry = previous.get("tracked", {}).get(key)
            tracked_head = tracked_entry.get("head") if isinstance(tracked_entry, dict) else None
            old_head = head
            if (
                custody_error is None
                and custody is None
                and isinstance(tracked_head, str)
                and SHA.fullmatch(tracked_head)
                and tracked_head != head
            ):
                # Without active keeper custody, an OPEN PR at a newer head means the older
                # tracked head did not merge; clear stale bookkeeping before custody checks so
                # the new head is judged purely on its own review, CI, and custody policy.
                if apply and isinstance(previous.get("tracked"), dict):
                    previous["tracked"].pop(key, None)
                tracked_entry = None
            if custody_error is not None:
                pass
            elif has_decision_custody:
                custody_error = "decision-custody"
            elif custody is not None:
                old_head = str(custody["head"])
                if custody["keeper_state"] == "repair":
                    custody_error = "repair-custody"
                elif (
                    (custody_repo := ascii_repo_slug(custody.get("repository"), strip=False)) is None
                    or not same_repository(custody_repo, canonical_repo)
                    or custody["base"] != base_name
                ):
                    custody_error = "custody-mismatch"
                elif custody["head"] != head:
                    custody_error = "head-moved"
                elif custody["review_classification"] == "trivial" and tier != "trivial":
                    custody_error = "custody-tier-mismatch"
                elif (
                    custody["review_classification"] == "verdict"
                    and isinstance(custody.get("verdict_receipt"), dict)
                    and custody["verdict_receipt"].get("head") != head
                ):
                    custody_error = "head-moved"
            elif direct_config.require_custody:
                custody_error = "no-keeper-custody"
            base_ci_status, base_sha, base_run_ids = (
                cached_base_ci(base_name) if repo_matches_direct and base_matches and isinstance(base_name, str) else ("green", None, [])
            )
            reason = _direct_reason(
                pr,
                verdict,
                checks,
                tier=tier,
                repo_matches=repo_matches_direct,
                base_matches=base_matches,
                base_ci_status=base_ci_status,
                custody_error=custody_error,
            )
            rollup = project_check_runs(check_rows)
            report = classify_pr(
                {**pr, "statusCheckRollup": rollup},
                verdict,
                queued=False,
                observed_at=observed,
                tier=tier,
            )
            state = "ready" if reason == "ready" else report.state
            lines.append(
                f"#{number} head={head[:12]} state={state} reason={reason} queued=False armed={armed}"
                + verdict_detail(verdict.reason, verdict.comment_id, verdict.superseded_markers)
            )
            if apply and not budget:
                continue
            unreviewed_move_old, repair_unreviewed_old = observe_head_move(
                number,
                pr_row=pr,
                key=key,
                head=head,
                comments=comments,
                comment_safe=comment_safe,
                verdict=verdict,
                tier=tier,
                custody=custody,
                custody_error=custody_error,
                old_head=old_head,
                tracked_head=tracked_head,
                check_rows=check_rows,
            )
            if not apply:
                continue
            try:
                if (
                    base_ci_status == "red"
                    and base_sha
                    and isinstance(base_name, str)
                    and _queue_base_ci_red_alert(
                        previous, repo=canonical_repo, base=base_name, base_sha=base_sha,
                        run_ids=base_run_ids, observed=observed,
                    )
                ):
                    lines.append(f"#{number} base CI red alerted to the CTO: base={base_name} runs={_run_ids(base_run_ids)}")
                if custody_error in {"head-moved", "custody-mismatch", "custody-tier-mismatch"}:
                    hold_in_repair(
                        number,
                        reason=custody_error,
                        old_head=old_head,
                        current_head=head,
                        run_ids=_failed_check_run_ids(check_rows, head),
                    )
                    lines.append(f"#{number} held: {custody_error}")
                    continue
                if repair_unreviewed_old is not None or (custody_error is None and custody is None and unreviewed_move_old is not None):
                    alert_old = repair_unreviewed_old or unreviewed_move_old
                    assert alert_old is not None
                    if _queue_hold_alert(
                        previous,
                        repo=canonical_repo,
                        number=number,
                        kind="head-moved-unreviewed",
                        old_head=alert_old,
                        current_head=head,
                        reason="head-moved-unreviewed",
                        run_ids=(),
                        observed=observed,
                        in_custody=repair_unreviewed_old is not None,
                    ):
                        lines.append(
                            f"#{number} unreviewed head move alerted to the CTO: {alert_old[:12]}->{head[:12]}"
                        )
                if custody_error is None and checks.startswith(("CI-red-", "CI-cancelled-")) and (
                    custody is not None
                    or tracked_entry is not None
                    or (
                        repo_matches_direct
                        and base_matches
                        and comment_safe
                        and review_satisfied(tier, verdict.state)
                        and pr.get("isDraft") is False
                        and _hold(pr) is False
                    )
                ):
                    hold_in_repair(
                        number,
                        reason=checks,
                        old_head=old_head,
                        current_head=head,
                        run_ids=_failed_check_run_ids(check_rows, head),
                        dedup_reason="ci-failure",
                    )
                    lines.append(f"#{number} held: {checks}")
                    continue
                if custody_error is None and verdict.state in {"CHANGES_REQUESTED", "BLOCKED"} and (custody is not None or tracked_entry is not None):
                    hold_in_repair(
                        number,
                        reason=f"CF-{verdict.state.lower()}",
                        old_head=old_head,
                        current_head=head,
                        run_ids=(),
                    )
                    lines.append(f"#{number} held: CF-{verdict.state.lower()}")
                    continue
                if reason != "ready":
                    lines.append(f"#{number} held: {reason}" + _cf_unknown_detail(reason, verdict))
                    continue
                if direct_merged_this_tick >= 1:
                    lines.append(f"#{number} deferred: direct-land-tick-limit")
                    continue
                # Fresh verification right before direct landing write.
                current = gh.current(number)
                current_head = current.get("headRefOid")
                if (
                    current_head != head
                    or current.get("state") != "OPEN"
                    or current.get("baseRefName") != base_name
                ):
                    fresh_reason = (
                        "head-moved"
                        if current_head != head
                        else "base-changed"
                        if current.get("baseRefName") != base_name
                        else "state-changed"
                    )
                    if fresh_reason == "head-moved" and isinstance(current_head, str):
                        hold_in_repair(
                            number,
                            reason="head-moved",
                            old_head=head,
                            current_head=current_head,
                            run_ids=(),
                        )
                        if SHA.fullmatch(current_head):
                            previous.setdefault("report_heads", {})[key] = current_head
                    lines.append(f"#{number} held: {fresh_reason}")
                    continue
                fresh_comments = gh.comments(number)
                fresh_file_rows = gh.pr_file_rows(number)
                fresh_files = pr_file_paths(fresh_file_rows)
                fresh_tier = _landing_tier(current, fresh_file_rows, classifier_repo)
                fresh_low = fresh_tier in {"trivial", "low"}
                fresh_learner = changes_learner_content(fresh_files, repository=classifier_repo)
                fresh_verdict = lookup_verdict(
                    fresh_comments, head, verdict_login, learner_content=fresh_learner, low_tier=fresh_low,
                )
                fresh_check_rows = gh.checks(head)
                fresh_checks = _direct_check_state(fresh_check_rows, head, direct_config.required_checks)
                fresh_custody_error = custody_error
                if custody is not None and custody["review_classification"] == "trivial" and fresh_tier != "trivial":
                    fresh_custody_error = "custody-tier-mismatch"
                fresh_reason = _direct_reason(
                    current,
                    fresh_verdict,
                    fresh_checks,
                    tier=fresh_tier,
                    repo_matches=repo_matches_direct,
                    base_matches=base_matches,
                    base_ci_status=base_ci_status,
                    custody_error=fresh_custody_error,
                )
                if fresh_reason != "ready":
                    if fresh_checks.startswith(("CI-red-", "CI-cancelled-")) and (
                        custody is not None
                        or tracked_entry is not None
                        or (
                            fresh_custody_error is None
                            and repo_matches_direct
                            and base_matches
                            and review_satisfied(fresh_tier, fresh_verdict.state)
                            and current.get("isDraft") is False
                            and _hold(current) is False
                        )
                    ):
                        hold_in_repair(
                            number,
                            reason=fresh_checks,
                            old_head=old_head,
                            current_head=head,
                            run_ids=_failed_check_run_ids(fresh_check_rows, head),
                            dedup_reason="ci-failure",
                        )
                    elif fresh_verdict.state in {"CHANGES_REQUESTED", "BLOCKED"} and (custody is not None or tracked_entry is not None):
                        hold_in_repair(
                            number,
                            reason=f"CF-{fresh_verdict.state.lower()}",
                            old_head=old_head,
                            current_head=head,
                            run_ids=(),
                        )
                    lines.append(f"#{number} held: {fresh_reason}" + _cf_unknown_detail(fresh_reason, fresh_verdict))
                    continue
                if not check_verify_or_hold(
                    number,
                    files=fresh_files,
                    file_rows=fresh_file_rows,
                    head=head,
                    old_head=old_head,
                    base_name=base_name,
                ):
                    continue
                # Persist custody/tracking BEFORE sending the direct-merge write so a lost response still reconciles.
                previous.setdefault("tracked", {})[key] = {
                    "number": number,
                    "repo": canonical_repo,
                    "base": base_name,
                    "head": head,
                    "mode": "direct",
                    "status": "merging",
                    "updated_at": observed,
                }
                _save(state_path, previous)
                direct_merged_this_tick += 1
                gh.direct_merge(number, head)
                previous["tracked"][key]["status"] = "merge-sent"
                _save(state_path, previous)
                lines.append(f"#{number} direct-merged head={head[:12]}")
                estimated_remaining -= 30
            except KeeperError as exc:
                if isinstance(exc, LandingRefused):
                    note_refusal(exc, number, head, fresh_comments)
                else:
                    failed = True
                    lines.append(f"#{number} FAILED: {exc}")
                if key in previous.get("tracked", {}) and previous["tracked"][key].get("status") == "merging":
                    previous["tracked"][key]["status"] = "merge-failed"
                err_text = str(exc)
                if "QUEUE_MODE_CHANGED" in err_text or "reviewed head changed" in err_text:
                    hold_in_repair(
                        number,
                        reason="queue-mode-changed" if "QUEUE_MODE_CHANGED" in err_text else "head-moved",
                        old_head=old_head,
                        current_head=head,
                        run_ids=(),
                    )
            budget = estimated_remaining - 30 >= FLOOR
            continue
        drop_key = f"{number}:{head}"
        dropped = key in previous["queued"] and queued is False
        detail = ""
        failed_jobs: list[str] = []
        failed_tests: dict[str, list[str]] = {}
        setup_errors: dict[str, str] = {}
        failed_run: int | None = None
        if dropped:
            dropped_head = previous["queued"][key]
            previous.setdefault("undiagnosed", {}).setdefault(f"{number}:{dropped_head}", previous.get("observed", ""))
            # The exit counts before GitHub's timeline shows the removal (#12728).
            previous.setdefault("ejections", {}).setdefault(f"{number}:{dropped_head}", [])
        else:
            dropped_head = head
        prior_drop_key = f"{number}:{dropped_head}"
        if queued is False and prior_drop_key in previous.get("undiagnosed", {}):
            try:
                since = previous["undiagnosed"][prior_drop_key]
                # The queue tested the head it held (a push leaves the queue), never a head pushed since the drop.
                detail, failed_jobs, failed_tests, failed_run, run_ids, setup_errors = _drop_detail(
                    gh, number, dropped_head, since
                )
                seen_runs = previous.setdefault("ejections", {}).setdefault(prior_drop_key, [])
                new_runs = [run_id for run_id in run_ids if run_id not in seen_runs]
                seen_runs.extend(new_runs)
                if failed_run is not None and failed_run not in new_runs:
                    # An earlier removal's run, already diagnosed and recorded: it says
                    # nothing about this removal, whose own run may still be running.
                    failed_jobs, failed_tests, setup_errors = [], {}, {}
                if detail:
                    previous["undiagnosed"].pop(prior_drop_key)
                elif not detail:
                    detail = " Queue removal diagnosis unknown."
            except KeeperError as exc:
                detail = f" Queue removal diagnosis lookup failed: {display_text(str(exc), DISPLAY_REASON_LIMIT)}."
        # P4: the keeper enqueues only a PR that was never in the merge queue; a queued PR is
        # left alone. An exit a pass saw is on record here; any other shows on the timeline.
        exited = queued is not True and (
            drop_key in previous.get("ejections", {}) or drop_key in previous.get("undiagnosed", {})
        )
        # A head push does not erase the PR's earlier stay when its timeline lags.
        ejected = queued is not True and (exited or key in previous["queued"] or any(
            item.startswith(f"{number}:")
            for name in (*REQUEUE_STATE, "undiagnosed", "squash_revoked", "pending_comments")
            for item in previous.get(name, {})
        ))
        # An unread queue history cannot show that this PR was never queued.
        ejection_unknown = False
        if queued is not True and not ejected and not ejection_unknown:
            # Read on every pass, whatever holds the head, so no later readiness read skips it.
            try:
                ejected = _ever_queued(gh, number)
            except KeeperError:
                ejection_unknown = True
        # ``ejected`` names an exit of this head a pass saw; ``queued-before`` any other PR stay.
        held_as = "ejected" if exited else "queued-before"
        reason = _reason(pr, verdict, checks, ejected, queue_enabled, tier=tier)
        if reason == "ejected":
            reason = held_as
        if reason == "ready" and queued is not True and ejection_unknown:
            reason = "ejection-unknown"
        if reason == "ready" and queued is not True and not armed:
            try:
                reason = _gate_hold(gh, number, head, previous) or reason
            except KeeperError:
                reason = "requeue-unknown"
        rollup = project_check_runs(check_rows)
        report = classify_pr(
            {**pr, "statusCheckRollup": rollup},
            verdict,
            queued=queued if isinstance(queued, bool) else None,
            observed_at=observed,
            tier=tier,
        )
        state = "ready" if reason == "ready" and not queued and not armed else report.state
        shown = ARMED_UNMET if reason == "ready" and armed and queued is not True else reason
        lines.append(
            f"#{number} head={head[:12]} state={state} reason={shown} queued={queued} armed={armed}"
            + verdict_detail(verdict.reason, verdict.comment_id, verdict.superseded_markers)
        )
        if apply and not budget:
            continue
        mq_custody: dict[str, Any] | None = None
        mq_custody_error: str | None = None
        mq_old_head = head
        mq_unreviewed_move_old: str | None = None
        mq_repair_unreviewed_old: str | None = None
        if detach_active:
            if ownership_path is not None:
                try:
                    mq_custody = custody_for(number)
                except (pr_ownership.OwnershipError, OSError) as exc:
                    mq_custody = None
                    mq_custody_error = "custody-unknown"
                    failed = True
                    lines.append(f"#{number} FAILED: custody-unknown ({display_text(str(exc), DISPLAY_REASON_LIMIT)})")
            if mq_custody is not None:
                mq_old_head = str(mq_custody["head"])
                if mq_custody["keeper_state"] == "repair":
                    mq_custody_error = "repair-custody"
                elif (
                    (mq_custody_repo := ascii_repo_slug(mq_custody.get("repository"), strip=False)) is None
                    or not same_repository(mq_custody_repo, canonical_repo)
                    or mq_custody["base"] != base_name
                ):
                    mq_custody_error = "custody-mismatch"
                elif mq_custody["head"] != head or (
                    mq_custody["review_classification"] == "verdict"
                    and isinstance(mq_custody.get("verdict_receipt"), dict)
                    and mq_custody["verdict_receipt"].get("head") != head
                ):
                    mq_custody_error = "head-moved"
                elif mq_custody["review_classification"] == "trivial" and tier != "trivial":
                    mq_custody_error = "custody-tier-mismatch"
            tracked_mq = previous.get("tracked", {}).get(key)
            tracked_mq_head = tracked_mq.get("head") if isinstance(tracked_mq, dict) else None
            mq_unreviewed_move_old, mq_repair_unreviewed_old = observe_head_move(
                number,
                pr_row=pr,
                key=key,
                head=head,
                comments=comments,
                comment_safe=comment_safe,
                verdict=verdict,
                tier=tier,
                custody=mq_custody,
                custody_error=mq_custody_error,
                old_head=mq_old_head,
                tracked_head=tracked_mq_head,
                check_rows=check_rows,
            )
        if not apply:
            continue
        if detach_active:
            if mq_custody_error in {"head-moved", "custody-mismatch", "custody-tier-mismatch"}:
                hold_in_repair(
                    number,
                    reason=mq_custody_error,
                    old_head=mq_old_head,
                    current_head=head,
                    run_ids=_failed_check_run_ids(check_rows, head),
                )
                if queued is not True and not armed:
                    lines.append(f"#{number} held: {mq_custody_error}")
                    continue
            elif mq_repair_unreviewed_old is not None or (mq_custody_error is None and mq_custody is None and mq_unreviewed_move_old is not None):
                alert_old = mq_repair_unreviewed_old or mq_unreviewed_move_old
                assert alert_old is not None
                if _queue_hold_alert(
                    previous,
                    repo=canonical_repo,
                    number=number,
                    kind="head-moved-unreviewed",
                    old_head=alert_old,
                    current_head=head,
                    reason="head-moved-unreviewed",
                    run_ids=(),
                    observed=observed,
                    in_custody=mq_repair_unreviewed_old is not None,
                ):
                    lines.append(
                        f"#{number} unreviewed head move alerted to the CTO: {alert_old[:12]}->{head[:12]}"
                    )
        if queue_enabled is False:
            continue
        if not isinstance(queued, bool) and not armed:
            continue
        if "autoMergeRequest" not in pr and not queued:
            continue
        if queued is not True and not armed and queue_enabled is not True:
            continue
        can_comment = comment_safe
        try:
            current_verdict = Verdict("unknown", reason=COMMENTS_UNAVAILABLE)
            current_checks = "CI-unknown"
            mq_fresh_check_rows: list[dict[str, Any]] = []
            verdict_lookup_ok = False
            try:
                current = gh.current(number)
            except KeeperError:
                current = {}
            if current.get("state") == "MERGED":
                # GitHub takes a merged PR out of the queue: the exit is the landing, not an ejection.
                queued_now.pop(key, None)
                lines.append(f"#{number} merged since the snapshot")
                continue
            current_head = current.get("headRefOid")
            if not current:
                reason = "fresh-read-unknown"
            elif (
                current_head != head
                or current.get("state") != "OPEN"
                or current.get("baseRefName") != pr.get("baseRefName")
            ):
                reason = (
                    "head-moved"
                    if current_head != head
                    else "base-changed"
                    if current.get("baseRefName") != pr.get("baseRefName")
                    else "state-changed"
                )
                if reason == "head-moved" and detach_active and isinstance(current_head, str) and SHA.fullmatch(current_head):
                    if mq_custody is not None:
                        hold_in_repair(
                            number,
                            reason="head-moved",
                            old_head=head,
                            current_head=current_head,
                            run_ids=(),
                        )
                        previous.setdefault("report_heads", {})[key] = current_head
                        if queued is not True and not armed:
                            lines.append(f"#{number} held: head-moved")
                    else:
                        try:
                            moved_comments = gh.comments(number)
                            moved_file_rows = gh.pr_file_rows(number)
                            moved_files = pr_file_paths(moved_file_rows)
                            moved_tier = _landing_tier(current, moved_file_rows, classifier_repo)
                            moved_low = moved_tier in {"trivial", "low"}
                            moved_learner = changes_learner_content(moved_files, repository=classifier_repo)
                            moved_verdict = lookup_verdict(
                                moved_comments,
                                current_head,
                                verdict_login,
                                learner_content=moved_learner,
                                low_tier=moved_low,
                            )
                        except KeeperError:
                            moved_verdict = Verdict("unknown", reason=COMMENTS_UNAVAILABLE)
                            moved_tier = "high"
                        if moved_verdict.state != "unknown":
                            if (
                                current.get("isDraft") is False
                                and _hold(current) is False
                                and (approved_before or tracked_mq_head == head or head in _prior_approved_heads(moved_comments, current_head, verdict_login))
                                and moved_verdict.state in MISSING_CF_STATES
                                and not review_satisfied(moved_tier, moved_verdict.state)
                                and _queue_hold_alert(
                                    previous,
                                    repo=canonical_repo,
                                    number=number,
                                    kind="head-moved-unreviewed",
                                    old_head=head,
                                    current_head=current_head,
                                    reason="head-moved-unreviewed",
                                    run_ids=(),
                                    observed=observed,
                                    in_custody=False,
                                )
                            ):
                                lines.append(
                                    f"#{number} unreviewed head move alerted to the CTO: {head[:12]}->{current_head[:12]}"
                                )
                            previous.setdefault("report_heads", {})[key] = current_head
            else:
                try:
                    current_comments = gh.comments(number)
                    if learner_content is None:
                        file_rows = gh.pr_file_rows(number)
                        files = pr_file_paths(file_rows)
                        learner_content = changes_learner_content(files, repository=classifier_repo)
                    tier = _landing_tier(current, file_rows, classifier_repo)
                    low_tier = tier in {"trivial", "low"}
                    current_verdict = lookup_verdict(
                        current_comments, head, verdict_login, learner_content=learner_content, low_tier=low_tier,
                    )
                except KeeperError:
                    current_comments, current_verdict = [], Verdict("unknown", reason=COMMENTS_UNAVAILABLE)
                    comment_safe = False
                    verdict_lookup_ok = False
                else:
                    verdict_lookup_ok = True
                    comments = current_comments
                    comment_safe = True
                    can_comment = True
                    verdict = current_verdict
                    if _recorded_approval_for_head(current_comments, head, verdict_login, low_tier=low_tier):
                        approved_before = True
                        approved_now[key] = head
                try:
                    mq_fresh_check_rows = gh.checks(head)
                    current_checks = _check_state(mq_fresh_check_rows, head)
                except KeeperError:
                    mq_fresh_check_rows = []
                    current_checks = "CI-unknown"
                if queued is not True and not ejected and not ejection_unknown:
                    try:
                        ejected = _ever_queued(gh, number)
                    except KeeperError:
                        ejection_unknown = True
                reason = (
                    _reason(current, current_verdict, current_checks, ejected, queue_enabled, tier=tier)
                    if verdict_lookup_ok
                    else "fresh-evidence-unknown"
                )
                if reason == "ejected":
                    reason = held_as
                if reason == "ready" and queued is not True and ejection_unknown:
                    reason = "ejection-unknown"
                if reason == "ready" and queued is not True and not armed:
                    reason = _gate_hold(gh, number, head, previous) or reason
            if queued is not True and not armed and current_head == head and _auto_merge_armed(current):
                # GitHub queues an armed head by itself, so a head armed since the snapshot is guarded too.
                armed = True
            if queued is True or armed:
                fresh = bool(
                    current
                    and current_head == head
                    and current.get("state") == "OPEN"
                    and current.get("baseRefName") == pr.get("baseRefName")
                )
                revoke = (
                    _revoke_reason(
                        current,
                        current_verdict,
                        current_checks,
                        approved_before,
                        verdict_lookup_ok,
                        queued=queued is True,
                        tier=tier,
                    )
                    if fresh
                    else None
                )
                if revoke is None and not fresh and queued is not True and armed and not gh.membership(number):
                    # An unverified identity cannot keep auto-merge armed until the next pass.
                    revoke = reason
                if (
                    revoke is None and fresh and queued is not True and armed and (ejected or ejection_unknown)
                    and not gh.membership(number)  # A PR GitHub queued since the snapshot is left alone.
                ):
                    # GitHub would queue an armed head by itself; an ejected head is disarmed.
                    revoke = reason = held_as if ejected else "ejection-unknown"
                if revoke is None and fresh and queued is True:
                    blocked = gh.squash_blocked(number, head)
                    if blocked:
                        revoke = "squash-text-blocked"
                    elif blocked is None:
                        lines.append(f"#{number} squash text unverified")
                if revoke is not None:
                    if queued is True:
                        gh.dequeue(node_id)
                    else:
                        gh.disarm(number)
                    lines.append(f"#{number} revoked: {revoke}" + _cf_unknown_detail(revoke, current_verdict))
                    if queued is True:
                        queued_now.pop(key, None)
                        # The keeper removed it, so retain the stay without announcing an ejection.
                        previous.setdefault("ejection_alerts", {}).setdefault(drop_key, observed)
                    if revoke == "squash-text-blocked":
                        previous.setdefault("squash_revoked", {})[drop_key] = observed
                    if queued is True and revoke == "needs-CF":
                        # A keeper dequeue is not an ejection: no merge_group run removed the head.
                        previous.setdefault("pending_comments", {})[drop_key] = revoke
                    estimated_remaining -= 30
                elif reason == "ready" and queued is True:
                    lines.append(f"#{number} remains queued")
                elif reason != "ready":
                    lines.append(f"#{number} held: {reason}" + _cf_unknown_detail(reason, current_verdict))
                else:
                    lines.append(f"#{number} armed: requirement unmet")
            elif (
                direct_config is not None
                and direct_config.allow_infra_reenqueue
                and reason == "ejected"
                and exited
                and queued is False
                and mq_custody_error is None
                and verdict_lookup_ok
                and current_verdict.state == "APPROVED"
                and current_checks == "ok"
                and not failed_tests
                and not any(TEST_JOB_MARKER in job for job in failed_jobs)
            ):
                runs = previous.get("ejections", {}).get(drop_key, [])
                recovery_run_id = failed_run if type(failed_run) is int else (runs[-1] if runs else None)
                if type(recovery_run_id) is int and check_verify_or_hold(
                    number,
                    files=files,
                    file_rows=file_rows,
                    head=head,
                    old_head=mq_old_head,
                    base_name=base_name,
                    run_ids=runs,
                ):
                    try:
                        recovery.evidence_from_comments(
                            comments,
                            number,
                            head,
                            authenticated_login=login,
                            run_id=recovery_run_id,
                            require_infra_diagnosis=True,
                        )
                        if ownership_path is not None:
                            previous.setdefault("tracked", {})[key] = {
                                "number": number, "repo": canonical_repo, "base": base_name,
                                "head": head, "mode": "queue", "status": "re-enqueuing", "updated_at": observed,
                            }
                            _save(state_path, previous)
                        jumped = gh.re_enqueue(number, head, recovery_run_id)
                        if not gh.membership(number):
                            raise KeeperError("re-enqueue returned success without queue membership")
                        queued_now[key] = head
                        lines.append(
                            f"#{number} re-enqueued (infra recovery run={recovery_run_id})"
                            + (" at the front (priority)" if jumped else "")
                        )
                        estimated_remaining -= 30
                    except (PublishBlocked, KeeperError) as exc:
                        if isinstance(exc, LandingRefused):
                            note_refusal(exc, number, head, comments)
                        elif isinstance(exc, KeeperError):
                            failed = True
                            lines.append(f"#{number} FAILED: {exc}")
                        hold_in_repair(
                            number,
                            reason=f"infra-recovery-refused:{exc}",
                            old_head=head,
                            current_head=head,
                            run_ids=runs,
                        )
                        lines.append(f"#{number} held: infra-recovery-refused ({display_text(str(exc), DISPLAY_REASON_LIMIT)})")
            elif (
                detach_active
                and queued is False
                and mq_custody_error is None
                and current_checks.startswith(("CI-red-", "CI-cancelled-"))
                and (
                    mq_custody is not None
                    or (
                        verdict_lookup_ok
                        and review_satisfied(tier, current_verdict.state)
                        and current.get("isDraft") is False
                        and _hold(current) is False
                    )
                )
            ):
                hold_in_repair(
                    number,
                    reason=current_checks,
                    old_head=mq_old_head,
                    current_head=head,
                    run_ids=_failed_check_run_ids(mq_fresh_check_rows, head),
                    dedup_reason="ci-failure",
                )
                lines.append(f"#{number} held: {current_checks}")
            elif (
                direct_config is not None
                and direct_config.allow_infra_reenqueue
                and reason == "queued-before"
                and not exited
                and queued is False
                and verdict_lookup_ok
                and current_verdict.state == "APPROVED"
                and current_checks == "ok"
                and _gate_hold(gh, number, head, previous) is None
            ):
                ejected_heads = _ejected_predecessor_heads(previous, number, head)
                if mq_custody_error is not None:
                    lines.append(f"#{number} held: {mq_custody_error}")
                elif not ejected_heads:
                    lines.append(f"#{number} held: queued-before")
                elif key in previous.get("repaired_reenqueues", {}):
                    hold_in_repair(
                        number,
                        reason="repaired-reenqueue-exhausted",
                        old_head=mq_old_head,
                        current_head=head,
                        run_ids=(),
                    )
                    lines.append(f"#{number} held: repaired-reenqueue-exhausted")
                else:
                    head_branch = (
                        current.get("headRefName")
                        if isinstance(current.get("headRefName"), str)
                        else pr.get("headRefName") if isinstance(pr.get("headRefName"), str) else None
                    )
                    proof = (
                        repair_prover(
                            gh,
                            canonical_repo=canonical_repo,
                            number=number,
                            head=head,
                            base_name=base_name if isinstance(base_name, str) else None,
                            head_branch=head_branch,
                            comments=comments,
                            verdict_login=verdict_login,
                            repair_receipt_root=repair_receipt_root,
                            ejected_heads=ejected_heads,
                        )
                        if repair_prover is not None
                        else _default_repair_proof(
                            gh,
                            canonical_repo=canonical_repo,
                            number=number,
                            head=head,
                            base_name=base_name if isinstance(base_name, str) else None,
                            head_branch=head_branch,
                            comments=comments,
                            verdict_login=verdict_login,
                            repair_receipt_root=repair_receipt_root,
                            ejected_heads=ejected_heads,
                        )
                    )
                    if proof not in {"repair-verified", "clean-base-merge"}:
                        lines.append(f"#{number} held: queued-before")
                    elif check_verify_or_hold(
                        number,
                        files=files,
                        file_rows=file_rows,
                        head=head,
                        old_head=mq_old_head,
                        base_name=base_name,
                    ):
                        previous.setdefault("repaired_reenqueues", {})[key] = {
                            "head": head,
                            "proof": proof,
                            "at": observed,
                        }
                        if ownership_path is not None:
                            previous.setdefault("tracked", {})[key] = {
                                "number": number, "repo": canonical_repo, "base": base_name,
                                "head": head, "mode": "queue", "status": "re-enqueuing", "updated_at": observed,
                            }
                        _save(state_path, previous)
                        jumped = gh.enqueue(number, head)
                        if not gh.membership(number):
                            after_enqueue = gh.current(number)
                            if _auto_merge_armed(after_enqueue):
                                lines.append(f"#{number} armed")
                            else:
                                raise KeeperError("repaired re-enqueue returned success without queue membership or armed auto-merge")
                        else:
                            queued_now[key] = head
                            if key in previous.get("tracked", {}):
                                previous["tracked"][key]["status"] = "queued"
                            lines.append(
                                f"#{number} re-enqueued (repaired:{proof})"
                                + (" at the front (priority)" if jumped else "")
                            )
                        estimated_remaining -= 30
                        reason = "ready"
            elif reason == "ready" and key in slow:
                lines.append(f"#{number} slow: its enqueue waits for its turn at the start of a run")
            elif reason == "ready":
                if mq_custody_error is not None:
                    lines.append(f"#{number} held: {mq_custody_error}")
                    continue
                if (detach_active or verify_runner is not None) and not check_verify_or_hold(
                    number,
                    files=files,
                    file_rows=file_rows,
                    head=head,
                    old_head=mq_old_head,
                    base_name=base_name,
                ):
                    continue
                if ownership_path is not None and mq_custody is not None:
                    previous.setdefault("tracked", {})[key] = {
                        "number": number, "repo": canonical_repo, "base": base_name,
                        "head": head, "mode": "queue", "status": "enqueuing", "updated_at": observed,
                    }
                    _save(state_path, previous)
                began, taken = clock(), False
                limit = RUN_SECONDS - (began - started) - 5  # leaves time to read the membership
                if key == turn:
                    previous["slow_turn_at"] = observed
                elif previous.get("round_done", True) is not True:
                    limit = min(limit, SLOW_SECONDS)
                try:
                    with time_limit(limit):
                        jumped = gh.enqueue(number, head)
                except KeeperError:
                    if clock() - began < min(limit, SLOW_SECONDS) - 1:
                        raise
                    slow[key] = observed
                    jumped, taken = False, gh.membership(number)  # GitHub may have taken it before the stop
                    if not taken:
                        raise
                finally:
                    if clock() - began >= SLOW_SECONDS:
                        previous["round_done"] = False
                if not (taken or gh.membership(number)):
                    after_enqueue = gh.current(number)
                    if _auto_merge_armed(after_enqueue):
                        lines.append(f"#{number} armed")
                    else:
                        raise KeeperError("enqueue returned success without queue membership or armed auto-merge")
                else:
                    queued_now[key] = head
                    if key in previous.get("tracked", {}):
                        previous["tracked"][key]["status"] = "queued"
                    lines.append(f"#{number} enqueued" + (" at the front (priority)" if jumped else ""))
                estimated_remaining -= 30
            _flush_pending_comments(gh, number, comments, login, previous, comment_safe=can_comment)
            # A queue exit is announced once, whatever else holds the head, while the PR is out
            # of the queue, with the runs found by then. GitHub does not link a removal to its
            # run, so a run still finishing is named as possibly missing, never awaited. An unread
            # PR may have merged, so its exit waits for the next pass.
            if (
                exited
                and current
                and queued is False
                and key not in queued_now
                and comment_safe
                and drop_key not in previous.get("ejection_alerts", {})
            ):
                runs = previous.get("ejections", {}).get(drop_key, [])
                exit_reason = "ejected" if runs else EXIT_UNKNOWN
                _comment_once(gh, number, head, exit_reason, comments, login, (
                    f" Merge_group runs found for its removals: {_run_ids(runs)} (a run still finishing may be"
                    " missing)." + EJECTED_NOTE
                ) if runs else EXIT_UNKNOWN_NOTE)
                _queue_cto_alert(previous, number, head, runs)
                if ownership_path is not None and ownership_path.exists():
                    try:
                        pr_ownership.record_keeper_repair(
                            ownership_path,
                            repo=canonical_repo,
                            number=number,
                            reason=exit_reason,
                            head=head,
                            run_ids=list(runs),
                        )
                    except (pr_ownership.OwnershipError, OSError) as exc:
                        failed = True
                        lines.append(f"#{number} FAILED: custody-unknown ({display_text(str(exc), DISPLAY_REASON_LIMIT)})")
                previous.setdefault("ejection_alerts", {})[drop_key] = observed
                lines.append(
                    f"#{number} ejection alerted to the CTO: runs={_run_ids(runs)}" if runs
                    else f"#{number} queue exit alerted to the CTO: cause unknown"
                )
            if (
                reason not in {
                    "ready", "ejected", "needs-CF", "CF-unknown", "fresh-evidence-unknown", "fresh-read-unknown",
                }
                and comment_safe
                and (_ever_approved(comments, verdict_login) or dropped)
            ):
                _comment_once(
                    gh, number, head, reason, comments, login, detail + (EJECTED_NOTE if reason == "queued-before" else "")
                )
            elif dropped and current and dropped_head == head and detail and comment_safe:
                _comment_once(gh, number, head, "queue-drop", comments, login, detail)
            for job in failed_jobs:
                if job in AGGREGATE_JOBS:
                    continue  # The aggregate gate fails whenever any job fails; it names no test.
                for test in failed_tests.get(job, [""]):
                    record: dict[str, Any] = {"job": job, "pr": number, "at": observed}
                    if failed_run is not None:
                        record["run_id"] = failed_run
                    if test:
                        record["test"] = test
                    elif job in setup_errors:
                        # Untrusted log or annotation text. Published only through code_span.
                        record["setup_error"] = setup_errors[job]
                    previous.setdefault("failures", []).append(record)
        except LandingRefused as exc:
            note_refusal(exc, number, head, comments)
        except KeeperError as exc:
            failed = True
            lines.append(f"#{number} FAILED: {exc}")
        budget = estimated_remaining - 30 >= FLOOR
    if apply:
        reconcile_lines, reconcile_failed = _reconcile_closed_tracked(
            gh,
            previous,
            open_numbers,
            canonical_repo=canonical_repo,
            observed=observed,
            ownership_path=ownership_path,
            closeout_runner=closeout_runner or _default_closeout,
        )
        lines.extend(reconcile_lines)
        failed = failed or reconcile_failed
        previous["queued"] = queued_now
        previous["approved"] = approved_now
        previous["observed"] = observed
        previous["slow"] = slow
        previous.pop("resume_at", None)
        if round_complete:
            previous["round_done"] = True
            served.clear()
        previous["priority_read"] = served
        if resume_at is not None:
            previous["resume_at"] = resume_at
            lines.append(f"{PARTIAL_PASS}, read {read} pull requests; the next run starts at #{resume_at}")
        for name in ("squash_revoked", "undiagnosed", "pending_comments", *REQUEUE_STATE):
            if name in previous:
                previous[name] = {
                    item: value for item, value in previous[name].items() if item.split(":", 1)[0] in open_numbers
                }
        if "repaired_reenqueues" in previous:
            previous["repaired_reenqueues"] = {
                item: value for item, value in previous["repaired_reenqueues"].items() if item in open_numbers
            }
        if "report_heads" in previous:
            previous["report_heads"] = {
                item: value for item, value in previous["report_heads"].items() if item in open_numbers
            }
        if "hold_alerts" in previous:
            keep_numbers = open_numbers | set(previous.get("pending_closeout", {}))
            previous["hold_alerts"] = {
                alert_key: value
                for alert_key, value in previous["hold_alerts"].items()
                if len(alert_key.split(":")) >= 4 and alert_key.split(":")[3] in keep_numbers
            }
    cutoff = (datetime.now(UTC) - timedelta(hours=24)).isoformat()
    failures = [
        item for item in previous.get("failures", [])
        if isinstance(item, dict) and isinstance(item.get("at"), str) and item["at"] >= cutoff
    ]
    previous["failures"] = failures
    # A test failing merge_group runs of distinct PRs is a defect, never infrastructure (rules
    # core P4). It goes to the CTO inbox once per test and set of PRs. Job-kind failures (no
    # test node) that share one PR set and one run-id set are one infrastructure report, so one
    # setup failure across pytest shards does not send one message per shard.
    reports = previous.setdefault("defect_reports", {})
    for report_key, stamp in list(reports.items()):
        if not isinstance(stamp, str) or stamp < cutoff:
            reports.pop(report_key)
    repeated = _repeated_failures(failures)

    def _send_repeated(material: str, body: str) -> None:
        digest = hashlib.sha256(material.encode("utf-8", "surrogatepass")).hexdigest()[:MARKER_ID_LENGTH]
        sent_key = f"merge-queue-keeper:test-defect:{digest}"
        if not apply or sent_key in reports:
            return
        _queue_cto_report(previous, "queue-test-defect", sent_key, body)
        reports[sent_key] = observed

    for (kind, key), (numbers, _tests) in sorted(repeated.items()):
        if kind != "test":
            continue
        matching = [item for item in failures if _failure_identity(item) == (kind, key)]
        run_ids = _failure_run_ids(matching)
        lines.append(_repeated_line(kind, display_text(key, DISPLAY_TEST_LIMIT), numbers, run_ids))
        run_text = ", ".join(map(str, run_ids)) or "unknown"
        _send_repeated(
            f"{kind}\n{key}\n{numbers}",
            (
                f"Merge queue keeper: {code_span(key, DISPLAY_TEST_LIMIT)} failed merge_group runs of distinct PRs "
                f"{', '.join(f'#{n}' for n in numbers)} within 24 hours (run IDs: {run_text}). "
                "A failing test is never infrastructure and is never rerun (rules core P4): assign a fix, or delete "
                "the test with the reason in the commit and a note on its issue."
            ),
        )
    # Group job-kind keys by the PR set and run-id set they share. The dedup key is that pair,
    # not the job name, so a later keeper pass does not send the group again.
    clusters: dict[tuple[tuple[int, ...], tuple[int, ...]], tuple[list[str], str | None]] = {}
    for (kind, key), (numbers, _tests) in sorted(repeated.items()):
        if kind != "job":
            continue
        matching = [item for item in failures if _failure_identity(item) == (kind, key)]
        signature = (tuple(numbers), tuple(_failure_run_ids(matching)))
        found = clusters.get(signature)
        if found is None:
            jobs = [key]
            error = _stored_setup_error(matching)
        else:
            jobs, error = found
            jobs.append(key)
            if error is None:
                error = _stored_setup_error(matching)
        clusters[signature] = (jobs, error)
    for (pr_numbers, group_runs), (group_jobs, group_error) in sorted(clusters.items()):
        ordered = sorted(group_jobs)
        shown = ", ".join(display_text(job, DISPLAY_TEST_LIMIT) for job in ordered)
        named = ", ".join(code_span(job, DISPLAY_TEST_LIMIT) for job in ordered)
        lines.append(_repeated_line("job", shown, pr_numbers, group_runs))
        run_text = ", ".join(map(str, group_runs)) or "unknown"
        if group_error:
            error_sentence = f"Setup error: {code_span(group_error, DISPLAY_REASON_LIMIT)}."
        else:
            error_sentence = "Setup error: setup error not read."
        _send_repeated(
            f"job-group\n{list(group_runs)}\n{list(pr_numbers)}",
            (
                f"Merge queue keeper: {named} failed merge_group runs of distinct PRs "
                f"{', '.join(f'#{n}' for n in pr_numbers)} within 24 hours (run IDs: {run_text}). "
                f"{error_sentence} "
                "No failing test node was read for it: diagnose the job. A failing test node is fixed, never rerun "
                "(rules core P4); a failure with no failing test node is infrastructure."
            ),
        )
    late = previous["ci_results"] = {item: previous.get("ci_results", {}).get(item, observed) for item in ci_results}
    if apply:
        _save(state_path, previous)
    elif report_state_dirty:
        _save_report_delta(
            state_path,
            lock_path=lock_path,
            held_lock=held_lock,
            hold_alerts=report_alerts_delta,
            cto_outbox=report_outbox_delta,
            report_heads=report_heads_delta,
        )
    ci_seen = _CIHistory(frozenset(int(item.partition(":")[0]) for item in ci_results), {})
    for item, rows_read in ci_results.items():
        if apply and clock() - started >= CI_RESULT_SECONDS:
            break
        since, (item_number, _, item_head) = late.pop(item), item.partition(":")
        try:
            result = _emit_ci_result(gh, int(item_number), item_head, gh.checks(item_head) if rows_read is None else rows_read, ci_seen)
        except (GitHubRateLimited, KeeperError) as exc:
            result = f"error: {exc}"
        # An open pull request is read again in the next round; one that an earlier run left may be closed by now.
        if rows_read is None and since > expired and not set(result.split("; ")) <= CI_RESULT_DONE:
            late[item] = since  # behind the others, so it keeps none of them waiting
    if apply and ci_results:
        _save(state_path, previous)
    return lines, failed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Guard and replenish approved, green pull requests in configured merge queues.\nUse --report to inspect and --apply only for authorized local scheduling.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"Examples:\n  .venv/bin/python -m {_MODULE} --report\n  .venv/bin/python -m {_MODULE} --apply\nHold mechanisms: labels (needs-operator-go, hold, do-not-merge, blocked) and the [hold] or [needs operator go] title marker.\nA draft or held PR that is not queued or armed is listed from the snapshot alone, without its reviews, checks or history.\nEach round reads queue work first, then approved heads that look green, then the rest in rotation. After {READ_SECONDS} s --apply defers further reads except queue exits. No GitHub request outlives {RUN_SECONDS} s.\nA PR that held a run for more than {SLOW_SECONDS} s is printed as slow. In one round of all PRs one\nenqueue may take longer; any other is stopped, and tried again only at the start of a run, one every {SLOW_ENQUEUE_SECONDS // 60} minutes.\nOutputs: PR states. --apply reprints a steady line only when it changes, and an unchanged error at most hourly. Every failed run ends with its reason. A skip or stop that did not read the whole queue leaves those lines in place. It also mutates queue/comments and local batch_state, and runs the\nownerless-PR alert to the CTO inbox (pr_ownership.py, every 5 minutes).\nBoth modes write one ci.result telemetry event per completed CI Gate attempt of an open PR head it reads (once per PR, head,\nrun and attempt; a telemetry failure is one log line and changes nothing else).\nThe keeper enqueues only a PR that was never in the merge queue (P4); every later enqueue is the owner's pr-merge. It\nholds such a PR, comments once per head and reports it to the CTO inbox once per head; an unread timeline holds a PR\nuntil a later pass reads it. After three runs in a row that failed or were killed, the next run reports it to the CTO\ninbox once. A test failing merge_group runs of two PRs within 24 hours is reported to the CTO inbox once per test. Job failures with no failing test node that share one PR set and one run-id set are one report.\nEnvironment: MQ_KEEPER_MIN_INTERVAL_SECONDS or an existing MQ_KEEPER_SLOW_FLAG file (300 s) throttles --apply.\nExit codes: 0 success (including a PR refusal), lock overlap or slow-mode skip; 1 lookup or mutation failure.\nRelated: #8564, integration_sweep.py, record_cf_verdict.py.",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--report", action="store_true", help="Read-only report (default).")
    group.add_argument("--apply", action="store_true", help="Enqueue, revoke, comment, and persist state.")
    parser.add_argument(
        "--repo",
        default=registered_repo().github,
        help="GitHub owner/repository (default: %(default)s).",
    )
    parser.add_argument(
        "--repo-root", type=Path, default=Path.cwd(), help="Checkout root (default: current directory)."
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=None,
        help="Keeper state JSON path (default: repository-specific path under the configured state root).",
    )
    parser.add_argument(
        "--lock-file",
        type=Path,
        default=None,
        help="Keeper lock path (default: repository-specific path under the configured state root).",
    )
    parser.add_argument(
        "--direct-land-repo",
        default=None,
        help="Opt-in owner/name allowed for direct landing on bases without a merge queue (dormant by default).",
    )
    parser.add_argument(
        "--direct-land-base",
        action="append",
        default=[],
        help="Opt-in protected base branch for direct landing (repeatable; requires --direct-land-repo).",
    )
    parser.add_argument(
        "--required-check",
        action="append",
        default=[],
        help="Required check name for direct landing (repeatable; default: CI Gate).",
    )
    parser.add_argument(
        "--verdict-recorder-login",
        default=None,
        help="Trusted GitHub login that posts cf-verdict comments when distinct from the merger login.",
    )
    parser.add_argument(
        "--direct-land-require-custody",
        action="store_true",
        help="Require active pr_ownership keeper custody before direct landing (default off).",
    )
    parser.add_argument(
        "--allow-infra-reenqueue",
        action="store_true",
        help="Opt-in keeper-owned same-head infrastructure re-enqueue in merge-queue mode (default off).",
    )
    return parser


def _direct_config_from_args(args: argparse.Namespace) -> DirectLandingConfig | None:
    """Build opt-in ``DirectLandingConfig`` from parsed CLI args, or None when dormant."""
    has_direct_flags = bool(
        args.direct_land_repo
        or args.direct_land_base
        or args.required_check
        or args.verdict_recorder_login
        or args.direct_land_require_custody
        or args.allow_infra_reenqueue
    )
    if not has_direct_flags:
        return None
    if not args.direct_land_repo or not args.direct_land_base:
        raise KeeperError("direct landing requires both --direct-land-repo and at least one --direct-land-base")
    if normalize_repository(args.direct_land_repo) != normalize_repository(args.repo):
        raise KeeperError(
            f"--direct-land-repo ({args.direct_land_repo}) must match --repo ({args.repo})"
        )
    return DirectLandingConfig(
        repository=args.direct_land_repo,
        bases=frozenset(args.direct_land_base),
        required_checks=tuple(args.required_check) if args.required_check else ("CI Gate",),
        verdict_recorder_login=args.verdict_recorder_login,
        require_custody=bool(args.direct_land_require_custody),
        allow_infra_reenqueue=bool(args.allow_infra_reenqueue),
    )


_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")


def _is_default_repo(repo: str) -> bool:
    """Whether *repo* keeps the unsuffixed state and lock, which hold its queue history.

    That is Learn Ukrainian and the configured product. A registry default does not claim them.
    """
    norm = normalize_repository(repo)
    if norm == normalize_repository(learn_ukrainian_slug()):
        return True
    try:
        configured_slug = configured_github_slug()
    except MachineryConfigError:
        return False
    return configured_slug is not None and norm == normalize_repository(configured_slug)


def default_keeper_paths(repo_root: Path, repo: str | None = None) -> tuple[Path, Path]:
    """Keep repository-specific queue locks and state under the durable root."""
    resolved_state = state_root().resolve()
    if repo is None or _is_default_repo(repo):
        return state_paths.merge_queue_keeper_paths(resolved_state)
    norm = normalize_repository(repo)
    repo_part = norm.removeprefix("github.com/")
    if not _REPO_SLUG_RE.fullmatch(repo_part) or ".." in repo_part.split("/"):
        raise KeeperError(f"invalid repository slug for default keeper state path: {repo!r}")
    slug = repo_part.replace("/", "__")
    return state_paths.merge_queue_keeper_paths(resolved_state, slug=slug)


def _print_failure(lines: list[str]) -> None:
    # Use the full pass, before journal suppression, even for an identical failure.
    reason = next(
        (line for line in lines if line.startswith(("merge queue keeper failed:", "CTO alert delivery FAILED:",
                                                   "pr ownership reconciliation FAILED:"))
         or re.match(r"#\d+ (?:FAILED:|reconciled: (?:lookup failed|state unknown|closeout failed))", line)),
        lines[-1] if lines else "the pass returned an error without details",
    )
    print("merge queue keeper failed: " + " ".join(reason.removeprefix("merge queue keeper failed: ").splitlines()))


def _report_local_errors(command: Callable[..., int]) -> Callable[..., int]:
    @wraps(command)
    def checked(*args: Any, **kwargs: Any) -> int:
        try:
            return command(*args, **kwargs)
        except OSError as exc:
            print(f"merge queue keeper failed: local file operation failed ({exc.strerror or type(exc).__name__})")
        except MachineryConfigError:
            print("merge queue keeper failed: cannot read the keeper configuration")
        return 1

    return checked


@publication_cli(KeeperError)
@_report_local_errors
def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = args.repo_root.resolve()
    direct_config = _direct_config_from_args(args)
    default_state_path, default_lock_path = default_keeper_paths(root, args.repo)
    state_path = args.state_file.resolve() if args.state_file is not None else default_state_path
    lock_path = args.lock_file.resolve() if args.lock_file is not None else default_lock_path
    run_kwargs: dict[str, Any] = {}
    if direct_config is not None:
        from lu_machinery.common.task_store_paths import tasks_dir
        from lu_machinery.review.repair_round import RECEIPT_DIR

        run_kwargs["direct_config"] = direct_config
        run_kwargs["ownership_path"] = pr_ownership.state_path()
        run_kwargs["repair_receipt_root"] = tasks_dir().parent / RECEIPT_DIR
        run_kwargs["lock_path"] = lock_path
    with contextlib.ExitStack() as stack:
        # A successful run clears the whole streak. Serialize every counted run
        # from before _begin_run through _end_run, including direct reports.
        if args.apply or direct_config is not None:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock = stack.enter_context(lock_path.open("a+"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("merge queue keeper: overlap, skipped")
                return 0
            if not args.apply:
                run_kwargs["held_lock"] = lock
        if not args.apply:
            if direct_config is not None:  # the scheduled report run of a repository without a merge queue
                _begin_run(state_path, args.repo)
            try:
                lines, failed = run(
                    GitHub(root, args.repo),
                    state_path,
                    apply=False,
                    **run_kwargs,
                )
            except GitHubRateLimited as exc:
                print(f"merge queue keeper: skipped reset_at={exc.reset_at}")
                return _end_run(state_path, 0) if direct_config is not None else 0
            except KeeperError as exc:
                print(f"merge queue keeper failed: {exc}")
                return 1
            if direct_config is not None and state_path.exists():
                try:
                    alert_lines = _deliver_alerts(state_path)
                except KeeperError as exc:
                    alert_lines = [f"CTO alert delivery FAILED: {exc}"]
                lines, failed = [*lines, *alert_lines], failed or bool(alert_lines)
            for line in lines:
                print(line)
            if failed:
                _print_failure(lines)
            return _end_run(state_path, int(failed)) if direct_config is not None else int(failed)
        stack.enter_context(time_limit(RUN_SECONDS))
        interval = _min_interval(os.environ)
        if _throttled(state_path, interval):
            shown = quiet_for_journal(
                state_path,
                [f"merge queue keeper: slow mode, skipped interval={interval}s"],
                full_pass=False,
            )
            for line in shown:
                print(line)
            return 0
        _begin_run(state_path, args.repo)
        try:
            lines, failed = run(GitHub(root, args.repo), state_path, apply=args.apply, **run_kwargs)
        except GitHubRateLimited as exc:
            lines, failed = [f"merge queue keeper: skipped reset_at={exc.reset_at}"], False
            full_pass = False
        except KeeperError as exc:
            lines, failed = [f"merge queue keeper failed: {exc}"], True
            full_pass = False
        else:
            # The budget stop returns before any PR is read. It is not a full observation.
            full_pass = not (len(lines) == 1 and lines[0].startswith("GraphQL budget stop:"))
            full_pass = full_pass and not any(line.startswith(PARTIAL_PASS) for line in lines)
        try:
            alert_lines = _deliver_alerts(state_path)
        except KeeperError as exc:
            alert_lines = [f"CTO alert delivery FAILED: {exc}"]
        lines, failed = [*lines, *alert_lines], failed or bool(alert_lines)
        # The ownerless-PR check runs on its own cadence, whatever the queue pass did, and
        # never hides the queue pass's result. It records decision custody when it can
        # prove the PR ownerless, and alerts only when it cannot.
        try:
            ownership_lines, ownership_failed = pr_ownership.keeper_tick()
        except Exception as exc:
            ownership_lines, ownership_failed = [f"pr ownership: FAILED ({type(exc).__name__})"], True
        for line in [*quiet_for_journal(state_path, lines, full_pass=full_pass), *ownership_lines]:
            print(line)
        if failed or ownership_failed:
            _print_failure(lines if failed else ownership_lines)
        return _end_run(state_path, int(failed or ownership_failed))


if __name__ == "__main__":
    raise SystemExit(main())

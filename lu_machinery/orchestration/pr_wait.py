"""One-command PR, CI, review, merge, and worker-mail waiter (#3909).

Sleeps silently until an actionable event happens and prints one compact JSON
summary with everything the agent needs (failed CI log lines, open review
findings, merge SHA, or the claimed mail body and fence token). Never emits
intermediate output and never reports green when GitHub or mail cannot be read.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic, sleep
from typing import Any

import yaml

from lu_machinery.ci.ci_timings import resolve_repository
from lu_machinery.common import github_client, json_depth
from lu_machinery.common.pr_hold import on_hold as _pr_on_hold
from lu_machinery.fleet_comms.artifacts import ArtifactStoreError
from lu_machinery.fleet_comms.authority import AuthorityService, AuthorityServiceError, pending_delivery_snapshot
from lu_machinery.fleet_comms.paths import PlaneRootAnchorError, default_plane_root, validate_plane_root
from lu_machinery.gh_merge_queue_status import extract_pr_number, parse_pr_identifier
from lu_machinery.github_check_rollup import (
    actions_run_id,
    bind_workflow_runs,
    group_collapsed_by_name,
    project_check_runs,
)
from lu_machinery.opsec.prepublish import PublishBlocked, normalize_repository
from lu_machinery.orchestration import integration_sweep
from lu_machinery.orchestration.fleet_repos import default_config_path
from lu_machinery.publish.github import read as publish_read
from lu_machinery.review.verdict_parser import recognized_verdicts
from lu_machinery.secret_redactor import redact_text

EXIT_EVENT = 0
EXIT_USAGE = 2
EXIT_UNKNOWN = 3
EXIT_STILL_WAITING = 124

# Harness single-command wait ceilings (all >= 8 minutes per #3909 limits).
HARNESS_DEFAULT_TIMEOUTS: dict[str, float] = {
    "agy": 900.0,  # not-a-parameter: AGY async command ceiling (>= 8 min re-arm floor)
    "claude": 540.0,  # not-a-parameter: below Claude Bash 600s foreground cap (>= 8 min floor)
    "codex": 540.0,  # not-a-parameter: bounded Codex single-command wait (>= 8 min floor)
}
DEFAULT_TIMEOUT_S = 540.0  # not-a-parameter: safe default wait ceiling across harnesses (>= 8 min floor)
DEFAULT_PR_POLL_INTERVAL_S = 45.0  # not-a-parameter: guarantees AC-02 < 2 min wake while conserving GitHub quota
DEFAULT_LOCAL_MAIL_SLICE_S = 5.0  # not-a-parameter: fast local SQLite mail wake slice with zero network calls
DEFAULT_RELAY_MAIL_POLL_S = 30.0  # not-a-parameter: relayed mail cadence within AC-02 2-min wake bound
_SUBPROCESS_TIMEOUT_S = 60.0  # not-a-parameter: per-probe subprocess safety bound
_LOG_FETCH_TIMEOUT_S = 45.0  # not-a-parameter: bounded failed-log fetch timeout
_MAX_FAILED_CHECKS = 5  # not-a-parameter: summary cap to keep single-turn output compact
_MAX_LOG_LINES = 30  # not-a-parameter: summary cap on failed log lines per check
_MAX_LOG_CHARS = 4000  # not-a-parameter: summary cap on log excerpt bytes
_MAX_ANNOTATIONS = 10  # not-a-parameter: summary cap on check annotations
_MAX_FINDINGS = 20  # not-a-parameter: summary cap on open review findings
_MAX_LINE_CHARS = 320  # not-a-parameter: summary cap per single output line
_REVIEW_DONE_UNRECORDED_GRACE_POLLS = 2  # not-a-parameter: polls to let dispatcher publish verdict before waking
_JSON_MAX_DEPTH = 512  # not-a-parameter: matches github/verdict json_depth ceiling

_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_PR_REF_RE = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9][0-9]*)$", re.ASCII)
_REPO_SLUG_RE = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$", re.ASCII)
_FAILED_CONCLUSIONS = frozenset({"FAILURE", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "CANCELLED"})
_PASSING_CONCLUSIONS = frozenset({"SUCCESS", "SKIPPED", "NEUTRAL"})
_HIGH_SIGNAL_RE = re.compile(
    r"(?:^##\[error\]|##\[error\]|\bFAILED\b|\bERROR\b|\bAssertionError\b|\bTraceback\b|^E\s{2,}|\bError:|\bfailed\b)",
    re.IGNORECASE,
)
_PYTEST_NODE_RE = re.compile(r"\b(?:FAILED|ERROR)\s+(tests/[^\r\n]+?)(?:\s+-\s|\r?$)", re.M)
_PYTEST_NODE_SAFE_RE = re.compile(
    r"tests/(?:[A-Za-z_][A-Za-z0-9_]*/)*[A-Za-z_][A-Za-z0-9_]*\.py(?:::[A-Za-z_][A-Za-z0-9_]*)+"
)
_FINDING_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s+|\d+\.\s+)?(?:\*\*)?(?:F\d+\b|P[0-3]\b|\[?blocker\]?|finding\b)",
    re.IGNORECASE,
)
_METADATA_LINE_RE = re.compile(
    r"^(?:###\s+Cross-family review|head:|Reviewer family:|VERDICT:|Reviewer model:|"
    r"Reviewer effort:|Review score:|Authored by:|Task id:|Withheld findings:|<!--\s*)",
    re.IGNORECASE,
)
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_ACTIONS_SHELL_ECHO_TOKEN = "\x1b[36;1m"
_REVIEW_PROBE_WAIT_S = "1"  # not-a-parameter: 1s non-falsy bound required by peer_relay.review_call
_UNTIL_CHOICES = ("ready", "checks", "verdict", "merged", "event")
_HARNESS_CHOICES = ("auto", "agy", "claude", "codex")

ClockFn = Callable[[], float]
SleepFn = Callable[[float], None]


class ProbeError(RuntimeError):
    """Typed failure while reading GitHub, mail, or review state (fails closed)."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class MailPollResult:
    """Result of one worker-mail probe."""

    ok: bool
    delivery: dict[str, Any] | None = None
    reason: str | None = None
    detail: str | None = None


@dataclass(frozen=True)
class ReviewPollResult:
    """Result of one watched review-task probe."""

    ok: bool
    status: str
    reply: str | None = None
    result_unavailable: str | None = None
    record: dict[str, Any] | None = None
    reason: str | None = None
    detail: str | None = None


@dataclass(frozen=True)
class PRSnapshot:
    """Observed PR state from one GitHub poll."""

    number: int
    repo: str
    state: str
    merged: bool
    merge_sha: str | None
    head_sha: str
    base_ref: str
    draft: bool = False
    merge_state_status: str | None = None
    in_merge_queue: bool | None = None
    merge_queue_enabled: bool | None = None
    queue_position: int | None = None
    queue_state: str | None = None
    on_hold: bool = False


@dataclass(frozen=True)
class CheckSummary:
    """Evaluated exact-head check state."""

    state: str  # "green" | "pending" | "red" | "unknown"
    required: tuple[str, ...]
    passed_count: int
    pending: tuple[str, ...] = ()
    failed_rows: tuple[dict[str, Any], ...] = ()
    reason: str | None = None


@dataclass(frozen=True)
class VerdictSummary:
    """Evaluated exact-head verdict state from ``integration_sweep.run``."""

    state: str  # "APPROVED" | "CHANGES_REQUESTED" | "BLOCKED" | "needs-CF" | ... | "unknown"
    model: str | None = None
    family: str | None = None
    task: str | None = None
    reason: str | None = None
    detail: str | None = None
    comment_body: str | None = None
    recorded_on_github: bool = False


@dataclass
class WaitBackend:
    """Injectable I/O boundary for GitHub, mail, and review-task probes."""

    read_pr: Callable[[str, int, str | None, bool], PRSnapshot]
    read_checks: Callable[[str, str], list[dict[str, Any]]]
    read_comments: Callable[[str, int], list[dict[str, Any]]]
    read_identity: Callable[[], str]
    read_failure_detail: Callable[[str, dict[str, Any]], dict[str, Any]]
    read_merge_group_failure: Callable[[str, int, PRSnapshot], list[dict[str, Any]]]
    poll_mail: Callable[[str], MailPollResult]
    poll_review: Callable[[str, str], ReviewPollResult]
    read_pr_files: Callable[[str, int], list[dict[str, Any]]] | None = None
    mail_is_local: bool = False
    run_cache: dict[int, Any] = field(default_factory=dict)


def harness_default_timeout(
    harness: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> float:
    """Choose the default single-command timeout ceiling for the active harness."""
    env = os.environ if environ is None else environ
    selected = (harness or "auto").strip().lower()
    if selected == "auto":
        selected = env.get("LEARN_UKRAINIAN_DISPATCH_AGENT", "").strip().lower()
    return HARNESS_DEFAULT_TIMEOUTS.get(selected, DEFAULT_TIMEOUT_S)


def default_required_checks(repo: str) -> tuple[str, ...]:
    """Return required PR check names from ``fleet_repos.yaml`` when declared."""
    slug = repo.removeprefix("github.com/").strip().lower()
    if not slug:
        return ()
    try:
        raw_doc = yaml.safe_load(default_config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, RuntimeError, yaml.YAMLError):
        return ()
    repos = raw_doc.get("repos") if isinstance(raw_doc, Mapping) else None
    if not isinstance(repos, Mapping):
        return ()

    matched_key: str | None = None
    matched_entry: Mapping[str, Any] | None = None
    for key, entry in repos.items():
        if not isinstance(entry, Mapping):
            continue
        candidates = (
            str(entry.get("github") or "").strip().lower(),
            str(entry.get("alternate_github") or "").strip().lower(),
        )
        if slug in candidates:
            matched_key = str(key)
            matched_entry = entry
            break
    if matched_entry is None:
        return ()

    direct = matched_entry.get("direct_checks")
    if isinstance(direct, Mapping):
        pr_checks = direct.get("pull_request")
        if isinstance(pr_checks, Mapping) and pr_checks:
            return tuple(str(name) for name in pr_checks)
    raw_wf = matched_entry.get("required_workflow")
    workflows: tuple[str, ...] = (
        (raw_wf,)
        if isinstance(raw_wf, str)
        else tuple(str(w) for w in raw_wf)
        if isinstance(raw_wf, Sequence)
        else ()
    )
    if ".github/workflows/ci-gate.yml" in workflows:
        return ("CI Gate",)
    if matched_key == "public" and (not workflows or ".github/workflows/ci.yml" in workflows):
        return ("CI Gate",)
    return ()


def _strip_actions_prefix(raw_line: str) -> str:
    """Drop Actions job/step/BOM/timestamp prefix and ANSI escapes."""
    text = raw_line.strip().lstrip("\ufeff")
    if text.count("\t") >= 2:
        text = text.split("\t", 2)[2].strip().lstrip("\ufeff")
    # Drop leading ISO-8601 UTC timestamp added by Actions log streams.
    text = re.sub(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s+", "", text)
    text = _ANSI_ESCAPE_RE.sub("", text)
    return text.strip()


def extract_failed_test_nodes(raw_log: str) -> list[str]:
    """Extract sanitized relative pytest ``FAILED`` / ``ERROR`` node IDs."""
    cleaned = _ANSI_ESCAPE_RE.sub("", raw_log)
    nodes: list[str] = []
    for match in _PYTEST_NODE_RE.finditer(cleaned):
        identifier = match[1].partition("[")[0]
        if _PYTEST_NODE_SAFE_RE.fullmatch(identifier) and identifier not in nodes:
            nodes.append(identifier)
    return nodes


def _safe_text(raw: str, *, limit: int = _MAX_LINE_CHARS) -> str:
    """Redact and bound a display/diagnostic string safely."""
    redacted = redact_text(raw)
    return (redacted if isinstance(redacted, str) else "")[:limit]


def extract_failed_log_lines(
    raw_log: str,
    *,
    max_lines: int = _MAX_LOG_LINES,
    max_chars: int = _MAX_LOG_CHARS,
) -> list[str]:
    """Extract a concise, redacted slice of failed log lines for single-turn triage."""
    if not raw_log:
        return []
    cleaned = [
        _strip_actions_prefix(line)
        for line in raw_log.splitlines()
        if _ACTIONS_SHELL_ECHO_TOKEN not in line
    ]
    non_empty = [line for line in cleaned if line]
    if not non_empty:
        return []

    signal_lines = [line for line in non_empty if _HIGH_SIGNAL_RE.search(line)]
    chosen = signal_lines[-max_lines:] if signal_lines else non_empty[-max_lines:]

    out: list[str] = []
    total = 0
    for line in chosen:
        safe = _safe_text(line)
        if total + len(safe) > max_chars and out:
            break
        out.append(safe)
        total += len(safe) + 1
    return out


def _format_finding_location(raw: Any) -> str | None:
    if isinstance(raw, str) and raw.strip():
        return _safe_text(raw.strip())
    if isinstance(raw, Mapping):
        path = raw.get("path") or raw.get("file")
        if isinstance(path, str) and path.strip():
            start = raw.get("start_line")
            if type(start) is int:
                return _safe_text(f"{path.strip()}:{start}")
            return _safe_text(path.strip())
    return None


def _extract_json_findings(text: str) -> list[dict[str, str]]:
    """Extract structured findings from top-level JSON, fenced JSON, or a ``<details>`` reply block."""
    candidates: list[str] = [text.strip()]
    for match in re.finditer(r"```(?:json)?\s*\n(.*?)\n```", text, re.DOTALL | re.IGNORECASE):
        candidates.append(match.group(1).strip())
    for match in re.finditer(
        r"<details>\s*<summary>.*?</summary>\s*(.*?)\s*</details>", text, re.DOTALL | re.IGNORECASE
    ):
        inner = match.group(1).strip()
        if inner:
            candidates.append(inner)
            for fenced in re.finditer(r"```(?:json)?\s*\n(.*?)\n```", inner, re.DOTALL | re.IGNORECASE):
                candidates.append(fenced.group(1).strip())
    for candidate in candidates:
        if not candidate.startswith("{"):
            continue
        try:
            parsed = json_depth.loads(candidate, max_depth=_JSON_MAX_DEPTH)
        except (ValueError, RecursionError):
            continue
        if not isinstance(parsed, dict) or not isinstance(parsed.get("findings"), list):
            continue
        items: list[dict[str, str]] = []
        for entry in parsed["findings"]:
            if not isinstance(entry, dict):
                continue
            disposition = str(entry.get("disposition") or entry.get("status") or "").strip()
            if disposition.lower() in {"fixed", "resolved", "not_applicable", "withdrawn"}:
                continue
            summary = str(
                entry.get("summary")
                or entry.get("finding")
                or entry.get("title")
                or entry.get("message")
                or entry.get("description")
                or ""
            ).strip()
            if not summary:
                continue
            item: dict[str, str] = {"summary": _safe_text(summary)}
            for src_key, dst_key in (
                ("id", "id"),
                ("severity", "severity"),
                ("priority", "severity"),
                ("disposition", "disposition"),
            ):
                val = entry.get(src_key)
                if isinstance(val, str) and val.strip() and dst_key not in item:
                    item[dst_key] = _safe_text(val.strip())
            loc = _format_finding_location(entry.get("location")) or _format_finding_location(entry.get("file"))
            if loc:
                item["location"] = loc
            items.append(item)
            if len(items) >= _MAX_FINDINGS:
                break
        return items
    return []


def extract_open_findings(
    *,
    reply_text: str | None = None,
    comment_body: str | None = None,
) -> tuple[list[dict[str, str]], bool]:
    """Return ``(open_findings, findings_private)`` from a review reply and/or GitHub verdict comment."""
    findings_private = bool(comment_body and "Findings are held privately." in comment_body)

    if reply_text:
        structured = _extract_json_findings(reply_text)
        if structured:
            return structured, findings_private
        lines: list[dict[str, str]] = []
        for raw_line in reply_text.splitlines():
            line = raw_line.strip()
            if not line or _METADATA_LINE_RE.match(line):
                continue
            if _FINDING_LINE_RE.match(line):
                lines.append({"summary": _safe_text(line)})
                if len(lines) >= _MAX_FINDINGS:
                    break
        if lines:
            return lines, findings_private

    if comment_body and not findings_private:
        structured = _extract_json_findings(comment_body)
        if structured:
            return structured, False
        lines = []
        for raw_line in comment_body.splitlines():
            line = raw_line.strip()
            if not line or _METADATA_LINE_RE.match(line):
                continue
            if _FINDING_LINE_RE.match(line):
                lines.append({"summary": _safe_text(line)})
                if len(lines) >= _MAX_FINDINGS:
                    break
        if lines:
            return lines, False

    return [], findings_private


def evaluate_checks(
    check_rows: Sequence[Mapping[str, Any]],
    head: str,
    *,
    required_checks: Sequence[str] = (),
) -> CheckSummary:
    """Evaluate collapsed exact-head checks, failing closed on malformed rows or empty check sets."""
    for row in check_rows:
        if not isinstance(row, Mapping) or row.get("head_sha") != head or not isinstance(row.get("name"), str):
            return CheckSummary(
                state="unknown",
                required=tuple(required_checks),
                passed_count=0,
                reason="check_row_head_or_name_invalid",
            )

    if not check_rows:
        return CheckSummary(
            state="pending",
            required=tuple(required_checks),
            passed_count=0,
            pending=tuple(required_checks) if required_checks else ("(waiting for checks)",),
        )

    names, other = group_collapsed_by_name(project_check_runs([dict(r) for r in check_rows]))
    if other:
        return CheckSummary(
            state="unknown",
            required=tuple(required_checks),
            passed_count=0,
            reason="check_rollup_unmapped_entry",
        )

    failed_rows: list[dict[str, Any]] = []
    pending_names: list[str] = []
    passed_count = 0
    required_set = set(required_checks)

    for req_name in required_checks:
        rows = names.get(req_name, [])
        if not rows:
            pending_names.append(req_name)
            continue
        for row in rows:
            if row.get("status") != "COMPLETED":
                if req_name not in pending_names:
                    pending_names.append(req_name)
                continue
            if row.get("conclusion") != "SUCCESS":
                failed_rows.append(row)
            else:
                passed_count += 1

    for name, rows in sorted(names.items()):
        if name in required_set:
            continue
        for row in rows:
            if row.get("status") != "COMPLETED":
                if name not in pending_names:
                    pending_names.append(name)
                continue
            conclusion = row.get("conclusion")
            if not isinstance(conclusion, str) or conclusion in _FAILED_CONCLUSIONS or conclusion not in _PASSING_CONCLUSIONS:
                failed_rows.append(row)
            else:
                passed_count += 1

    if failed_rows:
        return CheckSummary(
            state="red",
            required=tuple(required_checks),
            passed_count=passed_count,
            pending=tuple(pending_names),
            failed_rows=tuple(failed_rows),
        )
    if pending_names:
        return CheckSummary(
            state="pending",
            required=tuple(required_checks),
            passed_count=passed_count,
            pending=tuple(pending_names),
        )
    return CheckSummary(
        state="green",
        required=tuple(required_checks),
        passed_count=passed_count,
    )


class _SinglePRSweepAdapter(integration_sweep.GitHubAdapter):
    """In-memory single-PR adapter so ``integration_sweep.run`` remains the sole verdict reader."""

    def __init__(
        self,
        *,
        pr: int,
        head: str,
        base_ref: str,
        login: str,
        comments: Sequence[Mapping[str, Any]],
        file_rows: Sequence[Mapping[str, Any]],
    ) -> None:
        self._pr = pr
        self._head = head
        self._base_ref = base_ref
        self._login = login
        self._comments = [dict(c) for c in comments]
        self._file_rows = [dict(f) for f in file_rows]

    def identity(self) -> str:
        return self._login

    def list_open_prs(self, _repository: str) -> list[dict[str, Any]]:
        return [
            {
                "number": self._pr,
                "isDraft": False,
                "headRefOid": self._head,
                "baseRefName": self._base_ref,
                "autoMergeRequest": None,
                "statusCheckRollup": [
                    {"name": name, "status": "COMPLETED", "conclusion": "SUCCESS"}
                    for name in integration_sweep.REQUIRED_CHECKS
                ],
                "mergeable": "MERGEABLE",
            }
        ]

    def comments(self, _repository: str, _number: int) -> list[dict[str, Any]]:
        return list(self._comments)

    def pr_file_rows(self, _repository: str, _number: int) -> list[dict[str, Any]]:
        return list(self._file_rows)

    def queue_membership(self, _repository: str, _pr: Mapping[str, Any]) -> bool:
        return False


def _extract_trusted_verdict_comment(
    comments: Sequence[Mapping[str, Any]],
    *,
    head: str,
    login: str,
    wanted_verdicts: frozenset[str],
) -> tuple[str | None, str | None, str | None, str | None]:
    """Read display metadata (model, family, task, body) from a trusted exact-head comment."""
    head_line = f"head: {head}"
    for comment in reversed(comments):
        user = comment.get("user") or comment.get("author")
        author = user.get("login") if isinstance(user, Mapping) else None
        if author != login:
            continue
        body = comment.get("body")
        if not isinstance(body, str):
            continue
        lines = [line.strip() for line in body.splitlines()]
        if head_line not in lines:
            continue
        verdict_val: str | None = None
        model_val: str | None = None
        family_val: str | None = None
        task_val: str | None = None
        for line in lines:
            if line.startswith("VERDICT:"):
                verdict_val = line.partition(":")[2].strip().upper()
            elif line.startswith("Reviewer model:"):
                model_val = line.partition(":")[2].strip() or None
            elif line.startswith("Reviewer family:"):
                family_val = line.partition(":")[2].strip() or None
            elif line.startswith("Task id:"):
                task_val = line.partition(":")[2].strip() or None
        if verdict_val in wanted_verdicts:
            return model_val, family_val, task_val, body
    return None, None, None, None


def _evaluate_verdict(
    *,
    repo: str,
    pr: int,
    head: str,
    base_ref: str,
    login: str,
    comments: Sequence[Mapping[str, Any]],
    file_rows: Sequence[Mapping[str, Any]],
) -> VerdictSummary:
    """Delegate exact-head verdict evaluation to ``integration_sweep.run``."""
    adapter = _SinglePRSweepAdapter(
        pr=pr,
        head=head,
        base_ref=base_ref,
        login=login,
        comments=comments,
        file_rows=file_rows,
    )
    reports = integration_sweep.run(adapter, repo)
    if not reports:
        return VerdictSummary(state="unknown", reason="sweep_empty_report")
    report = reports[0]
    if report.state in {"CF-unknown", "unknown"}:
        detail_txt = integration_sweep.verdict_detail(
            report.verdict_reason, report.verdict_comment, report.superseded_markers
        ).strip()
        return VerdictSummary(
            state="unknown",
            reason=report.verdict_reason or "verdict_unknown",
            detail=detail_txt,
        )
    if report.state == "CF-rejected":
        rej_state = "BLOCKED" if "BLOCKED" in report.blockers else "CHANGES_REQUESTED"
        model, family, task, body = _extract_trusted_verdict_comment(
            comments, head=head, login=login, wanted_verdicts=frozenset({rej_state})
        )
        return VerdictSummary(
            state=rej_state,
            model=model,
            family=family,
            task=task,
            comment_body=body,
            recorded_on_github=True,
        )
    if report.state == "ready":
        model, family, task, body = _extract_trusted_verdict_comment(
            comments, head=head, login=login, wanted_verdicts=frozenset({"APPROVE", "APPROVED"})
        )
        return VerdictSummary(
            state="APPROVED",
            model=model,
            family=family,
            task=task,
            comment_body=body,
            recorded_on_github=body is not None,
        )
    return VerdictSummary(state=report.state)


def _parse_json_stdout(proc: subprocess.CompletedProcess[str], *, reason: str, stream: bool = False) -> Any:
    if proc.returncode != 0:
        err = _safe_text((proc.stderr or proc.stdout or "").strip())
        raise ProbeError(reason, err or f"exit {proc.returncode}")
    raw = (proc.stdout or "").strip()
    if not raw:
        raise ProbeError(reason, "empty response")
    try:
        if stream:  # The read-only broker relays --paginate, but cannot wrap the pages with --slurp.
            pages = []
            while raw:
                page, end = json_depth.raw_decode(raw, max_depth=_JSON_MAX_DEPTH)
                pages.append(page)
                raw = raw[end:].lstrip()
            return pages
        return json_depth.loads(raw, max_depth=_JSON_MAX_DEPTH)
    except (ValueError, RecursionError) as exc:
        raise ProbeError(reason, f"invalid JSON: {type(exc).__name__}") from exc


def _normalize_slurped_list(data: Any, *, reason: str) -> list[dict[str, Any]]:
    if isinstance(data, list):
        if data and all(isinstance(page, list) for page in data):
            flattened = [item for page in data for item in page]
        else:
            flattened = data
        if all(isinstance(item, dict) for item in flattened):
            return flattened
    raise ProbeError(reason, "expected JSON list of objects")


def parse_pr_ref(raw: str) -> tuple[str, int]:
    """Parse ``OWNER/NAME#N`` into ``(repo_slug, pr_number)``."""
    text = raw.strip() if isinstance(raw, str) else ""
    match = _PR_REF_RE.fullmatch(text)
    if not match:
        raise ValueError(f"invalid PR reference {raw!r}; expected OWNER/NAME#N")
    return match.group(1), int(match.group(2))


@dataclass(frozen=True)
class ObservedPR:
    """Single-query exact-head observation of one pull request."""

    repo: str
    number: int
    state: str  # "OPEN" | "MERGED" | "CLOSED" | "unknown"
    head_sha: str | None = None
    head_ref: str | None = None
    base_ref: str | None = None
    draft: bool = False
    cross_repository: bool = False
    checks_state: str = "unknown"  # "green" | "pending" | "red" | "unknown"
    failed_checks: tuple[str, ...] = ()
    failed_check_keys: tuple[str, ...] = ()
    pending_checks: tuple[str, ...] = ()
    passed_count: int = 0
    verdict_state: str = "unknown"
    verdict_model: str | None = None
    verdict_family: str | None = None
    verdict_task: str | None = None
    in_merge_queue: bool | None = None
    merge_queue_enabled: bool | None = None
    queue_position: int | None = None
    queue_state: str | None = None
    queue_ejected_token: str | None = None
    merge_commit: str | None = None
    on_hold: bool = False
    reason: str | None = None


@dataclass(frozen=True)
class RepoPRBatch:
    """Result of one single-call GitHub read for a repository."""

    repo: str
    ok: bool
    open_prs: tuple[ObservedPR, ...] = ()
    by_number: Mapping[int, ObservedPR] = field(default_factory=dict)
    open_truncated: bool = False
    reason: str | None = None


GraphQLFn = Callable[[str, dict[str, Any]], Mapping[str, Any]]

_PR_WAIT_GQL_FRAGMENT = """
fragment PrWaitFields on PullRequest {
  number
  state
  merged
  isDraft
  isCrossRepository
  headRefName
  headRefOid
  baseRefName
  mergeStateStatus
  isInMergeQueue
  isMergeQueueEnabled
  mergeCommit { oid }
  mergeQueueEntry { position state }
  labels(first: 20) { totalCount nodes { name } }
  files(first: 100) { totalCount nodes { path changeType } }
  timelineItems(last: 5, itemTypes: [REMOVED_FROM_MERGE_QUEUE_EVENT, ADDED_TO_MERGE_QUEUE_EVENT]) {
    nodes {
      __typename
      ... on RemovedFromMergeQueueEvent { beforeCommit { oid } createdAt reason }
      ... on AddedToMergeQueueEvent { createdAt }
    }
  }
  commits(last: 1) {
    nodes {
      commit {
        oid
        statusCheckRollup {
          state
          contexts(first: 100) {
            totalCount
            pageInfo { hasNextPage }
            nodes {
              __typename
              ... on CheckRun {
                name
                status
                conclusion
                startedAt
                completedAt
                detailsUrl
                checkSuite {
                  app { slug databaseId }
                  workflowRun { databaseId workflow { databaseId name } }
                }
              }
              ... on StatusContext {
                context
                state
                createdAt
              }
            }
          }
        }
      }
    }
  }
  comments(last: 100) {
    totalCount
    pageInfo { hasPreviousPage }
    nodes {
      databaseId
      body
      author { login }
      authorAssociation
      createdAt
      updatedAt
    }
  }
}
"""


def _build_repo_prs_query(*, pr_numbers: Sequence[int], include_open: bool) -> str:
    repo_fields: list[str] = []
    if include_open:
        repo_fields.append(
            "pullRequests(states: OPEN, first: 100) { totalCount pageInfo { hasNextPage } nodes { ...PrWaitFields } }"
        )
    for num in sorted(set(pr_numbers)):
        repo_fields.append(f"p_{num}: pullRequest(number: {num}) {{ ...PrWaitFields }}")
    body = "\n    ".join(repo_fields)
    return (
        "query($owner: String!, $name: String!) {\n"
        "  viewer { login }\n"
        "  repository(owner: $owner, name: $name) {\n"
        f"    {body}\n"
        "  }\n"
        "}\n"
        + _PR_WAIT_GQL_FRAGMENT
    )


def _graphql_ejection_token(node: Mapping[str, Any], *, head_sha: str, in_merge_queue: bool | None) -> str | None:
    if in_merge_queue is True:
        return None
    timeline = node.get("timelineItems")
    items = timeline.get("nodes") if isinstance(timeline, Mapping) else None
    if not isinstance(items, list):
        return None
    ejected: str | None = None
    for item in items:
        if not isinstance(item, Mapping):
            continue
        typename = item.get("__typename")
        if typename == "RemovedFromMergeQueueEvent":
            before = item.get("beforeCommit")
            before_oid = before.get("oid") if isinstance(before, Mapping) else None
            if before_oid == head_sha:
                created_at = str(item.get("createdAt") or "")
                reason = str(item.get("reason") or "")
                ejected = f"{created_at}:{reason}".strip(":") or "removed"
        elif typename == "AddedToMergeQueueEvent":
            ejected = None
    return ejected


def _graphql_check_rows(
    node: Mapping[str, Any],
    *,
    head_sha: str,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    commits = node.get("commits")
    commit_nodes = commits.get("nodes") if isinstance(commits, Mapping) else None
    if not isinstance(commit_nodes, list) or not commit_nodes:
        return None, "head_commit_missing"
    commit_wrap = commit_nodes[-1]
    commit = commit_wrap.get("commit") if isinstance(commit_wrap, Mapping) else None
    if not isinstance(commit, Mapping) or commit.get("oid") != head_sha:
        return None, "head_commit_mismatch"
    rollup = commit.get("statusCheckRollup")
    if rollup is None:
        return [], None
    if not isinstance(rollup, Mapping):
        return None, "check_rollup_malformed"
    contexts = rollup.get("contexts")
    if not isinstance(contexts, Mapping):
        return None, "check_contexts_malformed"
    page_info = contexts.get("pageInfo")
    if isinstance(page_info, Mapping) and page_info.get("hasNextPage") is True:
        return None, "check_contexts_truncated"
    ctx_nodes = contexts.get("nodes")
    if not isinstance(ctx_nodes, list):
        return None, "check_contexts_malformed"
    rows: list[dict[str, Any]] = []
    for ctx in ctx_nodes:
        if not isinstance(ctx, Mapping):
            return None, "check_context_malformed"
        if ctx.get("__typename") != "CheckRun":
            continue
        raw_suite = ctx.get("checkSuite")
        suite: Mapping[str, Any] = raw_suite if isinstance(raw_suite, Mapping) else {}
        raw_app = suite.get("app")
        app: Mapping[str, Any] = raw_app if isinstance(raw_app, Mapping) else {}
        raw_wrun = suite.get("workflowRun")
        wrun: Mapping[str, Any] = raw_wrun if isinstance(raw_wrun, Mapping) else {}
        raw_wf = wrun.get("workflow")
        wf: Mapping[str, Any] = raw_wf if isinstance(raw_wf, Mapping) else {}
        row: dict[str, Any] = {
            "name": ctx.get("name"),
            "head_sha": head_sha,
            "status": str(ctx.get("status") or "").lower(),
            "conclusion": str(ctx.get("conclusion") or "").lower() if ctx.get("conclusion") else None,
            "started_at": ctx.get("startedAt"),
            "completed_at": ctx.get("completedAt"),
            "details_url": ctx.get("detailsUrl"),
            "app": {"slug": app.get("slug"), "id": app.get("databaseId")} if app else {},
        }
        wf_id = wf.get("databaseId")
        if type(wf_id) is int and wf_id > 0:
            row["workflowId"] = wf_id
        wf_name = wf.get("name")
        if isinstance(wf_name, str) and wf_name:
            row["workflowName"] = wf_name
        rows.append(row)
    return rows, None


def _parse_graphql_pr_node(
    repo: str,
    node: Mapping[str, Any],
    *,
    login: str | None,
    required_checks: Sequence[str],
) -> ObservedPR:
    number = node.get("number")
    if type(number) is not int or number <= 0:
        return ObservedPR(repo=repo, number=0, state="unknown", reason="pr_number_invalid")
    head_sha = node.get("headRefOid")
    base_ref = node.get("baseRefName")
    state_raw = node.get("state")
    if (
        not isinstance(head_sha, str)
        or not _SHA_RE.fullmatch(head_sha)
        or not isinstance(base_ref, str)
        or not base_ref.strip()
        or not isinstance(state_raw, str)
    ):
        return ObservedPR(repo=repo, number=number, state="unknown", reason="pr_payload_malformed")

    merged = bool(node.get("merged")) or state_raw.upper() == "MERGED"
    state = "MERGED" if merged else state_raw.upper()
    merge_commit_obj = node.get("mergeCommit")
    merge_sha_raw = merge_commit_obj.get("oid") if isinstance(merge_commit_obj, Mapping) else None
    merge_commit = merge_sha_raw if merged and isinstance(merge_sha_raw, str) and _SHA_RE.fullmatch(merge_sha_raw) else None
    head_ref = str(node["headRefName"]) if isinstance(node.get("headRefName"), str) else None
    draft = bool(node.get("isDraft"))
    is_cross_repo = bool(node.get("isCrossRepository"))
    in_merge_queue = node.get("isInMergeQueue") if isinstance(node.get("isInMergeQueue"), bool) else None
    mq_enabled = node.get("isMergeQueueEnabled") if isinstance(node.get("isMergeQueueEnabled"), bool) else None
    mq_entry = node.get("mergeQueueEntry")
    queue_position = (
        mq_entry.get("position")
        if isinstance(mq_entry, Mapping) and type(mq_entry.get("position")) is int
        else None
    )
    queue_state = (
        str(mq_entry["state"])
        if isinstance(mq_entry, Mapping) and isinstance(mq_entry.get("state"), str)
        else None
    )
    labels_obj = node.get("labels")
    label_nodes = labels_obj.get("nodes") if isinstance(labels_obj, Mapping) else []
    on_hold = bool(_pr_on_hold({"labels": label_nodes if isinstance(label_nodes, list) else []}))
    ejected_token = _graphql_ejection_token(node, head_sha=head_sha, in_merge_queue=in_merge_queue)

    if state != "OPEN":
        return ObservedPR(
            repo=repo,
            number=number,
            state=state,
            head_sha=head_sha,
            head_ref=head_ref,
            base_ref=base_ref,
            draft=draft,
            cross_repository=is_cross_repo,
            checks_state="none",
            verdict_state="none",
            in_merge_queue=False,
            merge_queue_enabled=mq_enabled,
            merge_commit=merge_commit,
            on_hold=on_hold,
        )

    check_rows, check_err = _graphql_check_rows(node, head_sha=head_sha)
    if check_err is not None or check_rows is None:
        check_summary = CheckSummary(
            state="unknown",
            required=tuple(required_checks),
            passed_count=0,
            reason=check_err or "checks_unavailable",
        )
    else:
        check_summary = evaluate_checks(check_rows, head_sha, required_checks=required_checks)

    verdict_summary: VerdictSummary
    comments_obj = node.get("comments")
    comments_page = comments_obj.get("pageInfo") if isinstance(comments_obj, Mapping) else None
    comments_nodes = comments_obj.get("nodes") if isinstance(comments_obj, Mapping) else None
    if (
        not login
        or not isinstance(comments_nodes, list)
        or (isinstance(comments_page, Mapping) and comments_page.get("hasPreviousPage") is True)
    ):
        verdict_summary = VerdictSummary(state="unknown", reason="verdict_comments_unavailable")
    else:
        files_obj = node.get("files")
        files_nodes = files_obj.get("nodes") if isinstance(files_obj, Mapping) else None
        files_total = files_obj.get("totalCount") if isinstance(files_obj, Mapping) else None
        files_missing = not isinstance(files_nodes, list)
        files_truncated = (
            isinstance(files_nodes, list) and type(files_total) is int and files_total > len(files_nodes)
        )
        has_rename = isinstance(files_nodes, list) and any(
            isinstance(item, Mapping) and str(item.get("changeType") or "").upper() == "RENAMED"
            for item in files_nodes
        )
        ukrainian_repo = integration_sweep._repository_ukrainian_quorum_applies(repo)
        if (files_missing or files_truncated or has_rename) and ukrainian_repo is not False:
            verdict_summary = VerdictSummary(state="unknown", reason="pr_files_incomplete")
        else:
            file_rows: list[dict[str, Any]] = []
            if isinstance(files_nodes, list):
                for item in files_nodes:
                    if isinstance(item, Mapping) and isinstance(item.get("path"), str) and item["path"]:
                        file_rows.append({"filename": item["path"], "status": "modified"})
            if not file_rows or files_truncated:
                file_rows.append({"filename": "lu_machinery/orchestration/pr_wait.py", "status": "modified"})
            verdict_summary = _evaluate_verdict(
                repo=repo,
                pr=number,
                head=head_sha,
                base_ref=base_ref,
                login=login,
                comments=comments_nodes,
                file_rows=file_rows,
            )

    failed_check_keys = tuple(
        f"{r.get('name') or ''}@{r.get('completed_at') or r.get('details_url') or r.get('started_at') or ''}"
        for r in check_summary.failed_rows
        if r.get("name")
    )
    reason = check_summary.reason or (verdict_summary.reason if verdict_summary.state == "unknown" else None)
    return ObservedPR(
        repo=repo,
        number=number,
        state=state,
        head_sha=head_sha,
        head_ref=head_ref,
        base_ref=base_ref,
        draft=draft,
        cross_repository=is_cross_repo,
        checks_state=check_summary.state,
        failed_checks=tuple(str(r.get("name") or "") for r in check_summary.failed_rows if r.get("name")),
        failed_check_keys=failed_check_keys,
        pending_checks=check_summary.pending,
        passed_count=check_summary.passed_count,
        verdict_state=verdict_summary.state,
        verdict_model=verdict_summary.model,
        verdict_family=verdict_summary.family,
        verdict_task=verdict_summary.task,
        in_merge_queue=in_merge_queue,
        merge_queue_enabled=mq_enabled,
        queue_position=queue_position,
        queue_state=queue_state,
        queue_ejected_token=ejected_token,
        merge_commit=merge_commit,
        on_hold=on_hold,
        reason=reason,
    )


def _default_graphql(query: str, variables: dict[str, Any], *, cwd: Path | None = None) -> Mapping[str, Any]:
    result = github_client.GitHubClient(cwd=cwd).request(
        "POST",
        "graphql",
        payload={"query": query, "variables": variables},
        fresh=True,
        timeout=_SUBPROCESS_TIMEOUT_S,
    )
    errors = (
        result.value.get("errors")
        if isinstance(result.value, Mapping) and result.reason == "graphql_errors"
        else None
    )
    absent_only = (
        isinstance(errors, list)
        and bool(errors)
        and all(isinstance(row, Mapping) and row.get("type") == "NOT_FOUND" for row in errors)
    )
    if absent_only and isinstance(result.value, Mapping):
        return result.value
    try:
        document = result.require_fresh()
    except github_client.GitHubRateLimited as exc:
        raise ProbeError("github_rate_limited", _safe_text(str(exc))) from exc
    except (RuntimeError, OSError, ValueError) as exc:
        raise ProbeError("github_unavailable", _safe_text(str(exc))) from exc
    if not isinstance(document, Mapping):
        raise ProbeError("github_unavailable", "GraphQL document is not an object")
    return document


def read_repo_pull_requests(
    repo: str,
    *,
    pr_numbers: Sequence[int] = (),
    include_open: bool = True,
    verdict_login: str | None = None,
    required_checks: Sequence[str] | None = None,
    cwd: Path | None = None,
    graphql_fn: GraphQLFn | None = None,
) -> RepoPRBatch:
    """Read open PRs and/or named PR numbers for one repository in a single GraphQL call."""
    slug = repo.removeprefix("github.com/").strip()
    match = _REPO_SLUG_RE.fullmatch(slug)
    if not match:
        return RepoPRBatch(repo=repo, ok=False, reason="invalid_repository")
    numbers = sorted({num for num in pr_numbers if type(num) is int and num > 0})
    if not include_open and not numbers:
        return RepoPRBatch(repo=slug, ok=True)

    owner, name = match.group(1), match.group(2)
    query = _build_repo_prs_query(pr_numbers=numbers, include_open=include_open)
    variables = {"owner": owner, "name": name}
    try:
        document = (
            graphql_fn(query, variables)
            if graphql_fn is not None
            else _default_graphql(query, variables, cwd=cwd)
        )
    except ProbeError as exc:
        return RepoPRBatch(repo=slug, ok=False, reason=exc.reason)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
        return RepoPRBatch(repo=slug, ok=False, reason=f"github_unavailable:{type(exc).__name__}")

    if not isinstance(document, Mapping):
        return RepoPRBatch(repo=slug, ok=False, reason="github_malformed_response")
    errors = document.get("errors")
    if isinstance(errors, list) and errors:
        absent_only = all(isinstance(row, Mapping) and row.get("type") == "NOT_FOUND" for row in errors)
        if not absent_only:
            return RepoPRBatch(repo=slug, ok=False, reason="github_graphql_error")
    data = document.get("data")
    repo_node = data.get("repository") if isinstance(data, Mapping) else None
    if not isinstance(repo_node, Mapping):
        return RepoPRBatch(repo=slug, ok=False, reason="github_repository_unavailable")

    viewer = data.get("viewer") if isinstance(data, Mapping) else None
    resolved_login = verdict_login or (
        str(viewer["login"]).strip()
        if isinstance(viewer, Mapping) and isinstance(viewer.get("login"), str) and viewer["login"].strip()
        else None
    )
    resolved_required = tuple(required_checks) if required_checks is not None else default_required_checks(slug)

    by_number: dict[int, ObservedPR] = {}
    open_list: list[ObservedPR] = []
    open_truncated = False

    if include_open:
        open_conn = repo_node.get("pullRequests")
        if not isinstance(open_conn, Mapping) or not isinstance(open_conn.get("nodes"), list):
            return RepoPRBatch(repo=slug, ok=False, reason="github_open_prs_malformed")
        page_info = open_conn.get("pageInfo")
        total = open_conn.get("totalCount")
        nodes = open_conn["nodes"]
        if (isinstance(page_info, Mapping) and page_info.get("hasNextPage") is True) or (
            type(total) is int and total > len(nodes)
        ):
            open_truncated = True
        for raw_node in nodes:
            if not isinstance(raw_node, Mapping):
                continue
            obs = _parse_graphql_pr_node(slug, raw_node, login=resolved_login, required_checks=resolved_required)
            if obs.number > 0:
                by_number[obs.number] = obs
                if obs.state == "OPEN":
                    open_list.append(obs)

    for num in numbers:
        raw_node = repo_node.get(f"p_{num}")
        if raw_node is None:
            by_number.setdefault(num, ObservedPR(repo=slug, number=num, state="unknown", reason="pr_not_found"))
            continue
        if not isinstance(raw_node, Mapping):
            by_number[num] = ObservedPR(repo=slug, number=num, state="unknown", reason="pr_payload_malformed")
            continue
        obs = _parse_graphql_pr_node(slug, raw_node, login=resolved_login, required_checks=resolved_required)
        by_number[num] = obs

    return RepoPRBatch(
        repo=slug,
        ok=True,
        open_prs=tuple(open_list),
        by_number=by_number,
        open_truncated=open_truncated,
    )


def complete_check_runs(pages: Any) -> list[dict[str, Any]] | None:
    """Validate the publisher's paginated checks, counting overlapping runs only once."""
    if not isinstance(pages, list):
        return None
    totals: set[int] = set()
    by_id: dict[int, dict[str, Any]] = {}
    for page in pages:
        if not isinstance(page, dict) or type(page.get("total_count")) is not int or not isinstance(page.get("check_runs"), list):
            return None
        totals.add(page["total_count"])
        for row in page["check_runs"]:
            if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= 0:
                return None
            by_id[row["id"]] = row
    return list(by_id.values()) if totals == {len(by_id)} else None


class _LiveGitHubAdapter:
    """Live GitHub reader backed by ``lu_machinery.publish.github.read`` and ``github_client``."""

    def __init__(self, *, cwd: Path | None = None, verdict_login: str | None = None) -> None:
        self._cwd = cwd or Path.cwd()
        self._verdict_login = verdict_login
        self._run_cache: dict[int, Any] = {}

    def _read_json(self, operation: str, *, reason: str, **fields: Any) -> Any:
        try:
            proc = publish_read(
                operation,
                cwd=self._cwd,
                capture_output=True,
                text=True,
                timeout=_SUBPROCESS_TIMEOUT_S,
                check=False,
                **fields,
            )
        except (OSError, subprocess.SubprocessError, PublishBlocked, ValueError, RuntimeError) as exc:
            raise ProbeError(reason, _safe_text(str(exc))) from exc
        return _parse_json_stdout(proc, reason=reason, stream=bool(fields.get("paginate") and not fields.get("slurp")))

    def read_identity(self) -> str:
        if self._verdict_login:
            return self._verdict_login
        data = self._read_json("identity", reason="github_identity_unavailable")
        login = data.get("login") if isinstance(data, dict) else None
        if not isinstance(login, str) or not login.strip():
            raise ProbeError("github_identity_unavailable", "authenticated login missing")
        self._verdict_login = login.strip()
        return self._verdict_login

    def read_pr(self, repo: str, pr: int, base: str | None, include_queue: bool) -> PRSnapshot:
        pull = self._read_json("pull", reason="github_pr_unavailable", repo=repo, number=pr)
        if not isinstance(pull, dict):
            raise ProbeError("github_pr_unavailable", "PR payload not an object")
        head_obj = pull.get("head")
        base_obj = pull.get("base")
        head_sha = head_obj.get("sha") if isinstance(head_obj, dict) else None
        base_ref = base_obj.get("ref") if isinstance(base_obj, dict) else None
        state_raw = pull.get("state")
        if (
            not isinstance(head_sha, str)
            or not _SHA_RE.fullmatch(head_sha)
            or not isinstance(base_ref, str)
            or not base_ref.strip()
            or not isinstance(state_raw, str)
        ):
            raise ProbeError("github_pr_unavailable", "PR head/base/state missing")

        merged = bool(pull.get("merged"))
        state = "MERGED" if merged else state_raw.upper()
        merge_sha = pull.get("merge_commit_sha") if merged and isinstance(pull.get("merge_commit_sha"), str) else None
        labels = pull.get("labels") if isinstance(pull.get("labels"), list) else []
        is_in_mq: bool | None = None
        is_mq_enabled: bool | None = None
        queue_position: int | None = None
        queue_state: str | None = None
        merge_state_status = (
            str(pull["mergeable_state"]).upper() if isinstance(pull.get("mergeable_state"), str) else None
        )

        if include_queue and state == "OPEN":
            qdata = self._read_json(
                "queue-status",
                reason="github_queue_status_unavailable",
                repo=repo,
                number=pr,
                branch=base or base_ref,
            )
            if not isinstance(qdata, dict) or qdata.get("errors"):
                raise ProbeError("github_queue_status_unavailable", "GraphQL queue-status error")
            pr_node = ((qdata.get("data") or {}).get("repository") or {}).get("pullRequest")
            if not isinstance(pr_node, dict):
                raise ProbeError("github_queue_status_unavailable", "GraphQL pullRequest missing")
            if pr_node.get("merged") or str(pr_node.get("state") or "").upper() == "MERGED":
                merged = True
                state = "MERGED"
                if merge_sha is None:
                    refreshed = self._read_json("pull", reason="github_pr_unavailable", repo=repo, number=pr)
                    if isinstance(refreshed, dict) and isinstance(refreshed.get("merge_commit_sha"), str):
                        merge_sha = refreshed["merge_commit_sha"]
            elif str(pr_node.get("state") or "").upper() == "CLOSED":
                state = "CLOSED"
            q_head = pr_node.get("headRefOid")
            if isinstance(q_head, str) and _SHA_RE.fullmatch(q_head):
                head_sha = q_head
            if isinstance(pr_node.get("mergeStateStatus"), str):
                merge_state_status = pr_node["mergeStateStatus"]
            if isinstance(pr_node.get("isInMergeQueue"), bool):
                is_in_mq = pr_node["isInMergeQueue"]
            if isinstance(pr_node.get("isMergeQueueEnabled"), bool):
                is_mq_enabled = pr_node["isMergeQueueEnabled"]
            entry = pr_node.get("mergeQueueEntry")
            if isinstance(entry, dict):
                pos = entry.get("position")
                queue_position = pos if type(pos) is int else None
                queue_state = str(entry["state"]) if isinstance(entry.get("state"), str) else None

        return PRSnapshot(
            number=pr,
            repo=repo,
            state=state,
            merged=merged,
            merge_sha=merge_sha,
            head_sha=head_sha,
            base_ref=base_ref,
            draft=bool(pull.get("draft")),
            merge_state_status=merge_state_status,
            in_merge_queue=is_in_mq,
            merge_queue_enabled=is_mq_enabled,
            queue_position=queue_position,
            queue_state=queue_state,
            on_hold=bool(_pr_on_hold({"labels": labels})),
        )

    def _read_head_runs(self, repo: str, head: str) -> None:
        pages = self._read_json(
            "head-runs", reason="github_checks_unavailable", repo=repo, sha=head, paginate=True, slurp=True
        )
        if not isinstance(pages, list):
            raise ProbeError("github_checks_unavailable", "head-runs payload not a list")
        for page in pages:
            runs = page.get("workflow_runs") if isinstance(page, dict) else None
            if not isinstance(runs, list):
                raise ProbeError("github_checks_unavailable", "workflow_runs page malformed")
            for run in runs:
                if isinstance(run, dict) and type(run.get("id")) is int:
                    self._run_cache[run["id"]] = run

    def _get_run(self, repo: str, run_id: int) -> Any:
        if run_id not in self._run_cache:
            self._run_cache[run_id] = self._read_json(
                "run", reason="github_checks_unavailable", repo=repo, number=run_id
            )
        return self._run_cache[run_id]

    def read_checks(self, repo: str, head: str) -> list[dict[str, Any]]:
        pages = self._read_json(
            "checks", reason="github_checks_unavailable", repo=repo, sha=head,
            paginate=True, slurp=not os.environ.get("LU_WRITE_BOUNDARY_BROKER"),
        )
        if (checks := complete_check_runs(pages)) is None:
            raise ProbeError("github_checks_unavailable", "check-runs page incomplete")
        repo_slug = repo.removeprefix("github.com/")
        located = {actions_run_id(row, repo_slug) for row in checks} - {None}
        if not located <= self._run_cache.keys():
            with contextlib.suppress(ProbeError):
                self._read_head_runs(repo, head)
        bound = bind_workflow_runs(
            checks, head, repo_slug, lambda rid: self._get_run(repo, rid)
        )
        if bound is None:
            raise ProbeError("check_workflow_provenance_unknown", "could not bind check workflow provenance")
        return bound

    def read_comments(self, repo: str, pr: int) -> list[dict[str, Any]]:
        data = self._read_json(
            "comments", reason="github_verdict_unavailable", repo=repo, number=pr, paginate=True, slurp=True
        )
        return _normalize_slurped_list(data, reason="github_verdict_unavailable")

    def read_pr_files(self, repo: str, pr: int) -> list[dict[str, Any]]:
        data = self._read_json(
            "pr-files", reason="github_pr_files_unavailable", repo=repo, number=pr, paginate=True, slurp=True
        )
        return _normalize_slurped_list(data, reason="github_pr_files_unavailable")

    def _fetch_job_failed_log(self, repo: str, job_id: int) -> tuple[str | None, str | None]:
        """Fetch one completed job's log via the per-job REST endpoint (works while sibling jobs still run)."""
        repo_slug = repo.removeprefix("github.com/")
        endpoint = f"repos/{repo_slug}/actions/jobs/{job_id}/logs"
        commands = (
            ["gh", "api", endpoint, "--allow-escape-sequences"],
            ["gh", "api", endpoint],
        )
        last_err: str | None = None
        for idx, cmd in enumerate(commands):
            try:
                proc = github_client.run(
                    cmd,
                    cwd=self._cwd,
                    capture_output=True,
                    text=True,
                    timeout=_LOG_FETCH_TIMEOUT_S,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
                return None, _safe_text(str(exc))
            if proc.returncode == 0:
                if proc.stdout:
                    return proc.stdout, None
                last_err = "empty job log response"
                continue
            err = _safe_text((proc.stderr or proc.stdout or "").strip())
            last_err = err or f"gh api job logs exit {proc.returncode}"
            if idx == 0 and "unknown flag" in (proc.stderr or "").lower():
                continue
            return None, last_err
        return None, last_err

    def _fetch_annotations(self, repo: str, check_run_id: int) -> list[dict[str, Any]]:
        try:
            proc = publish_read(
                "check-annotations",
                repo=repo,
                number=check_run_id,
                cwd=self._cwd,
                capture_output=True,
                text=True,
                timeout=_LOG_FETCH_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.SubprocessError, PublishBlocked, ValueError, RuntimeError, RecursionError):
            return []
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            return []
        text = proc.stdout
        rows: list[dict[str, Any]] = []
        pos = 0
        try:
            while (pos := len(text) - len(text[pos:].lstrip())) < len(text):
                page, pos = json_depth.raw_decode(text, pos, max_depth=_JSON_MAX_DEPTH)
                if isinstance(page, list):
                    for item in page:
                        if isinstance(item, dict):
                            rows.append({
                                "path": str(item.get("path") or ""),
                                "line": item.get("line"),
                                "level": str(item.get("level") or ""),
                                "message": _safe_text(str(item.get("message") or "")),
                            })
                            if len(rows) >= _MAX_ANNOTATIONS:
                                return rows
        except (ValueError, RecursionError):
            return rows
        return rows

    def read_failure_detail(self, repo: str, row: dict[str, Any]) -> dict[str, Any]:
        repo_slug = repo.removeprefix("github.com/")
        name = str(row.get("name") or "")
        conclusion = str(row.get("conclusion") or "").upper()
        check_run_id = row.get("id") if type(row.get("id")) is int else None
        run_id = actions_run_id(row, repo_slug)
        detail: dict[str, Any] = {
            "name": name,
            "conclusion": conclusion,
            "run_id": run_id,
            "check_run_id": check_run_id,
            "failed_tests": [],
            "log_lines": [],
        }

        raw_log: str | None = None
        log_error: str | None = None
        if run_id is not None and check_run_id is not None:
            raw_log, log_error = self._fetch_job_failed_log(repo, check_run_id)
        elif run_id is not None:
            try:
                jobs_data = self._read_json("jobs", reason="github_jobs_unavailable", repo=repo, number=run_id)
                jobs = jobs_data.get("jobs") if isinstance(jobs_data, dict) else None
                if isinstance(jobs, list):
                    for job in jobs:
                        if not isinstance(job, dict) or type(job.get("id")) is not int:
                            continue
                        if str(job.get("conclusion") or "").upper() in _FAILED_CONCLUSIONS:
                            raw_log, log_error = self._fetch_job_failed_log(repo, job["id"])
                            if raw_log:
                                break
            except ProbeError as exc:
                log_error = exc.detail

        if raw_log:
            detail["failed_tests"] = extract_failed_test_nodes(raw_log)
            detail["log_lines"] = extract_failed_log_lines(raw_log)
        elif log_error:
            detail["log_unavailable"] = log_error

        if not detail["log_lines"] and check_run_id is not None:
            annotations = self._fetch_annotations(repo, check_run_id)
            if annotations:
                detail["annotations"] = annotations
        return detail

    def read_merge_group_failure(self, repo: str, pr: int, _snapshot: PRSnapshot) -> list[dict[str, Any]]:
        """Best-effort fetch of the latest failed ``merge_group`` jobs for an ejected PR."""
        repo_slug = repo.removeprefix("github.com/")
        try:
            proc = github_client.run(
                ["gh", "api", f"repos/{repo_slug}/actions/runs?event=merge_group&per_page=30"],
                cwd=self._cwd,
                capture_output=True,
                text=True,
                timeout=_LOG_FETCH_TIMEOUT_S,
                check=False,
            )
            if proc.returncode != 0 or not (proc.stdout or "").strip():
                return []
            payload = json_depth.loads(proc.stdout, max_depth=_JSON_MAX_DEPTH)
        except (OSError, subprocess.SubprocessError, PublishBlocked, ValueError, RuntimeError, RecursionError):
            return []
        runs = payload.get("workflow_runs") if isinstance(payload, dict) else None
        if not isinstance(runs, list):
            return []
        matching = [
            run
            for run in runs
            if isinstance(run, dict)
            and extract_pr_number(str(run.get("head_branch") or "")) == pr
            and str(run.get("conclusion") or "").upper() in _FAILED_CONCLUSIONS
            and type(run.get("id")) is int
        ]
        if not matching:
            return []
        matching.sort(key=lambda r: (str(r.get("created_at") or ""), int(r["id"])), reverse=True)
        run_id = int(matching[0]["id"])
        try:
            jobs_data = self._read_json("jobs", reason="github_jobs_unavailable", repo=repo, number=run_id)
        except ProbeError:
            return []
        jobs = jobs_data.get("jobs") if isinstance(jobs_data, dict) else None
        if not isinstance(jobs, list):
            return []
        failures: list[dict[str, Any]] = []
        for job in jobs:
            if not isinstance(job, dict) or type(job.get("id")) is not int:
                continue
            conclusion = str(job.get("conclusion") or "").upper()
            if conclusion not in _FAILED_CONCLUSIONS:
                continue
            raw_log, log_error = self._fetch_job_failed_log(repo, job["id"])
            entry: dict[str, Any] = {
                "name": str(job.get("name") or ""),
                "conclusion": conclusion,
                "run_id": run_id,
                "check_run_id": job["id"],
                "failed_tests": extract_failed_test_nodes(raw_log) if raw_log else [],
                "log_lines": extract_failed_log_lines(raw_log) if raw_log else [],
            }
            if not raw_log and log_error:
                entry["log_unavailable"] = log_error
            failures.append(entry)
            if len(failures) >= _MAX_FAILED_CHECKS:
                break
        return failures


def _is_relayed_or_brokered(environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return bool(env.get("LU_FLEET_COMMS_RELAY") or env.get("LU_WRITE_BOUNDARY_BROKER"))


def _poll_mail_relayed(task_id: str) -> MailPollResult:
    """Receive one delivery through ``lu_machinery.fleet_comms`` (relay or broker safe)."""
    cmd = [
        sys.executable,
        "-I",
        "-m",
        "lu_machinery.fleet_comms",
        "deliveries",
        "receive",
        "--recipient",
        task_id,
        "--worker-id",
        task_id,
    ]
    try:
        proc = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return MailPollResult(ok=False, reason="mail_receive_timeout", detail="fleet_comms receive timed out")
    except OSError as exc:
        return MailPollResult(ok=False, reason="mail_receive_exec_error", detail=type(exc).__name__)
    if proc.returncode != 0:
        detail = _safe_text((proc.stderr or proc.stdout or "").strip())
        return MailPollResult(ok=False, reason="mail_unavailable", detail=detail or f"exit {proc.returncode}")
    try:
        data = json_depth.loads((proc.stdout or "").strip(), max_depth=_JSON_MAX_DEPTH)
    except (ValueError, RecursionError):
        return MailPollResult(ok=False, reason="mail_malformed_response", detail="invalid JSON from deliveries receive")
    if not isinstance(data, dict) or "delivery" not in data:
        return MailPollResult(ok=False, reason="mail_malformed_response", detail="missing delivery key")
    delivery = data["delivery"]
    if delivery is None:
        return MailPollResult(ok=True, delivery=None)
    if not isinstance(delivery, dict):
        return MailPollResult(ok=False, reason="mail_malformed_response", detail="delivery is not an object")
    if delivery.get("kind") == "delivery-error":
        return MailPollResult(
            ok=False,
            delivery=delivery,
            reason="mail_delivery_error",
            detail=str(delivery.get("reason_code") or delivery.get("delivery_id") or "delivery-error"),
        )
    if "waiting" in data and "waiting" not in delivery:
        delivery = {**delivery, "waiting": data["waiting"]}
    return MailPollResult(ok=True, delivery=delivery)


def _poll_mail_local(task_id: str, *, plane_root: Path | None = None) -> MailPollResult:
    """Read-only peek on local Fleet authority; claim with body only when mail is waiting."""
    try:
        resolved_root = (
            validate_plane_root(plane_root) if plane_root is not None else validate_plane_root(default_plane_root())
        )
    except PlaneRootAnchorError as exc:
        return MailPollResult(ok=False, reason=str(exc), detail="plane root invalid")

    snapshot = pending_delivery_snapshot(task_id, root=resolved_root, limit=1)
    if snapshot["probe"] != "ok":
        return MailPollResult(
            ok=False,
            reason=str(snapshot.get("reason") or "mail_store_unavailable"),
            detail="pending delivery probe failed",
        )
    if not snapshot["count"]:
        return MailPollResult(ok=True, delivery=None)

    try:
        with AuthorityService(root=resolved_root) as service:
            lease = service.claim_next_delivery(task_id, task_id, resume_owned=True)
            if lease is None:
                # Leased to another consumer right now: avoid spinning.
                return MailPollResult(ok=True, delivery=None)
            delivery = lease.delivery
            body = service.read_delivery_body(
                delivery.delivery_id, worker_id=task_id, fence_token=lease.fence_token
            )
            message = service.get_message(delivery.message_id)
            payload: dict[str, Any] = {
                "delivery_id": delivery.delivery_id,
                "message_id": delivery.message_id,
                "recipient": delivery.recipient,
                "sender": message.sender,
                "kind": message.kind,
                "fence_token": lease.fence_token,
                "lease_expires_at": delivery.lease_expires_at,
                "waiting": lease.waiting,
                "body": body,
            }
            if message.kind == "delivery-error":
                return MailPollResult(
                    ok=False,
                    delivery=payload,
                    reason="mail_delivery_error",
                    detail=delivery.delivery_id,
                )
            return MailPollResult(ok=True, delivery=payload)
    except (AuthorityServiceError, ArtifactStoreError, OSError, sqlite3.Error) as exc:
        return MailPollResult(ok=False, reason="mail_unavailable", detail=type(exc).__name__)


def _poll_review_task_live(task_id: str, run_nonce: str) -> ReviewPollResult:
    """Non-blocking probe of one review dispatch via ``lu_machinery.dispatch wait --timeout 1 --reply``."""
    cmd = [
        sys.executable,
        "-I",
        "-m",
        "lu_machinery.dispatch",
        "wait",
        task_id,
        "--run-nonce",
        run_nonce,
        "--timeout",
        _REVIEW_PROBE_WAIT_S,
        "--reply",
    ]
    try:
        proc = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return ReviewPollResult(ok=False, status="unknown", reason="review_probe_timeout")
    except OSError as exc:
        return ReviewPollResult(ok=False, status="unknown", reason="review_probe_exec_error", detail=type(exc).__name__)

    if proc.returncode == EXIT_STILL_WAITING:
        return ReviewPollResult(ok=True, status="running")
    if proc.returncode not in (0, 1):
        detail = _safe_text((proc.stderr or proc.stdout or "").strip())
        return ReviewPollResult(ok=False, status="unknown", reason="review_probe_failed", detail=detail)
    try:
        data = json_depth.loads((proc.stdout or "").strip(), max_depth=_JSON_MAX_DEPTH)
    except (ValueError, RecursionError):
        return ReviewPollResult(ok=False, status="unknown", reason="review_probe_malformed")
    if not isinstance(data, dict):
        return ReviewPollResult(ok=False, status="unknown", reason="review_probe_malformed")
    status = str(data.get("status") or ("done" if proc.returncode == 0 else "failed"))
    reply = data.get("result") if isinstance(data.get("result"), str) else None
    result_unavailable = (
        data.get("result_unavailable") if isinstance(data.get("result_unavailable"), str) else None
    )
    return ReviewPollResult(
        ok=True,
        status=status,
        reply=reply,
        result_unavailable=result_unavailable,
        record=data,
    )


def _live_backend(
    *,
    plane_root: Path | None = None,
    verdict_login: str | None = None,
    cwd: Path | None = None,
) -> WaitBackend:
    gh = _LiveGitHubAdapter(cwd=cwd, verdict_login=verdict_login)
    relayed = _is_relayed_or_brokered() and plane_root is None
    return WaitBackend(
        read_pr=gh.read_pr,
        read_checks=gh.read_checks,
        read_comments=gh.read_comments,
        read_identity=gh.read_identity,
        read_failure_detail=gh.read_failure_detail,
        read_merge_group_failure=gh.read_merge_group_failure,
        poll_mail=_poll_mail_relayed if relayed else lambda tid: _poll_mail_local(tid, plane_root=plane_root),
        poll_review=_poll_review_task_live,
        read_pr_files=gh.read_pr_files,
        mail_is_local=not relayed,
    )


def _normalize_reply_verdict(reply_text: str | None) -> str | None:
    if not reply_text:
        return None
    stripped = reply_text.strip()
    if stripped.startswith("{"):
        try:
            parsed = json_depth.loads(stripped, max_depth=_JSON_MAX_DEPTH)
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, dict) and isinstance(parsed.get("overall"), dict):
            correctness = str(parsed["overall"].get("correctness") or "").strip().lower()
            if correctness == "correct":
                return "APPROVED"
            if correctness == "incorrect":
                return "CHANGES_REQUESTED"
            if correctness == "uncertain":
                return "BLOCKED"
    try:
        verdicts = recognized_verdicts(reply_text)
    except (ValueError, RuntimeError, RecursionError):
        return None
    if not verdicts:
        return None
    last = verdicts[-1].upper()
    if last in {"APPROVE", "APPROVED"}:
        return "APPROVED"
    if last in {"REQUEST_CHANGES", "CHANGES_REQUESTED"}:
        return "CHANGES_REQUESTED"
    if last == "BLOCKED":
        return "BLOCKED"
    return None


def _base_payload(
    *,
    event: str,
    summary: str,
    pr: int | None,
    repo: str | None,
    head_sha: str | None,
    elapsed_seconds: float,
    polls: int,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "event": event,
        "summary": summary,
        "elapsed_seconds": round(max(0.0, elapsed_seconds), 2),
        "polls": polls,
    }
    if pr is not None:
        payload["pr"] = pr
    if repo is not None:
        payload["repo"] = repo
    if head_sha is not None:
        payload["head_sha"] = head_sha
    if extra:
        payload.update(extra)
    return payload


def _sleep_with_local_mail(
    seconds: float,
    *,
    task_id: str | None,
    backend: WaitBackend,
    clock: ClockFn,
    sleep_fn: SleepFn,
    local_mail_slice_s: float,
) -> MailPollResult | None:
    """Sleep up to ``seconds``, checking local mail in short slices with zero GitHub calls."""
    if seconds <= 0:
        return None
    if not task_id or not backend.mail_is_local:
        sleep_fn(seconds)
        return None
    until = clock() + seconds
    while True:
        remaining = until - clock()
        if remaining <= 0:
            return None
        sleep_fn(min(local_mail_slice_s, remaining))
        if clock() >= until:
            return None
        mail = backend.poll_mail(task_id)
        if not mail.ok or mail.delivery is not None:
            return mail


def _mail_wake_payload(
    mail: MailPollResult,
    *,
    pr: int | None,
    repo: str | None,
    head_sha: str | None,
    elapsed_seconds: float,
    polls: int,
) -> tuple[dict[str, Any], int]:
    if not mail.ok:
        return (
            _base_payload(
                event="unknown",
                summary=f"mail unreadable ({mail.reason or 'mail_unavailable'}): {mail.detail or 'check inbox'}",
                pr=pr,
                repo=repo,
                head_sha=head_sha,
                elapsed_seconds=elapsed_seconds,
                polls=polls,
                extra={
                    "reason": mail.reason or "mail_unavailable",
                    **({"detail": mail.detail} if mail.detail else {}),
                    **({"mail": mail.delivery} if mail.delivery is not None else {}),
                },
            ),
            EXIT_UNKNOWN,
        )
    delivery = mail.delivery or {}
    from_label = delivery.get("sender") or "unknown"  # not-a-parameter: display fallback when sender absent
    kind = delivery.get("kind") or "message"
    delivery_id = delivery.get("delivery_id") or ""
    fence = delivery.get("fence_token")
    summary = f"mail from {from_label} ({kind}): delivery_id={delivery_id} fence_token={fence}"
    return (
        _base_payload(
            event="mail",
            summary=summary,
            pr=pr,
            repo=repo,
            head_sha=head_sha,
            elapsed_seconds=elapsed_seconds,
            polls=polls,
            extra={"content_included": True, "mail": delivery},
        ),
        EXIT_EVENT,
    )


def run_pr_wait(
    *,
    pr: int | None = None,
    repo: str | None = None,
    expected_head: str | None = None,
    base: str | None = None,
    until: str = "ready",
    no_verdict: bool = False,
    required_checks: Sequence[str] | None = None,
    task_id: str | None = None,
    review_task: str | None = None,
    review_nonce: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    poll_interval: float | None = None,
    local_mail_slice_s: float = DEFAULT_LOCAL_MAIL_SLICE_S,
    backend: WaitBackend | None = None,
    plane_root: Path | None = None,
    verdict_login: str | None = None,
    clock: ClockFn = monotonic,
    sleep_fn: SleepFn = sleep,
) -> tuple[dict[str, Any], int]:
    """Wait silently for PR checks, verdict, merge/close, review task, or mail."""
    io = backend if backend is not None else _live_backend(plane_root=plane_root, verdict_login=verdict_login)

    if poll_interval is None:
        if pr is None and review_task is None:
            interval = local_mail_slice_s if io.mail_is_local else DEFAULT_RELAY_MAIL_POLL_S
        else:
            interval = DEFAULT_PR_POLL_INTERVAL_S
    else:
        interval = poll_interval

    resolved_required: tuple[str, ...] = (
        tuple(required_checks)
        if required_checks is not None
        else (default_required_checks(repo) if repo else ())
    )
    need_verdict = pr is not None and until in {"ready", "verdict", "event"} and not (
        until == "ready" and no_verdict
    )
    check_verdict_rejection = pr is not None and (
        need_verdict or until == "merged" or (until == "ready" and no_verdict)
    )
    include_queue = pr is not None and until == "merged"

    start_mono = clock()
    deadline = start_mono + timeout
    polls = 0
    pinned_head = expected_head
    saw_in_queue = False
    cached_login: str | None = verdict_login
    review_done_result: ReviewPollResult | None = None
    review_done_polls = 0

    last_snapshot: PRSnapshot | None = None
    last_checks: CheckSummary | None = None
    last_verdict: VerdictSummary | None = None
    pr_files_cache: dict[str, list[dict[str, Any]]] = {}

    while True:
        polls += 1

        # 1. Mail check first: urgent messages / RELEASE-PAUSE / CTO answers wake immediately.
        if task_id:
            mail = io.poll_mail(task_id)
            if not mail.ok or mail.delivery is not None:
                return _mail_wake_payload(
                    mail,
                    pr=pr,
                    repo=repo,
                    head_sha=pinned_head,
                    elapsed_seconds=clock() - start_mono,
                    polls=polls,
                )

        # 2. Watched review task probe (works standalone or alongside a PR).
        if review_task and review_nonce and review_done_result is None:
            rpoll = io.poll_review(review_task, review_nonce)
            if not rpoll.ok:
                return (
                    _base_payload(
                        event="unknown",
                        summary=f"review task {review_task} unreadable ({rpoll.reason or 'review_probe_failed'})",
                        pr=pr,
                        repo=repo,
                        head_sha=pinned_head,
                        elapsed_seconds=clock() - start_mono,
                        polls=polls,
                        extra={
                            "reason": rpoll.reason or "review_probe_failed",
                            **({"detail": rpoll.detail} if rpoll.detail else {}),
                            "review_task": {"task_id": review_task, "run_nonce": review_nonce, "status": rpoll.status},
                        },
                    ),
                    EXIT_UNKNOWN,
                )
            if rpoll.status == "done":
                review_done_result = rpoll
                if pr is None:
                    reply_verdict = _normalize_reply_verdict(rpoll.reply)
                    findings, _ = extract_open_findings(reply_text=rpoll.reply)
                    review_payload: dict[str, Any] = {
                        "task_id": review_task,
                        "run_nonce": review_nonce,
                        "status": "done",
                        "verdict": reply_verdict,
                        "open_findings": findings,
                    }
                    if rpoll.result_unavailable:
                        review_payload["result_unavailable"] = rpoll.result_unavailable
                    return (
                        _base_payload(
                            event="review_done",
                            summary=f"review {review_task} done (verdict={reply_verdict or 'unparsed'})",
                            pr=None,
                            repo=repo,
                            head_sha=pinned_head,
                            elapsed_seconds=clock() - start_mono,
                            polls=polls,
                            extra={"review_task": review_payload},
                        ),
                        EXIT_EVENT,
                    )
            elif rpoll.status not in {"running", "spawning", "queued"}:
                return (
                    _base_payload(
                        event="review_failed",
                        summary=f"review task {review_task} ended {rpoll.status}",
                        pr=pr,
                        repo=repo,
                        head_sha=pinned_head,
                        elapsed_seconds=clock() - start_mono,
                        polls=polls,
                        extra={
                            "review_task": {
                                "task_id": review_task,
                                "run_nonce": review_nonce,
                                "status": rpoll.status,
                                **({"record": rpoll.record} if rpoll.record else {}),
                            },
                        },
                    ),
                    EXIT_EVENT,
                )

        # 3. GitHub PR state, checks, queue, and verdict.
        if pr is not None and repo is not None:
            try:
                snap = io.read_pr(repo, pr, base, include_queue)
            except ProbeError as exc:
                return (
                    _base_payload(
                        event="unknown",
                        summary=f"PR #{pr} unreadable ({exc.reason}): {exc.detail}",
                        pr=pr,
                        repo=repo,
                        head_sha=pinned_head,
                        elapsed_seconds=clock() - start_mono,
                        polls=polls,
                        extra={"reason": exc.reason, "detail": exc.detail},
                    ),
                    EXIT_UNKNOWN,
                )
            last_snapshot = snap
            if pinned_head is None:
                pinned_head = snap.head_sha

            if snap.merged or snap.state == "MERGED":
                return (
                    _base_payload(
                        event="merged",
                        summary=f"PR #{pr} merged (merge_sha={snap.merge_sha or 'unknown'})",
                        pr=pr,
                        repo=repo,
                        head_sha=snap.head_sha,
                        elapsed_seconds=clock() - start_mono,
                        polls=polls,
                        extra={"merge_sha": snap.merge_sha, "pr_state": "MERGED"},
                    ),
                    EXIT_EVENT,
                )
            if snap.state == "CLOSED":
                return (
                    _base_payload(
                        event="closed",
                        summary=f"PR #{pr} closed without merging",
                        pr=pr,
                        repo=repo,
                        head_sha=snap.head_sha,
                        elapsed_seconds=clock() - start_mono,
                        polls=polls,
                        extra={"pr_state": "CLOSED"},
                    ),
                    EXIT_EVENT,
                )
            if expected_head is not None and snap.head_sha != expected_head:
                return (
                    _base_payload(
                        event="head_moved",
                        summary=f"PR #{pr} head moved from {expected_head[:12]} to {snap.head_sha[:12]}",
                        pr=pr,
                        repo=repo,
                        head_sha=snap.head_sha,
                        elapsed_seconds=clock() - start_mono,
                        polls=polls,
                        extra={"expected_head": expected_head},
                    ),
                    EXIT_EVENT,
                )

            if until == "merged":
                if snap.in_merge_queue is True:
                    saw_in_queue = True
                elif snap.in_merge_queue is False and (saw_in_queue or snap.merge_queue_enabled is True):
                    mg_failures = io.read_merge_group_failure(repo, pr, snap)
                    summary_msg = (
                        f"PR #{pr} was ejected from the merge queue"
                        if saw_in_queue
                        else f"PR #{pr} is not in the merge queue (ejected or dequeued)"
                    )
                    return (
                        _base_payload(
                            event="ejected",
                            summary=summary_msg,
                            pr=pr,
                            repo=repo,
                            head_sha=snap.head_sha,
                            elapsed_seconds=clock() - start_mono,
                            polls=polls,
                            extra={
                                "in_merge_queue": False,
                                "merge_queue_enabled": snap.merge_queue_enabled,
                                "was_queued_this_wait": saw_in_queue,
                                "merge_state_status": snap.merge_state_status,
                                "checks": {"state": "red" if mg_failures else "unknown", "failed": mg_failures},
                            },
                        ),
                        EXIT_EVENT,
                    )
                elif snap.in_merge_queue is False:
                    try:
                        raw_checks = io.read_checks(repo, snap.head_sha)
                    except ProbeError as exc:
                        return (
                            _base_payload(
                                event="unknown",
                                summary=f"PR #{pr} checks unreadable ({exc.reason}): {exc.detail}",
                                pr=pr,
                                repo=repo,
                                head_sha=snap.head_sha,
                                elapsed_seconds=clock() - start_mono,
                                polls=polls,
                                extra={"reason": exc.reason, "detail": exc.detail},
                            ),
                            EXIT_UNKNOWN,
                        )
                    check_summary = evaluate_checks(raw_checks, snap.head_sha, required_checks=resolved_required)
                    last_checks = check_summary
                    if check_summary.state == "unknown":
                        return (
                            _base_payload(
                                event="unknown",
                                summary=f"PR #{pr} checks invalid ({check_summary.reason})",
                                pr=pr,
                                repo=repo,
                                head_sha=snap.head_sha,
                                elapsed_seconds=clock() - start_mono,
                                polls=polls,
                                extra={"reason": check_summary.reason or "checks_invalid"},
                            ),
                            EXIT_UNKNOWN,
                        )
                    if check_summary.state == "red":
                        details = [
                            io.read_failure_detail(repo, row)
                            for row in check_summary.failed_rows[:_MAX_FAILED_CHECKS]
                        ]
                        failed_names = ", ".join(d["name"] for d in details) or "check"
                        return (
                            _base_payload(
                                event="ci_red",
                                summary=f"PR #{pr} red check(s) on {snap.head_sha[:12]}: {failed_names}",
                                pr=pr,
                                repo=repo,
                                head_sha=snap.head_sha,
                                elapsed_seconds=clock() - start_mono,
                                polls=polls,
                                extra={
                                    "in_merge_queue": False,
                                    "checks": {
                                        "state": "red",
                                        "required": list(check_summary.required),
                                        "passed_count": check_summary.passed_count,
                                        "pending": list(check_summary.pending),
                                        "failed": details,
                                    },
                                },
                            ),
                            EXIT_EVENT,
                        )
            else:
                # Non-merged modes inspect exact-head checks every poll.
                try:
                    raw_checks = io.read_checks(repo, snap.head_sha)
                except ProbeError as exc:
                    return (
                        _base_payload(
                            event="unknown",
                            summary=f"PR #{pr} checks unreadable ({exc.reason}): {exc.detail}",
                            pr=pr,
                            repo=repo,
                            head_sha=snap.head_sha,
                            elapsed_seconds=clock() - start_mono,
                            polls=polls,
                            extra={"reason": exc.reason, "detail": exc.detail},
                        ),
                        EXIT_UNKNOWN,
                    )
                check_summary = evaluate_checks(raw_checks, snap.head_sha, required_checks=resolved_required)
                last_checks = check_summary
                if check_summary.state == "unknown":
                    return (
                        _base_payload(
                            event="unknown",
                            summary=f"PR #{pr} checks invalid ({check_summary.reason})",
                            pr=pr,
                            repo=repo,
                            head_sha=snap.head_sha,
                            elapsed_seconds=clock() - start_mono,
                            polls=polls,
                            extra={"reason": check_summary.reason or "checks_invalid"},
                        ),
                        EXIT_UNKNOWN,
                    )
                if check_summary.state == "red":
                    details = [
                        io.read_failure_detail(repo, row)
                        for row in check_summary.failed_rows[:_MAX_FAILED_CHECKS]
                    ]
                    failed_names = ", ".join(d["name"] for d in details) or "check"
                    return (
                        _base_payload(
                            event="ci_red",
                            summary=f"PR #{pr} red check(s) on {snap.head_sha[:12]}: {failed_names}",
                            pr=pr,
                            repo=repo,
                            head_sha=snap.head_sha,
                            elapsed_seconds=clock() - start_mono,
                            polls=polls,
                            extra={
                                "checks": {
                                    "state": "red",
                                    "required": list(check_summary.required),
                                    "passed_count": check_summary.passed_count,
                                    "pending": list(check_summary.pending),
                                    "failed": details,
                                }
                            },
                        ),
                        EXIT_EVENT,
                    )

            # Inspect recorded verdict on GitHub via integration_sweep when required or watching for rejections.
            verdict_obj: VerdictSummary | None = None
            comments: list[dict[str, Any]] = []
            if check_verdict_rejection and (until != "merged" or snap.in_merge_queue is False):
                try:
                    if cached_login is None:
                        cached_login = io.read_identity()
                    comments = io.read_comments(repo, pr)
                    file_rows = pr_files_cache.get(snap.head_sha)
                    if file_rows is None:
                        if io.read_pr_files is not None:
                            file_rows = io.read_pr_files(repo, pr)
                        else:
                            file_rows = [{"filename": "lu_machinery/orchestration/pr_wait.py", "status": "modified"}]
                        pr_files_cache[snap.head_sha] = file_rows
                except ProbeError as exc:
                    return (
                        _base_payload(
                            event="unknown",
                            summary=f"PR #{pr} verdict unreadable ({exc.reason}): {exc.detail}",
                            pr=pr,
                            repo=repo,
                            head_sha=snap.head_sha,
                            elapsed_seconds=clock() - start_mono,
                            polls=polls,
                            extra={"reason": exc.reason, "detail": exc.detail},
                        ),
                        EXIT_UNKNOWN,
                    )
                verdict_obj = _evaluate_verdict(
                    repo=repo,
                    pr=pr,
                    head=snap.head_sha,
                    base_ref=base or snap.base_ref,
                    login=cached_login,
                    comments=comments,
                    file_rows=file_rows,
                )
                last_verdict = verdict_obj
                if verdict_obj.state == "unknown":
                    return (
                        _base_payload(
                            event="unknown",
                            summary=f"PR #{pr} verdict unknown ({verdict_obj.reason})",
                            pr=pr,
                            repo=repo,
                            head_sha=snap.head_sha,
                            elapsed_seconds=clock() - start_mono,
                            polls=polls,
                            extra={
                                "reason": f"verdict_unknown:{verdict_obj.reason}",
                                "detail": verdict_obj.detail or "",
                            },
                        ),
                        EXIT_UNKNOWN,
                    )
                if verdict_obj.state in {"CHANGES_REQUESTED", "BLOCKED"}:
                    reply_text = review_done_result.reply if review_done_result is not None else None
                    findings, findings_private = extract_open_findings(
                        reply_text=reply_text, comment_body=verdict_obj.comment_body
                    )
                    return (
                        _base_payload(
                            event="verdict_rejected",
                            summary=(
                                f"PR #{pr} verdict {verdict_obj.state} on {snap.head_sha[:12]} "
                                f"({verdict_obj.model or 'reviewer'}, {len(findings)} open finding(s))"
                            ),
                            pr=pr,
                            repo=repo,
                            head_sha=snap.head_sha,
                            elapsed_seconds=clock() - start_mono,
                            polls=polls,
                            extra={
                                "verdict": {
                                    "state": verdict_obj.state,
                                    "model": verdict_obj.model,
                                    "family": verdict_obj.family,
                                    "task": verdict_obj.task,
                                    "recorded_on_github": True,
                                    "open_findings": findings,
                                    "findings_private": findings_private,
                                }
                            },
                        ),
                        EXIT_EVENT,
                    )

            # Evaluate positive wake conditions by mode.
            approved_verdict = (
                verdict_obj
                if verdict_obj is not None
                and verdict_obj.state == "APPROVED"
                and (verdict_obj.recorded_on_github or until == "ready")
                else None
            )
            green_checks = last_checks if last_checks is not None and last_checks.state == "green" else None

            if until == "checks" and green_checks is not None:
                return (
                    _base_payload(
                        event="checks_green",
                        summary=f"PR #{pr} all checks green on {snap.head_sha[:12]} ({green_checks.passed_count} passed)",
                        pr=pr,
                        repo=repo,
                        head_sha=snap.head_sha,
                        elapsed_seconds=clock() - start_mono,
                        polls=polls,
                        extra={
                            "checks": {
                                "state": "green",
                                "required": list(green_checks.required),
                                "passed_count": green_checks.passed_count,
                                "pending": [],
                                "failed": [],
                            }
                        },
                    ),
                    EXIT_EVENT,
                )

            if until == "verdict" and approved_verdict is not None:
                return (
                    _base_payload(
                        event="verdict_approved",
                        summary=(
                            f"PR #{pr} APPROVED on {snap.head_sha[:12]} by "
                            f"{approved_verdict.model or 'reviewer'} ({approved_verdict.family or 'unknown'})"
                        ),
                        pr=pr,
                        repo=repo,
                        head_sha=snap.head_sha,
                        elapsed_seconds=clock() - start_mono,
                        polls=polls,
                        extra={
                            "verdict": {
                                "state": "APPROVED",
                                "model": approved_verdict.model,
                                "family": approved_verdict.family,
                                "task": approved_verdict.task,
                                "recorded_on_github": True,
                            }
                        },
                    ),
                    EXIT_EVENT,
                )

            if until == "event":
                if approved_verdict is not None:
                    return (
                        _base_payload(
                            event="verdict_approved",
                            summary=f"PR #{pr} APPROVED on {snap.head_sha[:12]} by {approved_verdict.model or 'reviewer'}",
                            pr=pr,
                            repo=repo,
                            head_sha=snap.head_sha,
                            elapsed_seconds=clock() - start_mono,
                            polls=polls,
                            extra={
                                "verdict": {
                                    "state": "APPROVED",
                                    "model": approved_verdict.model,
                                    "family": approved_verdict.family,
                                    "task": approved_verdict.task,
                                    "recorded_on_github": True,
                                },
                                "checks": {
                                    "state": last_checks.state if last_checks else "unknown",
                                    "passed_count": last_checks.passed_count if last_checks else 0,
                                    "pending": list(last_checks.pending) if last_checks else [],
                                },
                            },
                        ),
                        EXIT_EVENT,
                    )
                if green_checks is not None:
                    return (
                        _base_payload(
                            event="checks_green",
                            summary=f"PR #{pr} all checks green on {snap.head_sha[:12]}",
                            pr=pr,
                            repo=repo,
                            head_sha=snap.head_sha,
                            elapsed_seconds=clock() - start_mono,
                            polls=polls,
                            extra={
                                "checks": {
                                    "state": "green",
                                    "required": list(green_checks.required),
                                    "passed_count": green_checks.passed_count,
                                    "pending": [],
                                    "failed": [],
                                },
                                "verdict": {"state": verdict_obj.state if verdict_obj else "unchecked"},
                            },
                        ),
                        EXIT_EVENT,
                    )

            if until == "ready" and green_checks is not None and (no_verdict or approved_verdict is not None):
                recorded_approval = approved_verdict is not None and approved_verdict.recorded_on_github
                verdict_note = (
                    f"APPROVED by {approved_verdict.model or 'reviewer'}"
                    if recorded_approval and approved_verdict is not None
                    else "no verdict required"
                )
                return (
                    _base_payload(
                        event="ready",
                        summary=f"PR #{pr} ready on {snap.head_sha[:12]}: CI green, {verdict_note}",
                        pr=pr,
                        repo=repo,
                        head_sha=snap.head_sha,
                        elapsed_seconds=clock() - start_mono,
                        polls=polls,
                        extra={
                            "checks": {
                                "state": "green",
                                "required": list(green_checks.required),
                                "passed_count": green_checks.passed_count,
                                "pending": [],
                                "failed": [],
                            },
                            "verdict": (
                                {
                                    "state": "APPROVED",
                                    "model": approved_verdict.model,
                                    "family": approved_verdict.family,
                                    "task": approved_verdict.task,
                                    "recorded_on_github": True,
                                }
                                if recorded_approval and approved_verdict is not None
                                else {"state": "not_required", "recorded_on_github": False}
                            ),
                            "on_hold": snap.on_hold,
                            "is_draft": snap.draft,
                            "merge_state_status": snap.merge_state_status,
                        },
                    ),
                    EXIT_EVENT,
                )

            # If a watched review task finished done but no GitHub verdict appeared after grace polls, wake so the
            # worker can record the verdict manually (review-loop Step 7).
            if review_done_result is not None and need_verdict and approved_verdict is None:
                review_done_polls += 1
                raw_vr = (review_done_result.record or {}).get("verdict_record")
                vr_state = str(raw_vr.get("state") or "") if isinstance(raw_vr, Mapping) else ""
                vr_text = str(raw_vr.get("text") or "") if isinstance(raw_vr, Mapping) else ""
                unrecorded_terminal = vr_state in {"refused", "left_to_author"}
                if unrecorded_terminal or review_done_polls > _REVIEW_DONE_UNRECORDED_GRACE_POLLS:
                    reply_verdict = _normalize_reply_verdict(review_done_result.reply)
                    findings, _ = extract_open_findings(reply_text=review_done_result.reply)
                    review_payload = {
                        "task_id": review_task,
                        "run_nonce": review_nonce,
                        "status": "done",
                        "verdict": reply_verdict,
                        "verdict_record_state": vr_state or None,
                        **({"verdict_record_text": _safe_text(vr_text)} if vr_text else {}),
                        **(
                            {"result_unavailable": review_done_result.result_unavailable}
                            if review_done_result.result_unavailable
                            else {}
                        ),
                        "open_findings": findings,
                    }
                    return (
                        _base_payload(
                            event="review_done_unrecorded",
                            summary=(
                                f"review {review_task} finished ({reply_verdict or 'unparsed'}) "
                                f"but verdict not yet recorded on PR #{pr}"
                            ),
                            pr=pr,
                            repo=repo,
                            head_sha=snap.head_sha,
                            elapsed_seconds=clock() - start_mono,
                            polls=polls,
                            extra={"review_task": review_payload},
                        ),
                        EXIT_EVENT,
                    )

        # 4. Sleep until next poll or command timeout ceiling.
        now = clock()
        remaining = deadline - now
        if remaining <= 0:
            parts: list[str] = ["still waiting"]
            extra: dict[str, Any] = {"status": "still waiting"}
            if last_checks is not None:
                extra["checks"] = {
                    "state": last_checks.state,
                    "passed_count": last_checks.passed_count,
                    "pending": list(last_checks.pending),
                }
                if last_checks.pending:
                    parts.append(f"pending checks: {', '.join(last_checks.pending[:5])}")
            if last_verdict is not None:
                extra["verdict"] = {"state": last_verdict.state}
                parts.append(f"verdict: {last_verdict.state}")
            if last_snapshot is not None and last_snapshot.in_merge_queue is not None:
                extra["in_merge_queue"] = last_snapshot.in_merge_queue
                if last_snapshot.queue_position is not None:
                    extra["queue_position"] = last_snapshot.queue_position
                parts.append(
                    f"in_merge_queue={last_snapshot.in_merge_queue}"
                    + (
                        f" pos={last_snapshot.queue_position}"
                        if last_snapshot.queue_position is not None
                        else ""
                    )
                )
            if pr is None and task_id:
                parts.append(f"waiting on mail for {task_id}")
            return (
                _base_payload(
                    event="still_waiting",
                    summary="; ".join(parts),
                    pr=pr,
                    repo=repo,
                    head_sha=pinned_head,
                    elapsed_seconds=now - start_mono,
                    polls=polls,
                    extra=extra,
                ),
                EXIT_STILL_WAITING,
            )

        sleep_for = min(interval, remaining)
        early_mail = _sleep_with_local_mail(
            sleep_for,
            task_id=task_id,
            backend=io,
            clock=clock,
            sleep_fn=sleep_fn,
            local_mail_slice_s=local_mail_slice_s,
        )
        if early_mail is not None:
            return _mail_wake_payload(
                early_mail,
                pr=pr,
                repo=repo,
                head_sha=pinned_head,
                elapsed_seconds=clock() - start_mono,
                polls=polls,
            )


def _positive_finite_float(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid number: {raw!r}") from exc
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("value must be a positive finite number")
    return value


def _nonneg_finite_float(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid number: {raw!r}") from exc
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("value must be a non-negative finite number")
    return value


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI parser following ``cli-help-standard.md``."""
    parser = argparse.ArgumentParser(
        prog="python -I -m lu_machinery.orchestration.pr_wait",
        description=(
            "Sleep silently until a pull request's checks, review verdict, merge/close state, or worker mail "
            "produces an actionable event, then print one compact JSON summary.\n"
            "Use for all worker PR, review, merge-queue, and CTO-reply waits instead of polling loops. "
            "Not for mutating PRs, merging, or replacing lead seat-wait."
        ),
        epilog=(
            "Examples:\n"
            "  .venv/bin/python -I -m lu_machinery.orchestration.pr_wait --pr 3909 --repo OWNER/NAME "
            "--head <sha> --review-task <task> --review-nonce <nonce> --until ready\n"
            "  .venv/bin/python -I -m lu_machinery.orchestration.pr_wait --pr 3909 --repo OWNER/NAME "
            "--head <sha> --until merged\n"
            "  .venv/bin/python -I -m lu_machinery.orchestration.pr_wait --task-id \"$LEARN_UKRAINIAN_DISPATCH_TASK_ID\"\n"
            "Outputs: one compact JSON object on stdout (no intermediate output), containing event, summary, "
            "failed check log lines, open findings, merge SHA, or claimed mail body and fence token.\n"
            "Exit codes: 0 actionable event (ready, checks_green, verdict_approved, verdict_rejected, ci_red, "
            "ejected, merged, closed, head_moved, mail, review_failed, review_done_unrecorded); "
            "124 still waiting at command timeout ceiling (start again); 2 usage error; "
            "3 unknown (GitHub, mail, or review state unreadable; never reports green).\n"
            "Related: lu_machinery.fleet_comms seat-wait; lu_machinery.dispatch wait; "
            "agents_extensions/shared/skills/full-send/references/pr-watch.md; #3909."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--pr",
        default=None,
        help="Pull request number, '#N', or URL (omit to wait for worker mail or review task only), e.g. 3909",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="GitHub owner/name (default: detected from git origin when --pr is set), e.g. OWNER/NAME",
    )
    parser.add_argument(
        "--head",
        default=None,
        help="Expected exact 40- or 64-hex head commit SHA (wakes with head_moved if PR tip changes)",
    )
    parser.add_argument(
        "--base",
        default=None,
        help="Base branch name for merge-queue queries (default: read from PR base ref), e.g. main",
    )
    parser.add_argument(
        "--until",
        choices=_UNTIL_CHOICES,
        default="ready",
        help="Wake target for PR waits: ready (CI green + APPROVED), checks, verdict, merged, or event (default: ready)",
    )
    parser.add_argument(
        "--no-verdict",
        action="store_true",
        help="With --until ready, do not wait for a recorded verdict (e.g. Trivial tier); still wakes on rejections",
    )
    parser.add_argument(
        "--required-check",
        action="append",
        default=None,
        help="Required check name (repeatable; default: auto-detected from fleet_repos.yaml, else all present checks)",
    )
    parser.add_argument(
        "--task-id",
        default=None,
        help="Worker task ID for mail checks (default: LEARN_UKRAINIAN_DISPATCH_TASK_ID env var)",
    )
    parser.add_argument(
        "--no-mail",
        action="store_true",
        help="Disable worker mail checking even when LEARN_UKRAINIAN_DISPATCH_TASK_ID is set",
    )
    parser.add_argument(
        "--review-task",
        default=None,
        help="Optional review task ID to watch alongside PR checks and mail, e.g. cto-waitone1-r1",
    )
    parser.add_argument(
        "--review-nonce",
        default=None,
        help="Exact run nonce for --review-task (required whenever --review-task is given)",
    )
    parser.add_argument(
        "--harness",
        choices=_HARNESS_CHOICES,
        default="auto",
        help="Harness timeout profile: auto (LEARN_UKRAINIAN_DISPATCH_AGENT), agy (900s), claude (540s), codex (540s)",
    )
    parser.add_argument(
        "--timeout",
        type=_nonneg_finite_float,
        default=None,
        help="Maximum seconds to sleep before returning exit 124 still_waiting (default: harness ceiling, >= 480s)",
    )
    parser.add_argument(
        "--poll-interval",
        type=_positive_finite_float,
        default=None,
        help="Seconds between polls (default: 45s for PR waits, 5s local / 30s relayed mail-only)",
    )
    parser.add_argument(
        "--root",
        default=None,
        help="Absolute local Fleet authority directory override (forbidden inside a read-only write boundary)",
    )
    parser.add_argument(
        "--verdict-login",
        default=None,
        help="Authenticated verdict-recorder GitHub login override (default: queried once via publish read identity)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for ``lu_machinery.orchestration.pr_wait``."""
    parser = build_parser()
    args = parser.parse_args(argv)

    pr_num: int | None = None
    repo: str | None = None
    if args.pr is not None:
        try:
            pr_num = parse_pr_identifier(args.pr)
        except ValueError as exc:
            parser.error(str(exc))
        try:
            resolved = resolve_repository(args.repo)
        except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
            parser.error(f"could not determine repository: {exc}")
        norm = normalize_repository(resolved)
        if norm == "unknown" or "/" not in resolved:
            parser.error(f"invalid repository: {args.repo or resolved!r}")
        repo = resolved.removeprefix("github.com/")

    if args.head is not None and not _SHA_RE.fullmatch(args.head):
        parser.error("--head must be a 40- or 64-character lowercase hex SHA")

    if bool(args.review_task) != bool(args.review_nonce):
        parser.error("--review-task and --review-nonce must be provided together")

    task_id: str | None = None
    if not args.no_mail:
        raw_task = args.task_id if args.task_id is not None else os.environ.get("LEARN_UKRAINIAN_DISPATCH_TASK_ID")
        task_id = raw_task.strip() if isinstance(raw_task, str) and raw_task.strip() else None

    if pr_num is None and task_id is None and args.review_task is None:
        parser.error("provide --pr, --task-id (or LEARN_UKRAINIAN_DISPATCH_TASK_ID), or --review-task")

    plane_root: Path | None = None
    if args.root is not None:
        if os.environ.get("LU_WRITE_BOUNDARY_BROKER"):
            sys.stderr.write("Error: --root is forbidden inside a read-only write boundary\n")
            return EXIT_UNKNOWN
        plane_root = Path(args.root).expanduser()
        if not plane_root.is_absolute():
            parser.error("--root must be an absolute path")

    timeout = args.timeout if args.timeout is not None else harness_default_timeout(args.harness)

    payload, code = run_pr_wait(
        pr=pr_num,
        repo=repo,
        expected_head=args.head,
        base=args.base,
        until=args.until,
        no_verdict=bool(args.no_verdict),
        required_checks=args.required_check,
        task_id=task_id,
        review_task=args.review_task,
        review_nonce=args.review_nonce,
        timeout=timeout,
        poll_interval=args.poll_interval,
        plane_root=plane_root,
        verdict_login=args.verdict_login,
    )
    sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())

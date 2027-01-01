"""Per-model value, waste and speed from our own dispatch history (#581).

One read-only collector joins two durable sources:

* the per-task summary rows (``model_stats_rows``; written at settlement and backfilled once from every hot and
  archived task record), so any window back to the first record survives task-record retention, and
* ``X-Agent: <harness>/<task>`` lines on each registered repository's local ``origin/main`` (the landing join),
  together with the merged delivery a task recorded itself.

One refresh computes every window (24 hours, 7, 30, 90 days and all) and the ISO-week buckets; the route serves a
window of that snapshot. ``ModelStatsCollector`` exposes a second, public-scope snapshot on the Monitor's shared,
unauthenticated ``/metrics``: the same collection over confirmed-public rows only (a row of a private or
unclassified repository, or with a declared data class, is left out, fail closed) and merges of public
repositories only. ``/metrics`` keeps the four longer windows for its model stats and exports token gauges at
24 hours and seven days. ``view=page`` serves
the same figures without the per-class tree and without reply text. ``view=samples`` serves that reply text
alone, and the page asks for it on its own. Every figure
splits by the concrete model id and the effective effort. Unknown effort is shown separately from model totals.
A bare Claude alias
(``opus``) counts as the catalog model it ran only where the rows make that unambiguous. A task is a review
when dispatch types it as one (``review_typed``) or its reply validates as a review. Read-only mode and a task
id that contains ``review`` are a write. A validated reply is review evidence in either mode. Reviewer totals include structured results from every lane. Author
figures use reviews of record (reviews that name a PR and the author's model). Only counts and model, effort, class, pool and repository
labels leave ``view=page``. The per-reason counts stay on every HTTP view. Up to 200 escaped characters of the
first failing reply per model and reason leave only on ``view=full`` and ``view=samples``: never prompts, parsed
bodies, paths, accounts or task ids, and never any sample on ``view=page`` or ``/metrics``.

``author_risks[].by_risk`` groups published outcomes by the first review's risk. Its ``by_size`` groups use
additions plus deletions at merge: 0–100, 101–1,000, over 1,000, or unknown without a measurable diff.
``post_merge_rework_proxy`` counts attributed merges named by a fix or revert in the same repository over the
next seven days of local history. A merge enters the selected window when its seven-day follow-up ends.
``no_deliverable_causes`` counts each no-deliverable task once, using its recorded cause when available.

``ruff_quality`` (#1615) is report-only: per-model CI Ruff results from the collector's local ledgers
(``import-ruff-attempts``), never a GitHub read and never a gate, served on ``view=full`` only (the dashboard
projection is unchanged). It is described at ``ruff_quality``.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
import math
import re
import subprocess
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Container, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from heapq import nlargest
from pathlib import Path
from typing import Any, Literal, cast

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily, Metric

from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.common.task_store_paths import bind_collector_batch, collector_task_batch
from lu_machinery.dispatcher.types import NEVER_STARTED, StartRefusal
from lu_machinery.orchestration.agent_ledger import TASK_FAMILIES
from lu_machinery.orchestration.fleet_repos import FleetRepo, FleetRepoError, load_fleet_repos, resolve_fleet_repo
from lu_machinery.orchestration.task_record_causes import counts_as_lost_work
from lu_machinery.review.findings import (
    FINDING_OUTCOME_LABELS,
    PRECISION_DENOMINATOR_LABELS,
    REAL_OUTCOME_LABELS,
)
from lu_machinery.review.language_lane import UKRAINIAN_TASK_FAMILIES
from lu_machinery.review.model_catalog import (
    MECHANICAL_FAMILIES,
    VALID_REVIEW_PROFILES,
    VALID_RISKS,
)
from lu_machinery.telemetry import reader as telemetry_reader
from lu_machinery.telemetry.emit import record_visibility

from . import planning
from .config import monitor_projects
from .model_stats_rows import (
    COMMIT_COUNT_CAUSES,
    DELIVERABLE_WRITE_CATEGORIES,
    NATIVE_ALIASES,
    NO_DELIVERABLE_CAUSES,
    POOLS,
    REVIEW_WORK_CATEGORIES,
    RUFF_BUCKETS,
    UNKNOWN_EFFORT,
    UNPARSED_REASONS,
    VERDICTS,
    WORK_CATEGORY_GROUP,
    _newest_claude_id,
    catalog_reading_epoch,
    classify_ruff_attempt,
    comparison_effort,
    current_catalog_model_ids,
    fleet_catalog,
    model_catalog_reading,
    path_digest,
    pinned_catalog_reading,
    read_finding_outcomes,
    read_publications,
    read_published_requirements,
    read_rows,
    read_ruff_attempts,
    read_ruff_state,
    refresh_fleet_readings,
    repository_keys,
    retired_subscription_model,
    timestamp,
    variant_effort,
    work_category,
)
from .monitor_context import MonitorContext, get_ctx
from .panel_values import snapshot_headers
from .resilience import request_timeout_s
from .state_helpers import (
    cache_get,
    cache_get_or_compute_async,
    cache_get_stored,
    cache_retain,
    cache_set,
    ctx_scoped_ttl_key,
)

SCHEMA_VERSION = "model-stats.v2"
REFRESH_SECONDS = 300.0
FRESHNESS_BOUND_SECONDS = 420.0
# A request that finds no snapshot waits this long (always bounded below the HTTP request timeout)
# for the single-flight collect before it answers pending instead of hitting a 504 timeout.
COLD_WAIT_SECONDS = 2.0
# Keep an undelivered cold-flight failure briefly so a dashboard Retry-After poll sees 503 instead
# of restarting a failing cold collection in a pending loop.
COLD_FAILURE_TTL_SECONDS = 10.0
LOW_SAMPLE = 10
GIT_TIMEOUT_SECONDS = 30.0
WINDOWS: dict[str, int | None] = {"24h": 1, "7d": 7, "30d": 30, "90d": 90, "all": None}
# Grafana's window label set stays these four. ``24h`` is a page window only.
METRIC_WINDOWS = ("7d", "30d", "90d", "all")
PAGE_DROP = frozenset({
    "by_class", "tokens", "fresh_input_tokens_per_landed", "output_tokens_per_landed",
    "unparsed_samples", "unparsed_sample_efforts"})
# Snapshot sides the route never spreads into a response. ``sample_windows`` is served only by ``view=samples``.
_UNSERVED = frozenset({"windows", "page_windows", "sample_windows", "metrics", "worker_allowance"})
STATUSES = ("done", "no_deliverable", "failed", "timeout", "rate_limited", "cancelled", "crashed", NEVER_STARTED)
FAILED_RUNS = frozenset(STATUSES) - {"done"}
TOKEN_FIELDS = ("fresh_input", "cached_input", "output")
# Why a run's work was lost, from the settlement's typed cause. A cause outside this map is ``other``.
LOST_CAUSES = {
    "work_not_pushed_or_unknown": "not_pushed", "worktree_dirty_or_unknown": "not_pushed",
    "placement_commits_missing": "commits_missing",
    "outside_owned_paths": "landing_refused", "owned_paths_verification_failed": "landing_refused",
    "paths_unverifiable": "landing_refused", "not_descendant": "landing_refused",
    "publication_unverifiable": "landing_refused", "placement_landing_refused": "landing_refused",
}
LOST_CLASSES = ("not_pushed", "commits_missing", "landing_refused", "stopped", "other")
TOKEN_WASTE_CLASSES = (*LOST_CLASSES, "supplemental_review")
TOKEN_METRIC_WINDOWS = frozenset({"24h", "7d"})
START_REFUSAL_CODES = frozenset(StartRefusal)
UNPARSED_REASON_KEYS = (*UNPARSED_REASONS, "not_done", "unknown")
ALL_EFFORTS = "all"
# Review policy blocks on P0 and P1 (fleet_comms.review_publication.BLOCKING_PRIORITIES); the
# reference script counted P0-P2, so both are reported.
BLOCKING = frozenset({"P0", "P1"})
P0_P2 = frozenset({"P0", "P1", "P2"})
# One whole line, so prose or a suffixed value that mentions a trailer never lands a task.
_TRAILER = re.compile(r"X-Agent: [A-Za-z0-9._-]+/([A-Za-z0-9._-]+)[ \t]*")
# CommonMark: a backtick fence's info string has no backtick, so "```X-Agent``` ..." is inline code, not a fence.
_FENCE_OPEN = re.compile(r" {0,3}(?:(`{3,})[^`]*|(~{3,}).*)")
_FENCE_CLOSE = re.compile(r" {0,3}(`{3,}|~{3,})[ \t]*")
_SQUASH_SUBJECT = re.compile(r"(.+) \(#([1-9][0-9]{0,9})\)$")
_MERGE_SUBJECT = re.compile(r"Merge pull request #([1-9][0-9]{0,9}) from \S+")
_REWORK_TITLE = re.compile(r"^(?:fix|bugfix|hotfix|revert)\b", re.I)
_REWORK_RELATION = re.compile(r"\b(?:fix(?:es|ed)?|revert(?:s|ed)?|follow[- ]up (?:to|for))\s+(?:PR\s+)?$", re.I)
_PR_REFERENCE = re.compile(
    r"https://github\.com/([\w.-]+/[\w.-]+)/pull/([1-9][0-9]{0,9})(?!\w)"
    r"|(?<![\w/.-])(?:([\w.-]+/[\w.-]+))?#([1-9][0-9]{0,9})(?!\w)", re.I,
)
_REVERT_SHA = re.compile(r"This reverts commit ([0-9a-f]{40}(?:[0-9a-f]{24})?)\.?")
_SHORTSTAT = re.compile(r" [0-9]+ files? changed(?:, ([0-9]+) insertions?\(\+\))?(?:, ([0-9]+) deletions?\(-\))?")
_REWORK_WINDOW = timedelta(days=7)
_SIZE_LIMITS = ((100, "small"), (1000, "medium"))
_SIZE_ORDER = ("small", "medium", "large", "unknown")

router = APIRouter()


def _unfenced_lines(message: str) -> Iterator[str]:
    """Skip backtick and tilde code fences, including a fence left open to the end."""
    fence: str | None = None
    for line in message.splitlines():
        if fence is not None:
            close = _FENCE_CLOSE.fullmatch(line)
            if close and close.group(1)[0] == fence[0] and len(close.group(1)) >= len(fence):
                fence = None
            continue
        if opened := _FENCE_OPEN.fullmatch(line):
            fence = opened.group(1) or opened.group(2)
        else:
            yield line


def trailer_task_ids(message: str) -> set[str]:
    """Task IDs from whole-line attribution trailers outside code fences.

    An unclosed fence hides later trailers. A trailer-shaped line in a multi-line inline code span still counts.
    """
    return {trailer.group(1) for line in _unfenced_lines(message) if (trailer := _TRAILER.fullmatch(line))}


@dataclass
class _MergedPR:
    sha: str
    at: datetime
    task_ids: set[str]
    references: set[str]
    reverted_shas: set[str]
    size: str = "unknown"


@dataclass
class Landing:
    task_ids: set[str] = field(default_factory=set)
    repositories: Counter[str] = field(default_factory=Counter)
    by_repository: Counter[str] = field(default_factory=Counter)
    prs: dict[tuple[str, str], _MergedPR] = field(default_factory=dict)
    observed_through: dict[str, datetime] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"trailer_task_ids": len(self.task_ids), "repositories": dict(sorted(self.repositories.items())),
                "trailer_task_ids_by_repository": dict(sorted(self.by_repository.items()))}


def _rework_references(title: str, body: str, slugs: frozenset[str]) -> tuple[set[str], set[str]]:
    prs, shas = set(), set()
    fix_title = bool(_REWORK_TITLE.match(title))
    for line in _unfenced_lines(f"{title}\n{body}"):
        if line.lstrip().startswith(">"):
            continue
        if revert := _REVERT_SHA.fullmatch(line):
            shas.add(revert[1])
        for ref in _PR_REFERENCE.finditer(line):
            url_slug, url_pr, named_slug, named_pr = ref.groups()
            target = url_slug or named_slug
            if target and target.casefold() not in slugs:
                continue
            prefix = line[:ref.start()]
            if fix_title or _REWORK_RELATION.search(prefix):
                prs.add(url_pr or named_pr)
    return prs, shas


# A merged commit's first-parent size never changes, so each commit is measured once. An analytics child
# starts with the map its collector kept from the last one.
landed_size_by_sha: dict[str, str] = {}


def _landed_sizes(checkout: Path, prs: list[_MergedPR], env: Mapping[str, str]) -> None:
    """One batched local first-parent diff. A missing blob or malformed block leaves its sizes unknown."""
    for pr in prs:
        pr.size = landed_size_by_sha.get(pr.sha, pr.size)
    prs = [pr for pr in prs if pr.sha not in landed_size_by_sha]
    if not prs:
        return
    try:
        diff = subprocess.run(
            ["git", "-C", str(checkout), "diff-tree", "--stdin", "--always", "--diff-merges=first-parent",
             "--shortstat", "--no-ext-diff", "--no-textconv", "-r", "--find-renames"],
            input="".join(f"{pr.sha}\n" for pr in prs), capture_output=True, text=True,
            timeout=GIT_TIMEOUT_SECONDS, env=env, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return
    sizes: list[tuple[_MergedPR, int]] = []
    lines = iter(line for line in diff.stdout.splitlines() if line)
    line = next(lines, None)
    for pr in prs:
        if line != pr.sha:
            break
        line = next(lines, None)
        stat = _SHORTSTAT.fullmatch(line) if line else None
        if stat:
            sizes.append((pr, sum(int(count or 0) for count in stat.groups())))
            line = next(lines, None)
        elif (line is not None and _SHA_HEX.fullmatch(line)) or (line is None and diff.returncode == 0):
            sizes.append((pr, 0))
    for pr, size in sizes:
        pr.size = next((label for maximum, label in _SIZE_LIMITS if size <= maximum), "large")
        landed_size_by_sha[pr.sha] = pr.size


def scan_landing(primary_root: Path, since: datetime, *,
                 delivery_numbers: Mapping[tuple[str, str], str] | None = None,
                 reviewed_prs: set[tuple[str, str]] | None = None, public_only: bool = False) -> Landing:
    """Read local origin/main once per repository. Measure only the landed PRs with published reviews.

    ``public_only`` reads public repositories only, so no private repository's trailers, merges or readability
    reach the public-scope snapshot.
    """
    landing = Landing()
    try:
        registry = load_fleet_repos()
        if public_only:
            registry = telemetry_reader.scoped_repos(registry)
        repos = [repo for repo in registry.values()
                 if not public_only or repo.authorized_visibility == "public"]
    except FleetRepoError:
        landing.repositories["registry_unavailable"] += 1
        return landing
    env = {**sanitized_git_env(strip_config_injection=True), "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1",
           "GIT_NO_REPLACE_OBJECTS": "1", "LC_ALL": "C"}
    reviewed_prs = reviewed_prs or set()
    for repo in repos:
        try:
            _, checkout = resolve_fleet_repo(repo.key, primary_root=primary_root, require_checkout=True)
            completed = subprocess.run(
                ["git", "-C", str(checkout), "log", "--topo-order", "-z", "--encoding=UTF-8",
                 "--format=%H%x00%P%x00%cI%x00%B", f"--since={since.isoformat()}", "refs/remotes/origin/main"],
                capture_output=True, encoding="utf-8", errors="replace", timeout=GIT_TIMEOUT_SECONDS, env=env,
                check=False,
            )
        except (FleetRepoError, OSError, subprocess.SubprocessError):
            landing.repositories["unavailable"] += 1
            continue
        parts = completed.stdout.split("\0")
        if completed.returncode != 0 or parts[-1] or (len(parts) - 1) % 4:
            landing.repositories["unavailable"] += 1
            continue
        landing.repositories["read"] += 1
        found: set[str] = set()
        first_parent = None
        fields = iter(parts[:-1])
        repo_prs: dict[str, _MergedPR] = {}
        measurable: list[_MergedPR] = []
        slugs = frozenset(slug.casefold() for slug in repo.slugs)
        for sha, parents, merged_at, message in zip(fields, fields, fields, fields, strict=True):
            task_ids = trailer_task_ids(message)
            found |= task_ids
            if first_parent is not None and sha != first_parent:
                continue
            first_parent = parents.partition(" ")[0]
            if (moment := timestamp(merged_at)) is None:
                continue
            landing.observed_through.setdefault(repo.key, moment)
            title, _, body = message.partition("\n")
            number = (delivery_numbers or {}).get((repo.key, sha))
            if squash := _SQUASH_SUBJECT.fullmatch(title):
                title, subject_number = squash.groups()
                number = number or subject_number
            elif merge := _MERGE_SUBJECT.fullmatch(title):
                title, _, body = body.lstrip("\n").partition("\n")
                number = number or merge[1]
            if number and number not in repo_prs:
                refs, shas = _rework_references(title, body, slugs)
                pr = repo_prs[number] = _MergedPR(sha, moment, task_ids, refs, shas)
                if parents and (repo.key, number) in reviewed_prs:
                    measurable.append(pr)
        _landed_sizes(checkout, measurable, env)
        landing.prs.update({(repo.key, number): pr for number, pr in repo_prs.items()})
        landing.by_repository[repo.key] += len(found)
        landing.task_ids |= found
    return landing


# (repository key, blocked head, approved head): the path digests of every file that differs between the two heads.
_HeadPair = tuple[str, str, str]
_SHA_HEX = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")


def scan_touched(primary_root: Path, pairs: Iterable[_HeadPair],
                 repos: Mapping[str, FleetRepo] | None) -> dict[_HeadPair, frozenset[str]]:
    """The files changed from each blocked head to its approving head, read from the local checkouts; never fetch.

    ``repos`` is the collection's one reading of the fleet catalog; without one nothing is read. One
    ``cat-file --batch-check`` and one ``diff-tree --stdin`` per repository. A pair whose repository has no
    checkout, or either of whose heads is not a commit there, is left out (its findings stay unknown). When the
    output does not line up with the pairs fed in, that repository's pairs are all left out.
    """
    if not repos:
        return {}
    by_repo: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for repo, blocked, approved in pairs:
        if _SHA_HEX.fullmatch(blocked) and _SHA_HEX.fullmatch(approved):
            by_repo[repo].add((blocked, approved))
    # Never fetch: a partial clone must not reach the network for a missing object.
    env = {**sanitized_git_env(), "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1"}
    touched: dict[_HeadPair, frozenset[str]] = {}
    for repo, repo_pairs in sorted(by_repo.items()):
        try:
            _, checkout = resolve_fleet_repo(repo, primary_root=primary_root, repos=repos, require_checkout=True)
            heads = sorted({head for pair in repo_pairs for head in pair})
            check = subprocess.run(
                ["git", "-C", str(checkout), "cat-file", "--batch-check=%(objectname) %(objecttype)"],
                input="".join(f"{head}\n" for head in heads), capture_output=True, text=True,
                timeout=GIT_TIMEOUT_SECONDS, env=env, check=False)
            if check.returncode != 0:
                continue
            commits = {line.split(" ")[0] for line in check.stdout.splitlines() if line.endswith(" commit")}
            ordered = sorted(pair for pair in repo_pairs if pair[0] in commits and pair[1] in commits)
            if not ordered:
                continue
            # "<approved> <blocked>" diffs the approved commit against the blocked one; --always prints the
            # approved head even when no file changed, so every pair has exactly one block of output. --raw puts a
            # ":<modes> <objects> <status>" record before every path, so a path can never pass for a header.
            diff = subprocess.run(
                ["git", "-C", str(checkout), "diff-tree", "--stdin", "--always", "-r", "--raw", "--no-renames",
                 "-z"],
                input=b"".join(f"{approved} {blocked}\n".encode() for blocked, approved in ordered),
                capture_output=True, timeout=GIT_TIMEOUT_SECONDS, env=env, check=False)
        except (FleetRepoError, OSError, subprocess.SubprocessError):
            continue
        if diff.returncode != 0:
            continue
        blocks = _diff_blocks(diff.stdout, [approved for _, approved in ordered])
        if blocks is not None:
            touched.update({(repo, blocked, approved): frozenset(path_digest(path) for path in files)
                            for (blocked, approved), files in zip(ordered, blocks, strict=True)})
    return touched


# One ``diff-tree --raw`` record without renames: old and new mode, old and new object, one status letter.
_RAW_RECORD = re.compile(rb":[0-7]{6} [0-7]{6} [0-9a-f]{40,64} [0-9a-f]{40,64} [ADMTUX]\Z")


def _diff_blocks(output: bytes, headers: list[str]) -> list[list[str]] | None:
    """Split ``diff-tree --stdin --raw -z`` output into one path list per expected header, in order.

    The output is ``<header> NUL`` then ``<record> NUL <path> NUL`` per changed file, for each pair. A token where
    a record or the next header belongs that is neither, or any count that does not match, gives None.
    """
    tokens = output.split(b"\0")
    if tokens[-1] != b"":
        return None
    tokens.pop()
    blocks: list[list[str]] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if _RAW_RECORD.fullmatch(token) and blocks and index + 1 < len(tokens):
            blocks[-1].append(tokens[index + 1].decode("utf-8", "surrogateescape"))
            index += 2
        elif len(blocks) < len(headers) and token == headers[len(blocks)].encode():
            blocks.append([])
            index += 1
        else:
            return None
    return blocks if len(blocks) == len(headers) else None


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value < 0:
        return None
    return float(value)


def _rate(numerator: float, denominator: int, digits: int = 3) -> dict[str, Any]:
    return {"value": round(numerator / denominator, digits) if denominator else None, "n": denominator,
            "low_sample": denominator < LOW_SAMPLE}


def _percentile(values: list[float], quantile: float) -> float | None:
    """The smallest value at or above ``quantile``, the same rank ``p90`` has always used."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(quantile * len(ordered)) - 1)]


def _wilson(successes: int, total: int) -> list[float] | None:
    """A 95% Wilson interval for ``successes`` out of ``total``. None when there is no trial."""
    if total <= 0:
        return None
    z = 1.96
    proportion = successes / total
    z2 = z * z
    denom = 1 + z2 / total
    center = (proportion + z2 / (2 * total)) / denom
    margin = z * math.sqrt(proportion * (1 - proportion) / total + z2 / (4 * total * total)) / denom
    return [round(max(0.0, center - margin), 3), round(min(1.0, center + margin), 3)]


def _timing_shown(tasks: int, untimed: int) -> bool:
    """Whether the recorded hours are enough of the tasks to show, instead of a blank.

    One missing duration in a large model blanks the strict rate. Showing the recorded hours is honest when the
    gap is at most one task in ten or more, or at most one percent. A larger gap stays blank.
    """
    if untimed <= 0:
        return True
    if tasks <= 0:
        return False
    return untimed / tasks <= 0.01 or (untimed == 1 and tasks >= 10)


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


@dataclass
class _Row:
    task_id: str
    model: str
    effort: str
    role: str
    task_class: str
    status: str
    moment: datetime
    started: datetime | None
    duration: float | None
    tokens: tuple[int, int, int]
    trailer: bool
    delivery: bool
    # A review's (verdict, finding priorities, unparsed reason, escaped sample). None for write tasks.
    review: tuple[str, Counter[str] | None, str | None, str | None] | None
    author: str | None
    allowance: tuple[str, float] | None
    raw: Mapping[str, Any]
    # The verdict the recorder published for this review at this row's head (the publication ledger) and the PR it
    # was published on, or None when no publication of it is recorded: its publication is unknown.
    published: str | None = None
    published_pr: int | None = None
    # The author model a review names, whether or not its row names a PR (``author`` needs the row's own PR).
    review_author: str | None = None
    # Closed public work category (#2516): what the work actually was.
    work_category: str = "other"

    @property
    def landed(self) -> bool:
        return self.role == "write" and (self.trailer or self.delivery)


def _allowance(block: object) -> tuple[str, float] | None:
    """(pool, percentage points of weekly allowance spent) when both readings exist, else None."""
    if not isinstance(block, Mapping) or block.get("pool") not in POOLS:
        return None
    readings = []
    for side in ("start", "finish"):
        reading = block.get(side)
        value = _number(reading.get("remaining_pct")) if isinstance(reading, Mapping) else None
        if value is None or value > 100:
            return None
        readings.append(value)
    return block["pool"], readings[0] - readings[1]


def _count(mapping: Mapping[str, Any], key: str) -> int:
    value = mapping.get(key)
    return value if type(value) is int and value >= 0 else 0


def _moment(raw: Mapping[str, Any]) -> datetime | None:
    return timestamp(raw.get("finished_at")) or timestamp(raw.get("started_at"))


def alias_resolver(raw_rows: Iterable[Mapping[str, Any]]) -> Callable[[str, datetime], str]:
    """Map a bare Claude alias (``opus``) to the catalog model it ran, where the rows make that unambiguous.

    The alias runs its family's newest catalog id (the dispatcher's own resolution, ``_newest_claude``). A row
    counts as that id only when it is no older than the first row that names the id and no other model of the
    family appears in any row at or after it; otherwise its version is unknown and the alias stays as recorded.
    """
    first: dict[str, datetime] = {}
    last: dict[str, datetime] = {}
    for raw in raw_rows:
        moment, model = _moment(raw), raw.get("model")
        if moment is None or not isinstance(model, str):
            continue
        first[model] = min(first.get(model, moment), moment)
        last[model] = max(last.get(model, moment), moment)
    targets: dict[str, str | None] = {}

    def resolve(model: str, moment: datetime) -> str:
        if model not in NATIVE_ALIASES:
            return model
        if model not in targets:
            # Derive the alias target from the collection's pinned model_catalog_reading(), never an unpinned reload.
            targets[model] = _newest_claude_id(model)
        target = targets[model]
        if target is None or target not in first or moment < first[target]:
            return model
        prefix = f"claude-{model}-"
        if any(other != target and other.startswith(prefix) and seen >= moment for other, seen in last.items()):
            return model
        return target

    return resolve


def _publication(raw: Mapping[str, Any], publications: Mapping[str, Sequence[Mapping[str, Any]]],
                 keys: Mapping[str, str]) -> Mapping[str, Any] | None:
    """The newest ledger entry of a review row (``read_publications`` order) that names its task at the row's own
    repository and head, and at the row's PR when the row names one; an entry for another target never hides a
    matching one. A review dispatched by branch alone keeps no PR in its row; the recorder resolved it, so the
    entry's PR is the review's PR."""
    if raw.get("role") != "review":
        return None
    return next((entry for entry in publications.get(raw["task_id"], ())
                 if entry["head"] == raw.get("pinned_head")
                 and isinstance(repository := entry["repository"], str) and repository.isascii()
                 and keys.get(repository.lower()) == (raw.get("repo") or "public")
                 and raw.get("pr") in (None, entry["pr"])), None)


def _rows(raw_rows: Iterable[Mapping[str, Any]], landing: Landing,
          resolve: Callable[[str, datetime], str] = lambda model, _moment: model,
          publications: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
          keys: Mapping[str, str] | None = None) -> Iterator[_Row]:
    for raw in raw_rows:
        moment = _moment(raw)
        if moment is None:
            continue
        publication = _publication(raw, publications or {}, keys or {})
        status = raw.get("status")
        row_status = status if status in STATUSES else "other"
        role = "review" if raw.get("role") == "review" else "write"
        review = raw.get("review") if isinstance(raw.get("review"), Mapping) else None
        review_author = (resolve(str(raw["author_model"]), moment)
                         if role == "review" and raw.get("author_model") else None)
        # Author outcomes still require a review of record.
        author = review_author if raw.get("pr") is not None else None
        verdict = review.get("verdict") if review else None
        priorities = review.get("priorities") if review else None
        row_review: tuple[str, Counter[str] | None, str | None, str | None] | None = None
        if role == "review" and row_status != NEVER_STARTED:
            if verdict in VERDICTS[:3]:
                row_review = (verdict, Counter(priorities) if isinstance(priorities, Mapping) else None, None, None)
            elif row_status != "done":
                row_review = ("unparsed", None, "not_done", None)
            else:
                raw_reason = review.get("unparsed_reason") if review else None
                reason = raw_reason if isinstance(raw_reason, str) and raw_reason in UNPARSED_REASONS else "unknown"
                raw_sample = review.get("unparsed_sample") if review else None
                sample = raw_sample if reason != "missing_result" and isinstance(raw_sample, str) else None
                row_review = ("unparsed", None, reason, sample)
        counts = cast(dict[str, Any], raw.get("tokens")) if isinstance(raw.get("tokens"), Mapping) else {}
        effort = comparison_effort(raw.get("effort"))
        if effort == UNKNOWN_EFFORT and publication is not None:
            effort = comparison_effort(publication.get("effort"))
        yield _Row(
            task_id=raw["task_id"], model=resolve(str(raw.get("model") or "unknown"), moment),
            effort=effort,
            role=role, task_class=str(raw.get("class") or "unclassified"),
            status=row_status, moment=moment, started=timestamp(raw.get("started_at")),
            duration=None if row_status == NEVER_STARTED else _number(raw.get("duration_s")),
            tokens=(_count(counts, "fresh_input"), _count(counts, "cached_input"), _count(counts, "output")),
            trailer=raw["task_id"] in landing.task_ids, delivery=bool(raw.get("landing")),
            review=row_review,
            author=author,
            allowance=_allowance(raw.get("allowance")),
            raw=raw,
            published=None if publication is None else str(publication["verdict"]),
            published_pr=None if publication is None else int(publication["pr"]),
            review_author=review_author,
            work_category=work_category(raw),
        )


class _Group:
    def __init__(self) -> None:
        self.status: Counter[str] = Counter()
        self.efforts: set[str] = set()
        self.durations: list[float] = []
        self.tokens = [0, 0, 0]
        self.landed = 0
        self.verdicts: Counter[str] = Counter()
        self.never_started_reasons: Counter[str] = Counter()
        self.no_deliverable_causes: Counter[str] = Counter()
        self.unparsed_reasons: Counter[str] = Counter()
        self.review_evidence_absent: Counter[str] = Counter()
        self.unparsed_samples: dict[str, tuple[tuple[datetime, str], str, str]] = {}
        self.priorities: Counter[str] = Counter()
        self.findings_n = 0
        self.allowance: Counter[str] = Counter()
        self.points = 0.0

    def add(self, row: _Row) -> None:
        self.status[row.status] += 1
        self.efforts.add(row.effort)
        if row.status == NEVER_STARTED:
            reason = row.raw.get("never_started_reason")
            code = reason if isinstance(reason, str) and reason in START_REFUSAL_CODES else "unknown"
            self.never_started_reasons[code] += 1
        if row.status == "no_deliverable":
            self.no_deliverable_causes[row.raw.get("no_deliverable_cause") or "no_commits_or_unknown"] += 1
        if row.duration is not None:
            self.durations.append(row.duration)
        self.tokens = [a + b for a, b in zip(self.tokens, row.tokens, strict=True)]
        self.landed += row.landed
        if row.review is not None:
            verdict, priorities, reason, sample = row.review
            key_reason = reason if reason is not None and reason in UNPARSED_REASON_KEYS else "unknown"
            if row.raw.get("review_evidence_absent") is True:
                self.review_evidence_absent[key_reason] += 1
            else:
                self.verdicts[verdict] += 1
                if verdict != "unparsed" and priorities is not None:
                    self.priorities.update(priorities)
                    self.findings_n += 1
                elif verdict == "unparsed":
                    self.unparsed_reasons[key_reason] += 1
                    if sample is not None and key_reason in UNPARSED_REASONS:
                        order = _review_order(row)
                        prev = self.unparsed_samples.get(key_reason)
                        if prev is None or order < prev[0]:
                            self.unparsed_samples[key_reason] = (order, sample, row.effort)
        if row.role == "write" and row.allowance is not None:
            if row.allowance[1] < 0:  # the weekly window reset between the readings
                self.allowance["reset_crossed"] += 1
            else:
                self.allowance["tasks"] += 1
                self.allowance["landed"] += row.landed
                self.points += row.allowance[1]

    def merge(self, other: _Group) -> _Group:
        """Add another group's tasks: one pass over the rows, then cheap merges, builds every coarser group."""
        self.status.update(other.status)
        self.efforts.update(other.efforts)
        self.durations.extend(other.durations)
        self.tokens = [a + b for a, b in zip(self.tokens, other.tokens, strict=True)]
        self.landed += other.landed
        self.verdicts.update(other.verdicts)
        self.never_started_reasons.update(other.never_started_reasons)
        self.no_deliverable_causes.update(other.no_deliverable_causes)
        self.unparsed_reasons.update(other.unparsed_reasons)
        self.review_evidence_absent.update(other.review_evidence_absent)
        for reason, item in other.unparsed_samples.items():
            prev = self.unparsed_samples.get(reason)
            if prev is None or item[0] < prev[0]:
                self.unparsed_samples[reason] = item
        self.priorities.update(other.priorities)
        self.findings_n += other.findings_n
        self.allowance.update(other.allowance)
        self.points += other.points
        return self

    def to_dict(self, role: str, *, include_samples: bool = False) -> dict[str, Any]:
        tasks = sum(self.status.values())
        seconds = sum(self.durations)
        hours = seconds / 3600
        # Only started attempts belong in the runtime denominator.
        started = tasks - self.status[NEVER_STARTED]
        untimed = started - len(self.durations)
        out: dict[str, Any] = {
            "tasks": tasks, "low_sample": tasks < LOW_SAMPLE,
            "status": {name: self.status[name] for name in (*STATUSES, "other")},
            "never_started_reasons": dict(sorted(self.never_started_reasons.items())),
            "not_done": _rate(tasks - self.status["done"], tasks),
            "no_deliverable": _rate(self.status["no_deliverable"], tasks),
            "no_deliverable_causes": {cause: self.no_deliverable_causes[cause] for cause in NO_DELIVERABLE_CAUSES},
            "wall_seconds": {"p25": _percentile(self.durations, 0.25), "median": _median(self.durations),
                             "p75": _percentile(self.durations, 0.75), "p90": _percentile(self.durations, 0.9),
                             "total_hours": round(hours, 2), "total_seconds": round(seconds, 1),
                             "n": len(self.durations)},
            "tokens": dict(zip(("fresh_input", "cached_input", "output"), self.tokens, strict=True)),
        }
        if role == "write":
            # The strict rate stays unknown when any duration is missing, so a gap is never stored as zero.
            # The observed rate uses the recorded hours and says how many tasks were left out.
            observed = round(hours / self.landed, 2) if self.landed and self.durations else None
            out.update(
                landed=self.landed, landed_rate=_rate(self.landed, tasks),
                wall_hours_per_landed={**_rate(hours, self.landed, 2), **({"value": None} if untimed else {})},
                wall_hours_observed={"value": observed if _timing_shown(started, untimed) else None,
                                     "n": self.landed, "timed_tasks": len(self.durations),
                                     "untimed_tasks": untimed},
                output_tokens_per_landed=_rate(self.tokens[2], self.landed, 0),
                fresh_input_tokens_per_landed=_rate(self.tokens[0], self.landed, 0),
                allowance_pct_points_per_landed=_rate(self.points, self.allowance["landed"], 2),
            )
        else:
            # A verdict alone attests no findings count.
            parsed = sum(self.verdicts[v] for v in VERDICTS[:3])
            out.update(
                verdicts={name: self.verdicts[name] for name in VERDICTS},
                unparsed_reasons={name: self.unparsed_reasons[name] for name in UNPARSED_REASON_KEYS},
                review_evidence_absent=dict(sorted(self.review_evidence_absent.items())),
                findings=sum(self.priorities.values()) if self.findings_n else None,
                findings_n=self.findings_n,
                approve_rate=_rate(self.verdicts["correct"], parsed),
                blocking_per_review=_rate(sum(self.priorities[p] for p in BLOCKING), self.findings_n),
                p0_p2_per_review=_rate(sum(self.priorities[p] for p in P0_P2), self.findings_n),
            )
            if include_samples:
                out["unparsed_samples"] = {
                    name: self.unparsed_samples[name][1]
                    for name in UNPARSED_REASONS if name in self.unparsed_samples
                }
                out["unparsed_sample_efforts"] = {name: self.unparsed_samples[name][2]
                                                  for name in out["unparsed_samples"]}
        return out


def _ordered(groups: Mapping[Any, _Group]) -> list[tuple[Any, _Group]]:
    return sorted(groups.items(), key=lambda item: (-sum(item[1].status.values()), item[0]))


# (model, role, effort, class): the finest split; every other model figure is a merge of these.
_Fine = dict[tuple[str, str, str, str], _Group]


def _fine(rows: Iterable[_Row]) -> _Fine:
    fine: _Fine = defaultdict(_Group)
    for row in rows:
        fine[(row.model, row.role, row.effort, row.task_class)].add(row)
    return fine


def _bounded(fine: _Fine) -> _Fine:
    """The same groups under /metrics labels: a model outside the catalog's known values is ``other``."""
    bounded: _Fine = defaultdict(_Group)
    for (model, role, effort, task_class), group in fine.items():
        bounded[(metric_model(model), role, effort, task_class)].merge(group)
    return bounded


def _models(fine: _Fine, *, include_samples: bool = True) -> list[dict[str, Any]]:
    """Model and class totals use known effort. The per-effort rows also include unknown effort."""
    totals: dict[tuple[str, str], _Group] = defaultdict(_Group)
    classes: dict[tuple[str, str], dict[str, _Group]] = defaultdict(lambda: defaultdict(_Group))
    efforts: dict[tuple[str, str], dict[str, _Group]] = defaultdict(lambda: defaultdict(_Group))
    effort_classes: dict[tuple[str, str, str], dict[str, _Group]] = defaultdict(dict)
    for (model, role, effort, task_class), group in fine.items():
        key = (model, role)
        total = totals[key]
        if effort != UNKNOWN_EFFORT:
            total.merge(group)
            classes[key][task_class].merge(group)
        efforts[key][effort].merge(group)
        effort_classes[(*key, effort)][task_class] = group

    def by_class(groups: Mapping[str, _Group], role: str) -> list[dict[str, Any]]:
        return [{"class": name, "efforts": sorted(group.efforts), **group.to_dict(role)}
                for name, group in _ordered(groups)]

    return [
        {"model": model, "identity": identity(model), "role": role, "effort": ALL_EFFORTS, "efforts": sorted(group.efforts),
         **group.to_dict(role, include_samples=include_samples),
         "by_effort": [{"effort": effort, **cls.to_dict(role),
                        "by_class": by_class(effort_classes[(model, role, effort)], role)}
                       for effort, cls in _ordered(efforts[(model, role)])],
         "by_class": by_class(classes[(model, role)], role)}
        for (model, role), group in _ordered(totals)
    ]


# A published verdict as the parsed verdict it stands for.
_OF_RECORD = {"APPROVED": "correct", "CHANGES_REQUESTED": "incorrect", "BLOCKED": "uncertain"}
_Review = tuple[datetime, str, str, Counter[str] | None, str, str, datetime, str]


def _outcome(by_head: Mapping[str, list[_Review]]) -> dict[str, Any] | None:
    """A PR's outcome over its rounds (the distinct heads, ordered by their first review's start)."""
    heads = sorted((sorted(reviews, key=lambda r: r[:2]) for reviews in by_head.values()),
                   key=lambda reviews: reviews[0][:2])
    _, _, verdict, _, reviewer, review_class, first_moment, first_effort = heads[0][0]
    efforts = {r[7] for head in heads for r in head}
    # Dropping individual rounds would change the first round or turn an approval into a block.
    if UNKNOWN_EFFORT in efforts or any(retired_subscription_model(r[4]) for head in heads for r in head):
        return None
    after_block = None
    if verdict != "correct":
        after_block = ("approved_on_same_head" if any(r[2] == "correct" for r in heads[0][1:])
                       else "approved_on_new_head" if any(r[2] == "correct" for h in heads[1:] for r in h)
                       else "not_approved")
    return {
        "rounds": len(heads), "first": verdict,
        "reviewer": reviewer, "class": review_class, "week": week_of(first_moment), "first_at": first_moment,
        "effort": first_effort, "review_efforts": sorted(efforts),
        "after_block": after_block,
        "approved": any(r[2] == "correct" for h in heads for r in h),
        # Findings of each round: the head's first review.
        "blocking": sum(h[0][3][p] for h in heads if h[0][3] is not None for p in BLOCKING),
        "p0_p2": sum(h[0][3][p] for h in heads if h[0][3] is not None for p in P0_P2),
        "findings_known": all(h[0][3] is not None for h in heads),
    }


def _prs(
    rows: Iterable[_Row],
    *,
    of_record: bool = False,
    include_published_pr: bool = False,
) -> list[dict[str, Any]]:
    """One outcome per reviewed PR. Rounds are the distinct pinned heads, ordered by their first review's start; the
    first round is the earliest review of the earliest head, and its reviewer and review class are the ones the
    matrix splits by.

    By default the cohort is the PR's parsed replies that name an explicit PR (an unparsed reply is no round). With
    ``include_published_pr`` (used by the code-quality headline so it agrees with the reviewer-author scorecard,
    #2527), a parsed branch-only review whose publication ledger entry resolves its PR joins that same PR identity.
    With ``of_record`` it is the PR's published reviews alone: each counts by the verdict the recorder published, an
    unparsed one with unknown findings, and the authors, rounds and first review (``first_at``, which places the PR
    in a window) are theirs. ``key`` (repository, PR) says which PR an outcome is, so cohorts can be compared; it is
    never served.
    """
    prs: dict[tuple[str, str], dict[str, Any]] = defaultdict(lambda: {"authors": set(), "heads": defaultdict(list)})
    never = datetime.max.replace(tzinfo=UTC)
    for row in rows:
        if row.review is None:
            continue
        repo = str(row.raw.get("repo") or "public")
        if of_record:
            # A published review joins its PR by the PR it was published on, even when its row names none.
            if row.published is None or row.review_author is None:
                continue
            key, author, verdict = (repo, str(row.published_pr)), row.review_author, _OF_RECORD[row.published]
            seen_at = row.started or never
        elif include_published_pr:
            pr_key = _scorecard_pr_key(row)
            if pr_key is None or row.review_author is None or row.review[0] == "unparsed":
                continue
            key, author, verdict = (pr_key[0], str(pr_key[1])), row.review_author, row.review[0]
            seen_at = row.started or row.moment or never
        else:
            if row.author is None or row.review[0] == "unparsed":
                continue
            key, author, verdict = (repo, str(row.raw.get("pr"))), row.author, row.review[0]
            seen_at = row.started or never
        entry = prs[key]
        entry["authors"].add(author)
        entry["heads"][row.raw.get("pinned_head") or row.task_id].append(
            (seen_at, row.task_id, verdict, row.review[1], row.model, row.task_class, row.moment, row.effort))
    return [{"author": "+".join(sorted(entry["authors"])), "key": key, **outcome}
            for key, entry in prs.items()
            if not any(retired_subscription_model(author) for author in entry["authors"])
            and (outcome := _outcome(entry["heads"])) is not None]


AFTER_BLOCK = ("approved_on_new_head", "approved_on_same_head", "not_approved")


def _count_author_result(counts: Counter[str], pr: Mapping[str, Any]) -> None:
    counts["prs"] += 1
    counts["rounds"] += pr["rounds"]
    counts["approved"] += pr["approved"]
    counts["first_round_approved"] += pr["first"] == "correct"
    if pr["findings_known"]:
        counts["findings_known"] += 1
        counts["blocking"] += pr["blocking"]
        counts["p0_p2"] += pr["p0_p2"]


def _author_quality(counts: Counter[str]) -> dict[str, Any]:
    prs, known = counts["prs"], counts["findings_known"]
    return {"prs": prs, "low_sample": prs < LOW_SAMPLE,
            "rounds_per_pr": _rate(counts["rounds"], prs, 2),
            "approved_eventually": _rate(counts["approved"], prs),
            "first_round_approved": _rate(counts["first_round_approved"], prs),
            "blocking_per_pr": _rate(counts["blocking"], known, 2),
            "p0_p2_per_pr": _rate(counts["p0_p2"], known, 2)}


def _authors(prs: Iterable[Mapping[str, Any]], name: Callable[[str], str] = str) -> list[dict[str, Any]]:
    """Author-side review outcomes per author model (a PR with two author models is grouped under ``a+b``)."""
    by_author: dict[str, Counter[str]] = defaultdict(Counter)
    efforts: dict[str, set[str]] = defaultdict(set)
    for pr in prs:
        author = name(pr["author"])
        counts = by_author[author]
        efforts[author].update(pr["review_efforts"])
        _count_author_result(counts, pr)
        if pr["after_block"] is not None:
            counts["blocked"] += 1
            counts[pr["after_block"]] += 1
    return [
        {"model": author, "identity": identity(author), "review_efforts": sorted(efforts[author]), **_author_quality(c),
         # After a first round that did not approve: did a later round approve a new head (the author changed the
         # code), the same head (approved without a change), or nothing yet in this window?
         "after_blocked_first_round": {"blocked": c["blocked"],
                                       **{outcome: _rate(c[outcome], c["blocked"]) for outcome in AFTER_BLOCK}}}
        for author, c in sorted(by_author.items(), key=lambda item: (-item[1]["prs"], item[0]))
    ]


def _matrix(prs: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """First-round approval per (author, first reviewer, review class), and per pair over every class (``all``)."""
    cells: dict[tuple[str, str, str], list[int]] = defaultdict(lambda: [0, 0])
    efforts: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    for pr in prs:
        for review_class in (ALL_CLASSES, pr["class"]):
            key = (pr["author"], pr["reviewer"], review_class)
            cell = cells[key]
            efforts[key].add(pr["effort"])
            cell[0] += pr["first"] == "correct"
            cell[1] += 1
    return [{"author": author, "reviewer": reviewer, "class": review_class, "approved": approved,
             "review_efforts": sorted(efforts[(author, reviewer, review_class)]),
             "first_round_approved": _rate(approved, n)}
            for (author, reviewer, review_class), (approved, n) in sorted(cells.items())]


FINDING_OUTCOMES = ("fixed", "dismissed", "open", "unknown")
# Holds for every window: the rows carry no seeded or known-answer defect result.
PLANTED_DEFECT_RECALL = {
    "value": None, "status": "unknown",
    "missing_input": "planted-defect results per reviewer: the summary rows record none. A review-eval run "
                     "(lu_machinery/bakeoff/review_eval.py over docs/review-eval) writes per-seat recall to its "
                     "own output directory, which this route does not read.",
}


def _blocking_reviews(rows: Iterable[_Row]) -> Iterator[tuple[_Row, list[_Row], list[str] | None, int | None]]:
    """Each blocking review of record (a review whose CHANGES_REQUESTED verdict the recorder published at its head,
    by the publication ledger), the same PR's published reviews that finished after it (in finish order), the path
    digests of its P0-P1 findings (None when the row has none) and its P0-P1 count (None when unknown). A review
    counts by its finish (``moment``): a review that started later can finish first."""
    prs: dict[tuple[str, str], list[_Row]] = defaultdict(list)
    for row in rows:
        if row.review is not None and row.published is not None and row.review_author is not None:
            prs[(str(row.raw.get("repo") or "public"), str(row.published_pr))].append(row)
    for reviews in prs.values():
        reviews.sort(key=lambda r: (r.moment, r.task_id))
        for row in reviews:
            if row.published != "CHANGES_REQUESTED":
                continue
            priorities = cast(tuple[str, Counter[str] | None, str | None, str | None], row.review)[1]
            stored = row.raw["review"].get("blocking_paths") if isinstance(row.raw.get("review"), Mapping) else None
            count = None if priorities is None else sum(priorities[p] for p in BLOCKING)
            later = [other for other in reviews if other.moment > row.moment]
            yield row, later, stored if isinstance(stored, list) else None, count


def _resolution(row: _Row, later: list[_Row]) -> _Row | None:
    """The same reviewer's first later published approval of the PR at another head: the reviewer's own word that its
    findings are settled. An approval of the blocked head itself never settles them: the verdict recorder refuses an
    APPROVE at a head with a recorded rejection (``record_cf_verdict.require_no_same_head_rejection``)."""
    blocked = row.raw.get("pinned_head")
    return next((other for other in later if other.model == row.model and other.published == "APPROVED"
                 and other.raw.get("pinned_head") != blocked), None)


def head_pairs(rows: Iterable[_Row]) -> set[_HeadPair]:
    """The (repository, blocked head, approving head) pairs whose file changes decide a finding's outcome: only
    known-effort blocking reviews that kept the paths of at least one P0-P1 finding need one."""
    pairs: set[_HeadPair] = set()
    for row, later, paths, _ in _blocking_reviews(rows):
        if row.effort == UNKNOWN_EFFORT or not paths:
            continue
        approval = _resolution(row, later)
        blocked = row.raw.get("pinned_head")
        approved = approval.raw.get("pinned_head") if approval else None
        if isinstance(blocked, str) and isinstance(approved, str):
            pairs.add((str(row.raw.get("repo") or "public"), blocked, approved))
    return pairs


# What became of a blocking finding by its author's label (``record_cf_verdict finding-outcome``): the labels, plus a
# label a later review contested.
LABEL_OUTCOMES = (*FINDING_OUTCOME_LABELS, "contested")


@dataclass(frozen=True)
class _Outcomes:
    """The finding-outcome ledger: attributed run-bound labels keyed by (review task, repository identity, PR,
    finding id, head, started_at) to (reviewer model, label, recorded time), each run-bound contested finding's
    earliest contest time, and attributed blocking-finding requirements keyed by (review task, repository identity,
    PR, head, started_at) to (reviewer model, finding ids, recorded time)."""
    labels: Mapping[tuple[str, int | str, int, str, str, datetime], tuple[str, str, datetime]] = field(default_factory=dict)
    contests: Mapping[tuple[str, int | str, int, str, str, datetime], datetime] = field(default_factory=dict)
    requirements: Mapping[tuple[str, int | str, int, str, datetime], tuple[str, tuple[str, ...], datetime]] = field(
        default_factory=dict)


def _label_outcomes(outcomes: _Outcomes, *, since: datetime, until: datetime,
                    name: Callable[[str], str] = str) -> list[dict[str, Any]]:
    """Per reviewer model: author outcome labels recorded in ``[since, until)``, counted directly from the label
    lines' stored ``reviewer_model`` with no join to the rows or publication ledgers, plus ``unlabelled`` counts
    for required blocking findings from attributed blocking verdicts confirmed in ``publications.jsonl`` whose
    publication time falls in ``[since, until)`` and that carry no known author label before ``until``. A label
    contested before ``until`` counts as ``contested``; ``real_precision`` is ``fixed`` over
    ``fixed + wrong + invented + no_live_trigger`` (unlabelled findings never count as real and never enter the
    precision denominator)."""
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    unlabelled: Counter[str] = Counter()
    for finding_key, (reviewer_model, label, recorded_at) in outcomes.labels.items():
        if recorded_at < since or recorded_at >= until or retired_subscription_model(reviewer_model):
            continue
        contested_at = outcomes.contests.get(finding_key)
        bucket = "contested" if contested_at is not None and contested_at < until else label
        counts[name(reviewer_model)][bucket] += 1
    for (task_id, repo_id, pr, head, started_at), (reviewer_model, finding_ids, recorded_at) in outcomes.requirements.items():
        if recorded_at < since or recorded_at >= until or retired_subscription_model(reviewer_model):
            continue
        reviewer_bucket = name(reviewer_model)
        for finding_id in finding_ids:
            labelled = outcomes.labels.get((task_id, repo_id, pr, finding_id, head, started_at))
            if labelled is None or labelled[2] >= until:
                unlabelled[reviewer_bucket] += 1
    models = sorted(
        set(counts) | set(unlabelled),
        key=lambda model: (-(sum(counts[model].values()) + unlabelled[model]), model),
    )
    out = []
    for model in models:
        tally = counts[model]
        real = sum(tally[label] for label in REAL_OUTCOME_LABELS)
        judged = sum(tally[label] for label in PRECISION_DENOMINATOR_LABELS)
        out.append({
            "model": model, "identity": identity(model),
            "labels": {label: tally[label] for label in LABEL_OUTCOMES},
            "unlabelled": unlabelled[model],
            "real_precision": _rate(real, judged), "real_precision_ci": _wilson(real, judged),
        })
    return out


def _finding_outcomes(rows: Iterable[_Row], touched: Mapping[_HeadPair, frozenset[str]],
                      name: Callable[[str], str] = str) -> list[dict[str, Any]]:
    """Per reviewer model: what became of each P0-P1 finding of its blocking reviews of record.

    Only published verdicts count. A parsed blocking reply with no publication recorded (an unpublished run, or one
    from before the ledger) is of unknown publication: it adds to ``reviews_unknown_publication`` and to nothing
    else. The outcome waits for the same reviewer's later approval of the PR at another head. ``fixed``: that head changed
    the finding's file. ``dismissed``: it left the file unchanged. ``open``: no such approval yet. ``unknown``: the
    row keeps no finding paths, or a head is missing from the row or the local checkout. Of the blocking reviews with
    finding paths, ``reviews_approved_later`` have such an approval and ``reviews_approved_later_read`` of those had
    their changed files read. Precision is fixed over fixed plus dismissed. Findings settle on the reviewer ids as recorded; ``name`` (the page's label bucket) applies
    only when the counts are grouped, so one reviewer's approval never settles another's finding.
    """
    rows = list(rows)
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    efforts: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        # A formal review names its author's model; one dispatched by branch alone has no PR until a publication
        # supplies it, so the author model, not the PR, decides.
        if (row.effort != UNKNOWN_EFFORT and row.published is None and row.review_author is not None and row.review is not None
                and row.review[0] == "incorrect"):
            model = name(row.model)
            counts[model]["unknown_publication"] += 1
            efforts[model].add(row.effort)
    for row, later, paths, count in _blocking_reviews(rows):
        if row.effort == UNKNOWN_EFFORT:
            continue
        model = name(row.model)
        tally = counts[model]
        efforts[model].add(row.effort)
        tally["reviews"] += 1
        if paths is None:
            tally["unknown"] += count or 0
            tally["reviews_without_paths"] += 1
            continue
        approval = _resolution(row, later)
        blocked = row.raw.get("pinned_head")
        approved = approval.raw.get("pinned_head") if approval else None
        if approval is None:
            tally["open"] += len(paths)
            continue
        changed = touched.get((str(row.raw.get("repo") or "public"), str(blocked), str(approved)))
        if paths:
            tally["reviews_approved_later"] += 1
            tally["reviews_approved_later_read"] += changed is not None
        if changed is None:
            tally["unknown"] += len(paths)
        else:
            for path in paths:
                tally["fixed" if path in changed else "dismissed"] += 1
    out = []
    for model, tally in sorted(counts.items(), key=lambda item: (-item[1]["reviews"], item[0])):
        decided = tally["fixed"] + tally["dismissed"]
        out.append({
            "model": model, "identity": identity(model), "efforts": sorted(efforts[model]),
            "blocking_reviews": tally["reviews"],
            "reviews_unknown_publication": tally["unknown_publication"],
            "reviews_without_paths": tally["reviews_without_paths"],
            "reviews_approved_later": tally["reviews_approved_later"],
            "reviews_approved_later_read": tally["reviews_approved_later_read"],
            "blocking_findings": sum(tally[outcome] for outcome in FINDING_OUTCOMES),
            **{outcome: tally[outcome] for outcome in FINDING_OUTCOMES},
            "precision": _rate(tally["fixed"], decided), "precision_ci": _wilson(tally["fixed"], decided),
        })
    return out


_RISK_ORDER = ("critical", "high", "medium", "low")


def _risk(review_class: str) -> str:
    """The risk tier of a review class (``profile/risk``); a class that names none is ``other``."""
    return review_class.split("/", 1)[1] if "/" in review_class else OTHER


def _author_risks(record_prs: Iterable[Mapping[str, Any]], prs: Iterable[Mapping[str, Any]],
                  name: Callable[[str], str] = str) -> list[dict[str, Any]]:
    """Per author of record: outcomes by landed diff size and the risk tier of the PR's first
    published review, all from published reviews (``_prs(of_record=True)``); and per author the PRs of the parsed
    cohort ``prs`` that ``record_prs`` lacks, which these tiers leave out (``prs_without_review_of_record``): in a
    window, a PR with no published review at all, or whose first published review came before the window."""
    record_prs = list(record_prs)
    recorded = {pr["key"] for pr in record_prs}
    cells: dict[str, dict[str, Counter[str]]] = defaultdict(lambda: defaultdict(Counter))
    efforts: dict[tuple[str, str], set[str]] = defaultdict(set)
    sizes: dict[tuple[str, str, str], Counter[str]] = defaultdict(Counter)
    size_efforts: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    without_record: Counter[str] = Counter(name(pr["author"]) for pr in prs if pr["key"] not in recorded)
    for pr in record_prs:
        author, risk = name(pr["author"]), _risk(pr["class"])
        key = author, risk, pr.get("diff_size", "unknown")
        efforts[(author, risk)].update(pr["review_efforts"])
        size_efforts[key].update(pr["review_efforts"])
        _count_author_result(cells[author][risk], pr)
        _count_author_result(sizes[key], pr)

    def order(risk: str) -> tuple[int, str]:
        return (_RISK_ORDER.index(risk) if risk in _RISK_ORDER else len(_RISK_ORDER), risk)

    def total(author: str) -> int:
        return sum(c["prs"] for c in cells.get(author, {}).values())

    return [{"model": author, "identity": identity(author), "prs_without_review_of_record": without_record[author],
             "by_risk": [{"risk": risk, "review_efforts": sorted(efforts[(author, risk)]), **_author_quality(c),
                          "by_size": [{"size": size, "review_efforts": sorted(size_efforts[(author, risk, size)]),
                                       **_author_quality(sizes[(author, risk, size)])}
                                      for size in _SIZE_ORDER if (author, risk, size) in sizes]}
                         for risk, c in sorted(cells.get(author, {}).items(), key=lambda item: order(item[0]))]}
            for author in sorted(set(cells) | set(without_record), key=lambda a: (-total(a), a))]


def _is_code_pr_class(cls: object) -> bool:
    """True when a PR review class belongs to the code/infra cohort (never Ukrainian/content reviews)."""
    value = str(cls or "").strip().lower()
    return value.startswith(("code/", "infra/")) or value in {"code", "infra", "code-review"}


def _is_ukrainian_pr_class(cls: object) -> bool:
    """True when a PR review class identifies Ukrainian/curriculum content."""
    value = str(cls or "").strip().lower()
    return value.startswith("ukrainian/") or "ukrainian" in value


def _merge_outcomes(landing: Landing, rows: Iterable[_Row], record_prs: Iterable[Mapping[str, Any]],
                    until: datetime, *, code_only: bool = False,
                    published_ukrainian_prs: Iterable[tuple[str, str]] = ()) -> list[tuple[str, datetime, bool]]:
    """One observation per attributed merge with a full seven days of local follow-up."""
    excluded_prs = frozenset(published_ukrainian_prs) if code_only else frozenset()
    writers = {}
    deliveries: dict[tuple[str, str], set[str]] = defaultdict(set)
    for row in rows:
        if row.role != "write":
            continue
        if code_only and row.work_category not in {"code_writing", "infra_engineering"}:
            continue
        repo = row.raw.get("repo") or "public"
        writers[repo, row.task_id] = row.model
        if delivery := row.raw.get("landing"):
            deliveries[repo, delivery["merge_sha"]].add(row.model)
    recorded_classes = {
        pr["key"]: str(pr.get("class") or "")
        for pr in record_prs
    }
    reviewed_authors = {
        pr["key"]: pr["author"]
        for pr in record_prs
        if not code_only or _is_code_pr_class(pr.get("class"))
    }
    by_sha = {(repo, pr.sha): number for (repo, number), pr in landing.prs.items()}
    reworked: set[tuple[str, str]] = set()
    earlier: dict[tuple[str, str], _MergedPR] = {}
    # Mainline order distinguishes two merges with the same second-resolution timestamp.
    for (repo, own_number), followup in reversed(landing.prs.items()):
        if followup.at >= until:
            continue
        reverted = {by_sha[repo, sha] for sha in followup.reverted_shas if (repo, sha) in by_sha}
        for number in followup.references | reverted:
            if (pr := earlier.get((repo, number))) and timedelta(0) <= followup.at - pr.at <= _REWORK_WINDOW:
                reworked.add((repo, number))
        earlier[repo, own_number] = followup
    outcomes = []
    for (repo, number), pr in landing.prs.items():
        if code_only:
            if (repo, number) in excluded_prs:
                continue
            rec_cls = recorded_classes.get((repo, number))
            if rec_cls is not None and not _is_code_pr_class(rec_cls):
                continue
        eligible_at = pr.at + _REWORK_WINDOW
        if eligible_at >= until or repo not in landing.observed_through or eligible_at > landing.observed_through[repo]:
            continue
        authors = {writers[repo, task] for task in pr.task_ids if (repo, task) in writers}
        authors.update(deliveries.get((repo, pr.sha), ()))
        author = "+".join(sorted(authors)) or reviewed_authors.get((repo, number))
        if author:
            outcomes.append((author, eligible_at, (repo, number) in reworked))
    return outcomes


def _post_merge_rework(outcomes: Iterable[tuple[str, datetime, bool]], since: datetime,
                       name: Callable[[str], str] = str) -> list[dict[str, Any]]:
    totals: Counter[str] = Counter()
    reworked: Counter[str] = Counter()
    for model, eligible_at, had_rework in outcomes:
        if eligible_at >= since:
            author = name(model)
            totals[author] += 1
            reworked[author] += had_rework
    return [{"model": model, "identity": identity(model), "reworked": reworked[model],
             "rate": _rate(reworked[model], n)} for model, n in sorted(totals.items(), key=lambda item: (-item[1], item[0]))]


@dataclass(frozen=True)
class _Meter:
    """One pool reading on a write task: the remaining percentage at start and at finish."""
    start: datetime
    end: datetime
    start_pct: float
    finish_pct: float
    landed: bool


def _meter(row: _Row) -> _Meter | None:
    """The task's pool interval, or None when a reading is missing.

    A finish above the start is a reset. The interval still joins a cluster, so a task running inside another
    one can show that the meter reset during the outer task.
    """
    block = row.raw.get("allowance")
    if not isinstance(block, Mapping):
        return None
    ends = []
    for side in ("start", "finish"):
        reading = block.get(side)
        value = reading.get("remaining_pct") if isinstance(reading, Mapping) else None
        if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
            return None
        ends.append(float(value))
    start = row.started or row.moment
    end = row.moment if row.moment >= start else start
    return _Meter(start, end, ends[0], ends[1], row.landed)


@dataclass(frozen=True)
class _Cluster:
    """Overlapping write tasks on one pool, charged once when the meter stays readable."""
    pool: str
    rows: tuple[_Row, ...]
    points: float | None


def _rises(by_time: Mapping[datetime, set[float]]) -> bool:
    """Whether a reading is above any reading at an earlier time; each time holds exactly one reading.

    One pass in time order against the lowest earlier reading, instead of comparing every pair of a cluster's
    readings: a long overlapping run has hundreds of them."""
    lowest = math.inf
    for at in sorted(by_time):
        (pct,) = by_time[at]
        if pct > lowest:
            return True
        lowest = min(lowest, pct)
    return False


def _clusters(rows: list[_Row]) -> list[_Cluster]:
    """One cluster per overlapping run, built once per pool across every model.

    A later pool reading above an earlier one, including a rise between two tasks, means the weekly window
    reset inside the cluster. Readings that share a timestamp and disagree have no order, so that cluster's
    points stay unknown too. A cluster shared by more than one model, effort or class cannot be split from
    these rows, so a subgroup that only partly owns it is unknown too.
    """
    by_pool: dict[str, list[tuple[_Meter, _Row]]] = defaultdict(list)
    for row in rows:
        if row.role != "write" or row.allowance is None:
            continue
        meter = _meter(row)
        if meter is not None:
            by_pool[row.allowance[0]].append((meter, row))
    built: list[_Cluster] = []
    for pool, timed in by_pool.items():
        timed.sort(key=lambda item: (item[0].start, item[0].end, item[1].task_id))
        groups: list[list[tuple[_Meter, _Row]]] = []
        cluster_end: datetime | None = None
        for meter, row in timed:
            if cluster_end is not None and meter.start <= cluster_end:
                groups[-1].append((meter, row))
                if meter.end > cluster_end:
                    cluster_end = meter.end
                continue
            groups.append([(meter, row)])
            cluster_end = meter.end
        for group in groups:
            meters = [meter for meter, _row in group]
            members = tuple(row for _meter, row in group)
            earliest = min(meters, key=lambda meter: (meter.start, meter.end))
            latest = max(meters, key=lambda meter: meter.end)
            events = [(meter.start, meter.start_pct) for meter in meters]
            events.extend((meter.end, meter.finish_pct) for meter in meters)
            by_time: dict[datetime, set[float]] = defaultdict(set)
            for at, pct in events:
                by_time[at].add(pct)
            # A tie has no order: the higher reading may be the later one, which is a reset.
            unordered = any(len(pcts) > 1 for pcts in by_time.values())
            # A later reading above an earlier one is a reset, including a rise between two tasks.
            reset = unordered or _rises(by_time) or any(meter.finish_pct > meter.start_pct for meter in meters)
            net = earliest.start_pct - latest.finish_pct
            built.append(_Cluster(pool, members, None if reset or net < 0 else net))
    return built


class _WindowAllowance:
    """One window's overlap groups. read_rows keeps one row per task id, and the page
    projection changes labels only, so all views can look up the same clusters by task id.
    """

    def __init__(self, rows: list[_Row]) -> None:
        self.clusters = _clusters(rows)
        self.owner = {row.task_id: i for i, cluster in enumerate(self.clusters) for row in cluster.rows}

    def facts(self, rows: list[_Row]) -> dict[str, Any]:
        """A partial or unreadable cluster makes points unknown. Resets still touch their cluster."""
        selected = {row.task_id for row in rows}
        resets = sum(1 for row in rows if row.allowance is not None and row.allowance[1] < 0)
        points = 0.0
        known = True
        tasks = landed = overlapped = 0
        # Visit the touched clusters in their listed order, so the points add up in the same order as a full scan.
        for position in sorted({self.owner[task] for task in selected if task in self.owner}):
            cluster = self.clusters[position]
            members = [row for row in cluster.rows if row.task_id in selected]
            tasks += len(members)
            landed += sum(row.landed for row in members)
            if len(cluster.rows) > 1:
                overlapped += len(members)
            if len(members) != len(cluster.rows) or cluster.points is None:
                known = False
            else:
                points += cluster.points
        return {"points": round(points, 2) if known else None, "tasks": tasks, "landed": landed,
                "reset_crossed": resets, "overlapped_tasks": overlapped}


def _apply_allowance(entry: dict[str, Any], facts: dict[str, Any]) -> None:
    points = facts["points"]
    entry["allowance_pct_points_per_landed"] = (
        _rate(points, facts["landed"], 2) if points is not None else {"value": None, "n": facts["landed"],
                                                                      "low_sample": facts["landed"] < LOW_SAMPLE})
    entry["allowance_overlapped_tasks"] = facts["overlapped_tasks"]


def _stamp_allowance(models: list[dict[str, Any]], rows: list[_Row], allowance: _WindowAllowance, *,
                     model_of: Callable[[str], str] = lambda model: model) -> None:
    """Replace the summed per-task allowance with one net drop per overlapping cluster.

    The write rows are grouped once by (model, effort, class), so each table entry reads only its own groups
    instead of testing every row; a whole-window snapshot has thousands of entries and tens of thousands of rows."""
    grouped: dict[str, dict[tuple[str, str], list[_Row]]] = defaultdict(lambda: defaultdict(list))
    for row in rows:
        if row.role == "write" and row.allowance is not None:
            grouped[model_of(row.model)][(row.effort, row.task_class)].append(row)

    def facts(name: str, effort_name: str | None = None, class_name: str | None = None) -> dict[str, Any]:
        members = [row for (effort, task_class), group in grouped.get(name, {}).items()
                   if (effort != UNKNOWN_EFFORT if effort_name is None else effort == effort_name)
                   and (class_name is None or task_class == class_name) for row in group]
        return allowance.facts(members)

    for model in models:
        if model["role"] != "write":
            continue
        name = model["model"]
        _apply_allowance(model, facts(name))
        for effort in model["by_effort"]:
            _apply_allowance(effort, facts(name, effort["effort"]))
            for task_class in effort.get("by_class", []):
                _apply_allowance(task_class, facts(name, effort["effort"], task_class["class"]))
        for task_class in model.get("by_class", []):
            _apply_allowance(task_class, facts(name, None, task_class["class"]))


def _allowance_rows(rows: list[_Row], allowance: _WindowAllowance) -> list[dict[str, Any]]:
    """Weekly allowance spent per landed write task per pool, model and effort.

    A cluster that also contains another model or effort is not split: those rows stay unknown.
    """
    grouped: dict[tuple[str, str, str], list[_Row]] = defaultdict(list)
    for row in rows:
        if row.role == "write" and row.allowance is not None:
            grouped[(row.allowance[0], row.model, row.effort)].append(row)
    table = []
    for (pool, model, effort), grouped_rows in sorted(grouped.items()):
        facts = allowance.facts(grouped_rows)
        points = facts["points"]
        table.append({
            "pool": pool, "model": model, "effort": effort, "tasks": facts["tasks"], "landed": facts["landed"],
            "reset_crossed": facts["reset_crossed"], "low_sample": facts["tasks"] < LOW_SAMPLE,
            "overlapped_tasks": facts["overlapped_tasks"],
            "pct_points_spent": points if points is not None else None,
            "pct_points_per_landed": _rate(points, facts["landed"], 2) if points is not None else {
                "value": None, "n": facts["landed"], "low_sample": facts["landed"] < LOW_SAMPLE},
        })
    return table


def _worker_allowance(clusters: list[_Cluster]) -> dict[str, dict[str, float | int]]:
    """Pool drop per worker-hour across readable write clusters in the planning window."""
    points: defaultdict[str, float] = defaultdict(float)
    hours: defaultdict[str, float] = defaultdict(float)
    tasks: Counter[str] = Counter()
    for cluster in clusters:
        if cluster.points is None or any(
            row.started is None or row.duration is None or row.duration <= 0 for row in cluster.rows
        ):
            continue
        points[cluster.pool] += cluster.points
        hours[cluster.pool] += sum(row.duration or 0 for row in cluster.rows) / 3600
        tasks[cluster.pool] += len(cluster.rows)
    return {pool: {"points_per_hour": points[pool] / total, "tasks": tasks[pool]}
            for pool, total in hours.items()}


_PrKey = tuple[str, int]


def _reviewed_pr(row: _Row) -> _PrKey | None:
    pr = row.raw.get("pr")
    return (row.raw["repo"], pr) if isinstance(pr, int) and pr > 0 else None


_Settlements = Mapping[tuple[str, Any], Mapping[str, Any]]


def _settlements(batch_state_dir: Path, until: datetime, catalog: Mapping[str, FleetRepo] | None) -> _Settlements:
    """The retained public settlement events by run. An unreadable log is empty, so its runs stay undecided."""
    try:
        events = telemetry_reader.settlements(batch_state_dir, "public", today=until, repos=catalog or {})
    except (OSError, ValueError):
        return {}
    return {(event["task_id"], event["run_nonce"]): event for event in events}


def _failed_work(row: _Row, event: Mapping[str, Any] | None, merged: Container[tuple[str, str]],
                 by_task: Mapping[str, _Row]) -> str | None:
    """A failed run's lost class, ``undecided``, or None when its work was used or handed over as planned.

    The status says how a run ended, not whether its work was lost. Three cases prove neither: a pull request that
    has not merged, a run that ended normally with a reply but no commit of its own, and a missing settlement event.
    """
    if row.landed or row.published is not None:
        return None
    if row.status == NEVER_STARTED:
        return "other"  # it recorded no tokens
    if not counts_as_lost_work(row.raw, event=event):
        return None
    if event is None:
        return "undecided"
    cause = event.get("settle_cause")
    if not isinstance(cause, str):
        cause = None
    if event.get("delivery_prs"):
        return None
    if cause == "orchestrator_orphaned_children":
        children = [by_task.get(task) for task in event.get("delegated_children") or ()]
        return None if any(child and (child.landed or child.status == "done") for child in children) else "undecided"
    if row.raw.get("mode") == "workspace-write":
        opened = event.get("opened_prs")
        if any((row.raw["repo"], str(pr)) in merged for pr in opened or ()):
            return None
        if opened is None or opened or cause in COMMIT_COUNT_CAUSES:
            return "undecided"
    if row.status in ("timeout", "cancelled", "crashed", "rate_limited"):
        return "stopped"
    return LOST_CAUSES.get(cause or "", "other")


def _token_work(rows: Sequence[_Row], settlements: _Settlements,
                merged: Container[tuple[str, str]]) -> dict[str, tuple[str, str | None]]:
    """Each task's (work type, waste class) without using task names, model names or reply text."""
    by_task = {row.task_id: row for row in rows}
    published_heads: dict[tuple[str, str], set[int]] = defaultdict(set)
    for row in rows:
        if row.published_pr is not None and isinstance(head := row.raw.get("pinned_head"), str):
            published_heads[row.raw["repo"], head].add(row.published_pr)

    work: dict[str, tuple[str, str | None]] = {}
    for row in rows:
        failed = (_failed_work(row, settlements.get((row.task_id, row.raw.get("run_nonce"))), merged, by_task)
                  if row.status in FAILED_RUNS else None)
        if failed is not None:
            work[row.task_id] = (failed, None) if failed == "undecided" else ("failed_or_empty", failed)
            continue
        if row.published is not None:
            kind = "review_of_record"
        elif row.role == "review":
            # The supplemental dispatch omits the PR and author flags, but pins the exact head.
            # Require a parsed verdict and one published PR on that head in the same repository.
            head = row.raw.get("pinned_head")
            matches = published_heads.get((row.raw["repo"], head)) if isinstance(head, str) else None
            kind = ("supplemental_review" if matches and len(matches) == 1 and row.review is not None
                    and row.review[0] in VERDICTS[:3] and row.raw.get("pr") is None
                    and row.review_author is None else "unclassified_review")
        elif row.raw.get("implementation") is True or row.trailer:
            kind = "implementation"
        else:
            kind = "unclassified_work"
        work[row.task_id] = (kind, kind if kind in TOKEN_WASTE_CLASSES else None)
    return work


def _has_token_reading(row: _Row) -> bool:
    # Old rows encode missing usage as (0, 0, 0), indistinguishable from an actual zero-token reading.
    known = row.raw.get("usage_known")
    if known is None:
        return any(row.tokens) or row.status == NEVER_STARTED
    return known is True


def _token_totals(rows: Sequence[_Row], merged: int | None) -> dict[str, Any]:
    counts = [row.tokens for row in rows if _has_token_reading(row)]
    totals = None
    if counts:
        totals = {field: sum(column) for field, column in zip(TOKEN_FIELDS, zip(*counts, strict=True), strict=True)}
    volume = sum(totals.values()) if totals is not None else None
    return {"tasks": len(rows), "reported_tasks": len(counts), "totals": totals,
            "tokens": volume, "per_merged_pr": round(volume / merged) if volume is not None and merged else None}


_TokenMetricRows = list[tuple[str, str, dict[str, int]]]


def _token_use(rows: list[_Row], work: Mapping[str, tuple[str, str | None]], merged: int | None, *,
               include_metrics: bool) -> tuple[dict[str, Any], _TokenMetricRows, _TokenMetricRows]:
    def model_name(row: _Row) -> str:
        return OTHER if retired_subscription_model(row.model) else _page_model(row.model)

    by_work: dict[str, list[_Row]] = defaultdict(list)
    by_model: dict[str, list[_Row]] = defaultdict(list)
    by_waste: dict[str, list[_Row]] = defaultdict(list)
    by_model_work: dict[tuple[str, str], list[_Row]] = defaultdict(list)
    by_model_waste: dict[tuple[str, str], list[_Row]] = defaultdict(list)
    for row in rows:
        (kind, waste_class), model = work[row.task_id], model_name(row)
        by_work[kind].append(row)
        by_model[model].append(row)
        if waste_class is not None:
            by_waste[waste_class].append(row)
        if include_metrics:
            by_model_work[model, kind].append(row)
            if waste_class is not None:
                by_model_waste[model, waste_class].append(row)
    overall = _token_totals(rows, merged)
    kinds = ("implementation", "review_of_record", "supplemental_review", "failed_or_empty", "undecided",
             "unclassified_review", "unclassified_work")
    work_totals = {kind: _token_totals(by_work[kind], merged) for kind in kinds}

    def shared(group: dict[str, Any]) -> dict[str, Any]:
        amount = group["tokens"]
        return {**group, "share": amount / overall["tokens"]
                if amount is not None and overall["tokens"] else None}

    waste = {kind: shared(work_totals[kind]) for kind in ("failed_or_empty", "supplemental_review")}

    cache = []
    for model, tasks in sorted(by_model.items()):
        group = _token_totals(tasks, None)
        totals = group["totals"]
        input_tokens = totals["fresh_input"] + totals["cached_input"] if totals is not None else 0
        cache.append({"model": model, "tasks": group["tasks"], "reported_tasks": group["reported_tasks"],
                      "ratio": totals["cached_input"] / input_tokens if input_tokens else None})

    largest = nlargest(5, (row for row in rows if _has_token_reading(row)),
                       key=lambda row: (sum(row.tokens), row.task_id))
    report = {
        **overall, "merged_prs": merged, "by_work": {**work_totals, "landing_helpers": None},
        "waste": {**waste, "capped_and_replaced": None},
        "lost_by_cause": {cause: shared(_token_totals(by_waste[cause], None)) for cause in LOST_CLASSES},
        "avoidable_share": None, "cache_by_model": cache,
        "top_tasks": [{"model": model_name(row), "status": row.status, "tokens": sum(row.tokens)}
                      for row in largest],
    }
    metrics, waste_metrics = (
        [(model, kind, totals) for (model, kind), tasks in sorted(groups.items())
         if (totals := _token_totals(tasks, None)["totals"]) is not None]
        for groups in (by_model_work, by_model_waste))
    return report, metrics, waste_metrics


def _review_order(row: _Row) -> tuple[datetime, str]:
    return (row.started or row.moment, row.task_id)


def _verdict_order(row: _Row) -> tuple[bool, datetime, str]:
    """Prefer a parsed verdict on the same head, then the earliest attempt."""
    return (row.review is None or row.review[0] == "unparsed", *_review_order(row))


_Rounds = dict[tuple[str, int, str], int]


@dataclass(frozen=True)
class _ReviewHistory:
    first: dict[_PrKey, _Row]
    prs_by_head: dict[tuple[str, str], set[_PrKey]]
    landed: set[_PrKey]
    rounds: _Rounds


def _review_history(history: list[_Row]) -> _ReviewHistory:
    """Index the scoped history before window selection or page label substitution."""
    rounds = _review_rounds(history)
    first: dict[_PrKey, _Row] = {}
    prs_by_head: dict[tuple[str, str], set[_PrKey]] = defaultdict(set)
    landed: set[_PrKey] = set()
    for row in history:
        head = row.raw.get("pinned_head")
        if row.landed and row.delivery:
            landed.add((row.raw["repo"], row.raw["landing"]["pr"]))
        if row.review is not None and (pr := _reviewed_pr(row)) is not None:
            if head:
                prs_by_head[(pr[0], head)].add(pr)
            if pr not in first or _review_order(row) < _review_order(first[pr]):
                first[pr] = row

    return _ReviewHistory(first, prs_by_head, landed, rounds)


def _review_levels(rows: list[_Row], models: list[dict[str, Any]], history: _ReviewHistory) -> list[dict[str, Any]]:
    """Compare reviews of the same first round and match supplemental results by their exact head."""
    linked: dict[tuple[str, str], list[tuple[_PrKey, _Row]]] = defaultdict(list)
    for row in rows:
        if row.review is None:
            continue
        pr = _reviewed_pr(row)
        head = row.raw.get("pinned_head")
        if pr is None and isinstance(head, str):
            matches = history.prs_by_head.get((row.raw["repo"], head))
            if matches and len(matches) == 1:
                pr = next(iter(matches))
        if pr is not None:
            linked[(row.model, row.effort)].append((pr, row))

    comparisons = []
    for model in models:
        if model["role"] != "review":
            continue
        name = model["model"]
        observed = {level["effort"]: level for level in model["by_effort"]}
        levels = sorted(set(observed) | _model_runtime_levels(name))
        comparisons.append({"model": name, "levels": [
            _review_level(level, observed.get(level), linked[(name, level)], history.first, history.landed) for level in levels
        ]})
    return comparisons


def _review_level(level: str, observed: Mapping[str, Any] | None, linked: list[tuple[_PrKey, _Row]],
                  first: Mapping[_PrKey, _Row], landed: set[_PrKey]) -> dict[str, Any]:
    first_by_pr: dict[_PrKey, _Row] = {}
    landed_reviewed: set[_PrKey] = set()
    points: dict[str, float] = defaultdict(float)
    metered_landings: dict[str, set[_PrKey]] = defaultdict(set)
    for pr, row in linked:
        initial = first[pr]
        head = initial.raw.get("pinned_head")
        # Page rows are copies. A headless first review matches only its own task.
        if (row.task_id == initial.task_id or (head is not None and row.raw.get("pinned_head") == head)) and (
            pr not in first_by_pr or _verdict_order(row) < _verdict_order(first_by_pr[pr])
        ):
            first_by_pr[pr] = row
        if pr in landed:
            landed_reviewed.add(pr)
        if row.allowance is not None:
            pool, spent = row.allowance
            if spent >= 0:
                points[pool] += spent
                if pr in landed:
                    metered_landings[pool].add(pr)
    verdicts = Counter(row.review[0] for row in first_by_pr.values() if row.review is not None)
    first_n = sum(verdicts[v] for v in VERDICTS[:3])
    durations = [row.duration for _, row in linked if row.duration is not None]
    wall = _rate(sum(durations) / 60, len(landed_reviewed), 1)
    if len(durations) != len(linked):
        wall["value"] = None
    return {
        "effort": level,
        "tasks": observed["tasks"] if observed else 0,
        "results": observed["approve_rate"]["n"] if observed else 0,
        "findings": observed["findings"] if observed else None,
        "findings_n": observed["findings_n"] if observed else 0,
        "first_round_approved": _rate(verdicts["correct"], first_n),
        "first_round_missing": verdicts["unparsed"],
        "median_seconds": observed["wall_seconds"]["median"] if observed else None,
        "wall_minutes_per_landed": wall,
        "allowance_per_landed": [
            {"pool": pool, **_rate(spent, len(metered_landings[pool]), 2)}
            for pool, spent in sorted(points.items())
        ],
    }


def _observed_hours(model: Mapping[str, Any]) -> float | None:
    observed = model.get("wall_hours_observed") or {}
    seconds = model.get("wall_seconds")
    total = _number(seconds.get("total_seconds") if isinstance(seconds, Mapping) else None)
    landed = _number(model.get("landed"))
    if observed.get("value") is None or total is None or not landed:
        return None
    return total / 3600 / landed


def _charts(models: list[dict[str, Any]], prs: list[dict[str, Any]], rows: list[_Row]) -> dict[str, Any]:
    """The page's chart series. Counts only: no task id, prompt, path or account."""
    writes = [model for model in models if model["role"] == "write" and model["tasks"]]
    reviews = [model for model in models if model["role"] == "review" and model["tasks"]]
    by_name = {model["model"]: model for model in writes}
    approved: Counter[str] = Counter()
    reviewed: Counter[str] = Counter()
    review_efforts: dict[str, set[str]] = defaultdict(set)
    for pr in prs:
        approved[pr["author"]] += pr["first"] == "correct"
        reviewed[pr["author"]] += 1
        review_efforts[pr["author"]].add(pr["effort"])

    # total_seconds on the model is rounded to one decimal. Ranking and frontier checks use unrounded durations.
    raw_seconds: dict[str, float] = defaultdict(float)
    class_raw_seconds: dict[tuple[str, str], float] = defaultdict(float)
    for row in rows:
        if row.role == "write" and row.duration is not None:
            raw_seconds[row.model] += row.duration
            class_raw_seconds[(row.model, row.task_class)] += row.duration
    pareto = []
    speed_quality = []
    for model in writes:
        name = model["model"]
        total = raw_seconds.get(name)
        observed = model.get("wall_hours_observed") or {}
        trials = reviewed[name]
        wall = model.get("wall_seconds") or {}
        median_s = _number(wall.get("median"))
        timed_n = int(wall.get("n") or 0)
        effort_labels = {"efforts": model.get("efforts", []), "review_efforts": sorted(review_efforts[name])}
        if trials > 0 and median_s is not None and median_s >= 0 and timed_n > 0:
            successes = approved[name]
            speed_quality.append({
                "model": name, "identity": model["identity"], **effort_labels,
                "approval_raw": successes / trials,
                "approval": round(successes / trials, 3), "approval_n": trials,
                "approval_ci": _wilson(successes, trials),
                "median_seconds": median_s, "timed_n": timed_n, "prs": trials,
                "low_sample": timed_n < LOW_SAMPLE or trials < LOW_SAMPLE,
            })
        # Rank on the raw counts. Rounding the per-landing hours first drops a short task and
        # scales the rate by landings per reviewed PR.
        if observed.get("value") is None or total is None or total <= 0 or trials <= 0 or not model.get("landed"):
            continue
        successes = approved[name]
        recorded = total / 3600
        per_landed = recorded / model["landed"]
        pareto.append({
            "model": name, "identity": model["identity"], **effort_labels, "approval_raw": successes / trials,
            "approval": round(successes / trials, 3), "approval_n": trials, "approvals": successes,
            "approval_ci": _wilson(successes, trials), "hours_raw": per_landed,
            "hours_exact": per_landed,
            "hours": round(per_landed, 2), "recorded_hours": recorded,
            "landed": model["landed"], "prs": trials,
            "low_sample": model["landed"] < LOW_SAMPLE or trials < LOW_SAMPLE,
        })
    # A low sample can sit anywhere and must not draw the frontier. The line is only models with 10 landed and 10 PRs.
    for point in pareto:
        point["frontier"] = not point["low_sample"] and not any(
            not other["low_sample"] and other is not point
            and other["approval_raw"] >= point["approval_raw"] and other["hours_raw"] <= point["hours_raw"]
            and (other["approval_raw"] > point["approval_raw"] or other["hours_raw"] < point["hours_raw"])
            for other in pareto)
    for point in speed_quality:
        med = point["median_seconds"]
        point["frontier"] = not point["low_sample"] and not any(
            not other["low_sample"] and other is not point
            and other["approval_raw"] >= point["approval_raw"] and other["median_seconds"] <= med
            and (other["approval_raw"] > point["approval_raw"] or other["median_seconds"] < med)
            for other in speed_quality
        )
    for point in speed_quality:
        del point["approval_raw"]
    eligible = [point for point in pareto if point["identity"] == "catalog" and not point["low_sample"]
                and point["recorded_hours"] > 0]
    rule = ("most first-round approvals per recorded wall hour, among catalog models "
            "with at least 10 landed tasks and 10 reviewed PRs")
    if eligible:
        best = max(eligible, key=lambda point: (
            point["approvals"] / point["recorded_hours"], point["approval_raw"], point["model"]))
        recommendation = {"model": best["model"], "approval": best["approval"], "approval_n": best["approval_n"],
                          "efforts": best["efforts"], "review_efforts": best["review_efforts"],
                          "approvals": best["approvals"], "approval_ci": best["approval_ci"],
                          "hours": best["hours"], "recorded_hours": round(best["recorded_hours"], 4),
                          "landed": best["landed"], "score": round(best["approvals"] / best["recorded_hours"], 3),
                          "rule": rule, "reason": None}
    else:
        recommendation = {"model": None, "reason": "not enough data yet", "rule": rule}
    for point in pareto:
        del point["approval_raw"], point["hours_raw"], point["recorded_hours"], point["approvals"]

    waste: list[dict[str, Any]] = []
    if rows:
        deliv_tasks: Counter[str] = Counter()
        deliv_landed: Counter[str] = Counter()
        deliv_efforts: dict[str, set[str]] = defaultdict(set)
        for row in rows:
            if row.role == "write" and row.work_category in DELIVERABLE_WRITE_CATEGORIES:
                deliv_tasks[row.model] += 1
                deliv_landed[row.model] += int(row.landed)
                deliv_efforts[row.model].add(row.effort)
        for model_name, count in deliv_tasks.items():
            landed_n = deliv_landed[model_name]
            landed_ratio = landed_n / count
            if count < LOW_SAMPLE or landed_ratio >= 0.15:
                continue
            waste.append({
                "model": model_name, "tasks": count, "landed": landed_n,
                "efforts": sorted(deliv_efforts[model_name]),
                "rate": round(landed_ratio, 3), "ci": _wilson(landed_n, count),
                "low_sample": False,
            })
    else:
        for model in writes:
            rate = model["landed_rate"]
            if model["tasks"] < LOW_SAMPLE or rate["value"] is None or rate["value"] >= 0.15:
                continue
            waste.append({"model": model["model"], "tasks": model["tasks"], "landed": model["landed"],
                          "efforts": model.get("efforts", []),
                          "rate": rate["value"], "ci": _wilson(model["landed"], model["tasks"]),
                          "low_sample": False})
    waste.sort(key=lambda item: (-item["tasks"], item["model"]))

    class_models: dict[str, list[dict[str, Any]]] = defaultdict(list)
    class_tasks: Counter[str] = Counter()
    for model in writes:
        model_name = model["model"]
        for task_class in model.get("by_class", []):
            tasks_n = task_class["tasks"]
            landed_n = task_class["landed"]
            cls_name = task_class["class"]
            class_tasks[cls_name] += tasks_n
            observed = task_class.get("wall_hours_observed") or {}
            raw_cls_s = class_raw_seconds.get((model_name, cls_name))
            if observed.get("value") is not None and landed_n and raw_cls_s is not None and raw_cls_s > 0:
                hours: float | None = raw_cls_s / 3600 / landed_n
            elif landed_n:
                hours = _observed_hours(task_class)
            else:
                hours = None
            class_models[cls_name].append({
                "model": model_name, "tasks": tasks_n, "landed": landed_n,
                "efforts": task_class.get("efforts", []),
                "rate": task_class["landed_rate"]["value"],
                "_rate_raw": landed_n / tasks_n if tasks_n else 0.0,
                "ci": _wilson(landed_n, tasks_n),
                "hours": round(hours, 2) if hours is not None else None,
                "hours_exact": hours,
                "low_sample": tasks_n < LOW_SAMPLE,
            })
    for items in class_models.values():
        for entry in items:
            hours_raw = entry["hours_exact"]
            eligible_pt = (not entry["low_sample"] and entry["landed"] > 0
                           and hours_raw is not None and hours_raw > 0)
            entry["frontier"] = eligible_pt and not any(
                not other["low_sample"] and other["landed"] > 0
                and other["hours_exact"] is not None and other["hours_exact"] > 0
                and other is not entry
                and other["_rate_raw"] >= entry["_rate_raw"] and other["hours_exact"] <= hours_raw
                and (other["_rate_raw"] > entry["_rate_raw"] or other["hours_exact"] < hours_raw)
                for other in items
            )
        for entry in items:
            del entry["_rate_raw"]
    ranked = sorted((name for name, count in class_tasks.items() if count >= LOW_SAMPLE),
                    key=lambda name: (-class_tasks[name], name))
    jobs = [{"class": name, "tasks": class_tasks[name],
             "models": sorted(class_models[name], key=lambda item: (-(item["rate"] or -1), -item["tasks"], item["model"]))}
            for name in ranked]

    failures = []
    for model in sorted(writes, key=lambda item: (-item["tasks"], item["model"]))[:8]:
        failures.append({"model": model["model"], "efforts": model.get("efforts", []),
                         "tasks": model["tasks"], "status": model["status"]})

    week_write: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    week_write_efforts: dict[tuple[str, str], set[str]] = defaultdict(set)
    busy_writes = {model["model"] for model in writes if model["tasks"] >= LOW_SAMPLE}
    busy_prs = {author for author, count in reviewed.items() if count >= LOW_SAMPLE}
    busy = busy_writes | busy_prs
    for row in rows:
        if row.role == "write" and row.model in busy:
            key = (week_of(row.moment), row.model)
            slot = week_write[key]
            slot[0] += 1
            slot[1] += row.landed
            week_write_efforts[key].add(row.effort)
    week_review: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    week_review_efforts: dict[tuple[str, str], set[str]] = defaultdict(set)
    for pr in prs:
        if pr["author"] in busy:
            key = (pr["week"], pr["author"])
            slot = week_review[key]
            slot[0] += 1
            slot[1] += pr["first"] == "correct"
            week_review_efforts[key].add(pr["effort"])
    weeks = sorted(set(week_write) | set(week_review))
    trends = [{"week": week, "model": model, "tasks": week_write[(week, model)][0],
               "efforts": sorted(week_write_efforts[(week, model)]),
               "review_efforts": sorted(week_review_efforts[(week, model)]),
               "landed": week_write[(week, model)][1], "prs": week_review[(week, model)][0],
               "first_approved": week_review[(week, model)][1]}
              for week, model in weeks if week_write[(week, model)][0] or week_review[(week, model)][0]]

    reviewers = []
    for model in reviews:
        rate = model["approve_rate"]
        findings = model["p0_p2_per_review"]
        reviewers.append({
            "model": model["model"], "identity": model["identity"], "approve": rate["value"], "approve_n": rate["n"],
            "efforts": model["efforts"],
            "approve_ci": _wilson(model["verdicts"]["correct"], rate["n"]),
            "p0_p2": findings["value"], "findings_n": model["findings_n"], "tasks": model["tasks"],
            "low_sample": rate["n"] < LOW_SAMPLE or model["findings_n"] < LOW_SAMPLE,
        })

    durations = [{"model": model["model"], "n": model["wall_seconds"]["n"], "efforts": model.get("efforts", []),
                  "p25": model["wall_seconds"]["p25"], "median": model["wall_seconds"]["median"],
                  "p75": model["wall_seconds"]["p75"], "p90": model["wall_seconds"]["p90"],
                  "tasks": model.get("tasks", 0), "landed": model.get("landed", 0),
                  "landed_rate": (model.get("landed_rate") or {}).get("value"),
                  "landed_ci": _wilson(model.get("landed", 0), model.get("tasks", 0)),
                  "low_sample": model["wall_seconds"]["n"] < LOW_SAMPLE}
                 for model in writes if model["wall_seconds"]["n"]]

    def _arm(name: str, effort: str) -> dict[str, Any]:
        write = next((model for model in models if model["model"] == name and model["role"] == "write"), None)
        review = next((model for model in models if model["model"] == name and model["role"] == "review"), None)
        write_effort = next((item for item in (write or {}).get("by_effort", []) if item["effort"] == effort), None)
        review_effort = next((item for item in (review or {}).get("by_effort", []) if item["effort"] == effort), None)
        approval = (review_effort or {}).get("approve_rate") or {"value": None, "n": 0}
        blocking = (review_effort or {}).get("blocking_per_review") or {"value": None, "n": 0}
        p0_p2 = (review_effort or {}).get("p0_p2_per_review") or {"value": None, "n": 0}
        review_wall = (review_effort or {}).get("wall_seconds") or {}
        write_wall = (write_effort or {}).get("wall_seconds") or {}
        write_tasks = write_effort["tasks"] if write_effort else 0
        return {
            "effort": effort,
            "write_tasks": write_tasks,
            "write_landed": write_effort["landed"] if write_effort else 0,
            "review_tasks": review_effort["tasks"] if review_effort else 0,
            "review_results": approval["n"],
            "approval": approval["value"],
            "approval_ci": _wilson(review_effort["verdicts"]["correct"], approval["n"]) if review_effort else None,
            "blocking_per_review": blocking["value"],
            "p0_p2_per_review": p0_p2["value"],
            "findings_n": (review_effort or {}).get("findings_n", 0),
            "median_seconds": (review_effort or write_effort or {}).get("wall_seconds", {}).get("median"),
            "review_median_seconds": review_wall.get("median"),
            "review_p90_seconds": review_wall.get("p90"),
            "review_timed_n": review_wall.get("n", 0),
            "write_median_seconds": write_wall.get("median"),
            "write_timed_n": write_wall.get("n", 0),
            "low_sample": approval["n"] < LOW_SAMPLE and write_tasks < LOW_SAMPLE,
        }

    # These API fields compare named historical cohorts, even with no readable catalog.
    neon = "gemini-4-neon"  # not-a-parameter: the Neon experiment follows recorded identities across seat changes
    neon_arms = [_arm(neon, effort) for effort in ("medium", "high")]
    neon_unknown = _arm(neon, UNKNOWN_EFFORT)
    hydrogen = by_name.get("gemini-4-hydrogen")  # not-a-parameter: the Hydrogen cohort must not move with the driver seat
    ukrainian = []
    for model in (*writes, *reviews):
        for task_class in model.get("by_class", []):
            if "ukrainian" not in task_class["class"].casefold():
                continue
            ukrainian.append({
                "model": model["model"], "role": model["role"], "class": task_class["class"],
                "efforts": task_class["efforts"],
                "tasks": task_class["tasks"],
                "landed": task_class.get("landed"),
                "rate": (task_class.get("landed_rate") or {}).get("value"),
                "approve": (task_class.get("approve_rate") or {}).get("value"),
                "approve_n": (task_class.get("approve_rate") or {}).get("n"),
                "low_sample": task_class["tasks"] < LOW_SAMPLE,
            })
    return {
        "recommendation": recommendation,
        "waste": waste,
        "pareto": pareto,
        "speed_quality": speed_quality,
        "jobs": jobs,
        "jobs_low_n": sum(1 for count in class_tasks.values() if count < LOW_SAMPLE),
        "failures": failures,
        "trends": trends,
        "reviewers": reviewers,
        "durations": durations,
        "neon": {"model": neon, "arms": neon_arms,
                 "unknown_effort": neon_unknown if neon_unknown["write_tasks"] or neon_unknown["review_tasks"] else None,
                 "enough": all(arm["review_results"] >= LOW_SAMPLE for arm in neon_arms)
                 or all(arm["write_tasks"] >= LOW_SAMPLE for arm in neon_arms)},
        "hydrogen": None if hydrogen is None else {
            "tasks": hydrogen["tasks"], "landed": hydrogen["landed"],
            "efforts": [{"effort": item["effort"], "tasks": item["tasks"], "landed": item["landed"]}
                        for item in hydrogen["by_effort"]],
        },
        "ukrainian": ukrainian,
        "limits": {
            "precision": "Precision is inferred from files: a blocking finding counts as fixed when the author's "
                         "later head changed its file before the same reviewer approved, else dismissed; a file "
                         "changed for another reason (another finding, a merge of main) still counts as fixed, and "
                         "a fix made in a different file counts as dismissed. Only verdicts the recorder published "
                         "count; a blocking reply with no recorded publication (an unpublished run, or one from "
                         "before the publication ledger and not imported) is of unknown publication and left out. "
                         "Real precision uses the author's recorded label instead (fixed over fixed, wrong, "
                         "invented and no live trigger); a label is the author's word unless a later review "
                         "contested it.",
            "recall": "No planted-defect result is recorded in the summary rows.",
            "links": "This snapshot does not include task ids.",
            "quota": "An allowance reading is the whole pool, not the one model. Overlapping tasks are charged "
                     "that pool's net drop once. A cluster shared by more than one model or effort, or one that "
                     "contains a reset or two readings at one timestamp that disagree, stays unknown. "
                     "It is never reported as zero.",
            "difficulty": "There is no difficulty weight. Compare models inside one task class.",
            "wall_hours": "Wall hours per landed stay blank when any task has no duration. The observed figure "
                          "uses the recorded hours when at most one task, or one percent, is untimed.",
            "attribution": "auto is Cursor Auto: the harness chose the model. A Cursor display name maps only "
                           "where the shared cursor map admits it. A harness prefix resolves to its catalog id. "
                           "Stored rows keep the old label until backfill.",
        },
    }


def _work_categories(rows: Sequence[_Row]) -> dict[str, Any]:
    """Breakdown of settled tasks by what the work actually was (#2516).

    Every string leaf stays in the closed ``WORK_CATEGORIES`` / ``WORK_CATEGORY_GROUP`` /
    model-identity vocabulary so ``view=page`` never leaks task ids, repos or free prose.
    """
    total = len(rows)
    by_cat: dict[str, list[_Row]] = defaultdict(list)
    for row in rows:
        cat = row.work_category if row.work_category in WORK_CATEGORY_GROUP else "other"
        by_cat[cat].append(row)

    def _cat_order(cat: str) -> tuple[int, int, str]:
        if cat == "other":
            return (1, -len(by_cat[cat]), cat)
        if cat == "admission_refused":
            return (2, -len(by_cat[cat]), cat)
        return (0, -len(by_cat[cat]), cat)

    categories: list[dict[str, Any]] = []
    for cat in sorted(by_cat, key=_cat_order):
        cat_rows = by_cat[cat]
        cat_tasks = len(cat_rows)
        is_deliverable = cat in DELIVERABLE_WRITE_CATEGORIES
        is_review = cat in REVIEW_WORK_CATEGORIES
        is_refused = cat == "admission_refused"
        cat_done = sum(1 for r in cat_rows if r.status == "done")
        cat_landed = sum(1 for r in cat_rows if r.landed) if is_deliverable else None
        cat_rev_ok = 0
        cat_rev_n = 0
        if is_review:
            for r in cat_rows:
                if r.review is not None and r.review[0] in VERDICTS[:3]:
                    cat_rev_n += 1
                    cat_rev_ok += int(r.review[0] == "correct")
        token_counts = [sum(r.tokens) for r in cat_rows if _has_token_reading(r)]
        cat_tokens = sum(token_counts) if token_counts else None

        by_model: dict[str, list[_Row]] = defaultdict(list)
        for r in cat_rows:
            by_model[r.model].append(r)

        model_rows: list[dict[str, Any]] = []
        for model_name, m_rows in by_model.items():
            m_tasks = len(m_rows)
            m_done = sum(1 for r in m_rows if r.status == "done")
            m_efforts = sorted({r.effort for r in m_rows if r.effort != UNKNOWN_EFFORT})
            m_landed: int | None = None
            m_hours: float | None = None
            m_rev_n: int | None = None
            m_rate: float | None = None
            m_ci: list[float] | None = None
            if is_deliverable:
                m_landed = sum(1 for r in m_rows if r.landed)
                m_rate = round(m_landed / m_tasks, 3) if m_tasks else None
                m_ci = _wilson(m_landed, m_tasks)
                timed = [r.duration for r in m_rows if r.duration is not None]
                untimed = m_tasks - len(timed)
                if m_landed > 0 and timed and untimed <= max(1, int(m_tasks * 0.01)):
                    total_s = sum(timed)
                    if total_s > 0:
                        m_hours = total_s / 3600 / m_landed
                low_sample = m_tasks < LOW_SAMPLE
            elif is_review:
                rev_ok = sum(1 for r in m_rows if r.review is not None and r.review[0] == "correct")
                rev_n = sum(1 for r in m_rows if r.review is not None and r.review[0] in VERDICTS[:3])
                m_rev_n = rev_n
                m_rate = round(rev_ok / rev_n, 3) if rev_n else None
                m_ci = _wilson(rev_ok, rev_n) if rev_n else None
                low_sample = rev_n < LOW_SAMPLE if rev_n else m_tasks < LOW_SAMPLE
            elif is_refused:
                low_sample = m_tasks < LOW_SAMPLE
            else:
                m_rate = round(m_done / m_tasks, 3) if m_tasks else None
                m_ci = _wilson(m_done, m_tasks)
                low_sample = m_tasks < LOW_SAMPLE

            model_rows.append({
                "model": model_name,
                "identity": identity(model_name),
                "efforts": m_efforts,
                "tasks": m_tasks,
                "done": m_done,
                "landed": m_landed,
                "rate": m_rate,
                "ci": m_ci,
                "hours": round(m_hours, 2) if m_hours is not None else None,
                "hours_exact": m_hours,
                "approve_n": m_rev_n,
                "low_sample": low_sample,
            })
        model_rows.sort(key=lambda item: (
            item["low_sample"],
            -(item["rate"] if item["rate"] is not None else -1.0),
            -item["tasks"],
            item["model"],
        ))
        categories.append({
            "category": cat,
            "group": WORK_CATEGORY_GROUP[cat],
            "deliverable": is_deliverable,
            "tasks": cat_tasks,
            "share": round(cat_tasks / total, 4) if total else None,
            "done": cat_done,
            "landed": cat_landed,
            "landed_rate": round(cat_landed / cat_tasks, 3) if (cat_landed is not None and cat_tasks) else None,
            "review_results": cat_rev_n if is_review else None,
            "approve_rate": round(cat_rev_ok / cat_rev_n, 3) if (is_review and cat_rev_n) else None,
            "tokens": cat_tokens,
            "models": model_rows,
        })

    refused_tasks = len(by_cat.get("admission_refused", ()))
    work_tasks = total - refused_tasks
    other_tasks = len(by_cat.get("other", ()))
    return {
        "total_tasks": total,
        "work_tasks": work_tasks,
        "refused_tasks": refused_tasks,
        "other_tasks": other_tasks,
        "other_share": round(other_tasks / total, 4) if total else None,
        "other_work_share": round(other_tasks / work_tasks, 4) if work_tasks else None,
        "categories": categories,
    }


def _pinned_head(row: _Row) -> str | None:
    head = row.raw.get("pinned_head")
    if isinstance(head, str):
        cleaned = head.strip()
        if cleaned:
            return cleaned
    return None


def _scorecard_pr_key(row: _Row) -> tuple[str, int] | None:
    """Resolve a review row's PR key from its raw ``pr`` field or matched ``published_pr``."""
    repo = str(row.raw.get("repo") or "public")
    raw_pr = row.raw.get("pr")
    if type(raw_pr) is int and raw_pr > 0:
        return (repo, raw_pr)
    if type(row.published_pr) is int and row.published_pr > 0:
        return (repo, row.published_pr)
    return None


def _review_rounds(history: Sequence[_Row]) -> _Rounds:
    """Only parsed verdicts establish numbered rounds, unlike the first attempts in review levels."""
    never = datetime.max.replace(tzinfo=UTC)
    head_first_seen: dict[tuple[str, int], dict[str, tuple[datetime, str]]] = defaultdict(dict)
    for row in history:
        if row.role != "review" or row.review is None or row.review[0] not in VERDICTS[:3]:
            continue
        pr_key = _scorecard_pr_key(row)
        head = _pinned_head(row)
        if pr_key is None or head is None:
            continue
        seen_at = (row.started or row.moment or never, row.task_id)
        prev = head_first_seen[pr_key].get(head)
        if prev is None or seen_at < prev:
            head_first_seen[pr_key][head] = seen_at

    round_of: dict[tuple[str, int, str], int] = {}
    for pr_key, heads in head_first_seen.items():
        ordered = sorted(heads.items(), key=lambda item: (item[1][0], item[1][1], item[0]))
        for idx, (head, _) in enumerate(ordered, start=1):
            round_of[(pr_key[0], pr_key[1], head)] = idx
    return round_of


def _reviewer_refusals(
    rows: Sequence[_Row],
    author_name: Callable[[str], str],
    round_of: _Rounds,
) -> list[dict[str, Any]]:
    """Review outcomes by (reviewer, author) and round, plus suggested-fix share when recorded (#2516).

    Rounds are numbered per ``(repo, pr, pinned_head)`` across the full PR review history ordered by
    each head's earliest review start, resolving the PR number from either the raw row or matched
    publication record (``published_pr``) so branch-only reviews join their PR cleanly. Repeated
    reviews of the same head share one round and window boundaries never promote a later head to
    round 1. Rows without an established PR and pinned head leave round unknown. Rows without
    ``blocking_total``/``blocking_with_fix`` leave ``suggested_fix_share`` as ``None`` (unknown).
    """
    pairs: dict[tuple[str, str], list[_Row]] = defaultdict(list)
    for row in rows:
        if row.role != "review" or row.review is None or row.review[0] not in VERDICTS[:3]:
            continue
        author = row.author or row.review_author
        if not author:
            continue
        pairs[(row.model, author_name(author))].append(row)

    out: list[dict[str, Any]] = []
    for (reviewer, author), items in pairs.items():
        approved = sum(1 for r in items if r.review is not None and r.review[0] == "correct")
        changes = sum(1 for r in items if r.review is not None and r.review[0] == "incorrect")
        blocked = sum(1 for r in items if r.review is not None and r.review[0] == "uncertain")
        total = approved + changes + blocked
        if not total:
            continue

        r1_app = r1_chg = r1_blk = 0
        r2_app = r2_chg = r2_blk = 0
        has_round = False
        fix_total = 0
        fix_with = 0
        for r in items:
            verdict = r.review[0] if r.review is not None else None
            pr_key = _scorecard_pr_key(r)
            head = _pinned_head(r)
            rd = round_of.get((pr_key[0], pr_key[1], head)) if (pr_key is not None and head is not None) else None
            if rd == 1:
                has_round = True
                r1_app += int(verdict == "correct")
                r1_chg += int(verdict == "incorrect")
                r1_blk += int(verdict == "uncertain")
            elif rd is not None and rd >= 2:
                has_round = True
                r2_app += int(verdict == "correct")
                r2_chg += int(verdict == "incorrect")
                r2_blk += int(verdict == "uncertain")
            raw_rev = r.raw.get("review")
            if isinstance(raw_rev, Mapping):
                bt = raw_rev.get("blocking_total")
                bf = raw_rev.get("blocking_with_fix")
                if type(bt) is int and bt > 0 and type(bf) is int and 0 <= bf <= bt:
                    fix_total += bt
                    fix_with += bf

        out.append({
            "reviewer": reviewer,
            "author": author,
            "rounds": total,
            "approved": approved,
            "changes_requested": changes,
            "blocked": blocked,
            "approve_rate": round(approved / total, 3),
            "refusal_rate": round(changes / total, 3),
            "round_1": {"approved": r1_app, "changes_requested": r1_chg, "blocked": r1_blk} if has_round else None,
            "round_2_plus": {"approved": r2_app, "changes_requested": r2_chg, "blocked": r2_blk} if has_round else None,
            "blocking_total": fix_total if fix_total > 0 else None,
            "blocking_with_fix": fix_with if fix_total > 0 else None,
            "suggested_fix_share": round(fix_with / fix_total, 3) if fix_total > 0 else None,
            "low_sample": total < LOW_SAMPLE,
        })
    out.sort(key=lambda item: (item["low_sample"], -item["refusal_rate"], -item["rounds"], item["reviewer"], item["author"]))
    return out


def _quality_leaders(
    rows: Sequence[_Row],
    models: Sequence[Mapping[str, Any]],
    authors: Sequence[Mapping[str, Any]],
    reviewer_accuracy: Mapping[str, Any],
    rework: Sequence[Mapping[str, Any]] | None = None,
    author_name: Callable[[str], str] = str,
    *,
    rounds: _Rounds,
    content_authors: Sequence[Mapping[str, Any]] = (),
) -> dict[str, list[dict[str, Any]]]:
    """Quality-first leaderboards for writing code, giving reviews, and producing content (#2516, #2597)."""
    rework_by_model = {item["model"]: item for item in (rework or ())}
    author_by_model = {item["model"]: item for item in authors}
    content_author_by_model = {item["model"]: item for item in content_authors}

    code_rows_by_model: dict[str, list[_Row]] = defaultdict(list)
    content_write_by_model: dict[str, list[_Row]] = defaultdict(list)
    content_rev_by_model: dict[str, list[_Row]] = defaultdict(list)
    for row in rows:
        if row.work_category in {"code_writing", "infra_engineering"} and row.role == "write":
            code_rows_by_model[row.model].append(row)
        elif row.work_category == "content_writing" and row.role == "write":
            content_write_by_model[row.model].append(row)
        elif row.work_category == "content_review":
            content_rev_by_model[row.model].append(row)

    # 1. Code writing quality (first-round approval, 7-day rework rate, code/infra merge rate).
    code_models: list[dict[str, Any]] = []
    for model_name in sorted(set(author_by_model) | set(code_rows_by_model)):
        author = author_by_model.get(model_name)
        c_rows = code_rows_by_model.get(model_name, [])
        c_tasks = len(c_rows)
        c_landed = sum(1 for r in c_rows if r.landed)
        c_efforts = sorted({r.effort for r in c_rows if r.effort != UNKNOWN_EFFORT})
        timed = [r.duration for r in c_rows if r.duration is not None]
        untimed = c_tasks - len(timed)
        hours_per_merge: float | None = None
        if c_landed > 0 and timed and untimed <= max(1, int(c_tasks * 0.01)):
            total_s = sum(timed)
            if total_s > 0:
                hours_per_merge = round(total_s / 3600 / c_landed, 2)
        prs_n = int(author["prs"]) if author else 0
        first_round = author["first_round_approved"]["value"] if author else None
        first_ci = _wilson(
            round(first_round * prs_n), prs_n,
        ) if (first_round is not None and prs_n > 0) else None
        approved_eventually = author["approved_eventually"]["value"] if author else None
        rounds_per_pr = author["rounds_per_pr"]["value"] if author else None
        rw = rework_by_model.get(model_name)
        rw_rate = rw["rate"]["value"] if rw and rw.get("rate") else None
        rw_n = rw["rate"]["n"] if rw and rw.get("rate") else 0
        ident = identity(model_name)
        code_models.append({
            "model": model_name,
            "identity": ident,
            "efforts": c_efforts,
            "prs": prs_n,
            "first_round_approved": first_round,
            "first_round_ci": first_ci,
            "approved_eventually": approved_eventually,
            "rounds_per_pr": rounds_per_pr,
            "rework_rate": rw_rate,
            "rework_merges": rw_n,
            "code_tasks": c_tasks,
            "code_landed": c_landed,
            "code_landed_rate": round(c_landed / c_tasks, 3) if c_tasks else None,
            "hours_per_merge": hours_per_merge,
            "low_sample": prs_n < LOW_SAMPLE and c_tasks < LOW_SAMPLE,
        })
    code_models.sort(key=lambda item: (
        item["identity"] != "catalog",
        item["prs"] < LOW_SAMPLE,
        -(item["first_round_approved"] if item["first_round_approved"] is not None else -1.0),
        -(item["approved_eventually"] if item["approved_eventually"] is not None else -1.0),
        item["rework_rate"] if item["rework_rate"] is not None else 1.0,
        -(item["code_landed_rate"] if item["code_landed_rate"] is not None else -1.0),
        -item["prs"],
        item["model"],
    ))

    # 2. Review quality (real precision, file precision, readable verdict rate — NOT review volume).
    labels_by_model = {item["model"]: item for item in reviewer_accuracy.get("labels", ())}
    findings_by_model = {item["model"]: item for item in reviewer_accuracy.get("findings", ())}
    review_models: list[dict[str, Any]] = []
    for m in models:
        if m.get("role") != "review" or not m.get("tasks"):
            continue
        model_name = m["model"]
        tasks_n = int(m["tasks"])
        verdicts = m.get("verdicts") or {}
        readable = sum(int(verdicts.get(v, 0)) for v in VERDICTS[:3])
        readable_rate = round(readable / tasks_n, 3) if tasks_n else None
        lbl = labels_by_model.get(model_name)
        real_prec = lbl["real_precision"]["value"] if lbl and lbl.get("real_precision") else None
        real_n = int(lbl["real_precision"]["n"]) if lbl and lbl.get("real_precision") else 0
        fnd = findings_by_model.get(model_name)
        file_prec = fnd["precision"]["value"] if fnd and fnd.get("precision") else None
        file_n = int(fnd["precision"]["n"]) if fnd and fnd.get("precision") else 0
        app = m.get("approve_rate") or {}
        p02 = m.get("p0_p2_per_review") or {}
        review_models.append({
            "model": model_name,
            "identity": m.get("identity", identity(model_name)),
            "efforts": list(m.get("efforts", ())),
            "reviews": tasks_n,
            "readable_rate": readable_rate,
            "real_precision": real_prec,
            "real_n": real_n,
            "file_precision": file_prec,
            "file_n": file_n,
            "approve_rate": app.get("value"),
            "approve_n": int(app.get("n") or 0),
            "p0_p2_per_review": p02.get("value"),
            "low_sample": int(app.get("n") or 0) < LOW_SAMPLE,
        })

    def _review_quality_key(item: Mapping[str, Any]) -> tuple[Any, ...]:
        prec = (
            item["real_precision"] if item["real_precision"] is not None and item["real_n"] >= LOW_SAMPLE
            else item["file_precision"] if item["file_precision"] is not None and item["file_n"] >= LOW_SAMPLE
            else item["real_precision"] if item["real_precision"] is not None
            else item["file_precision"]
        )
        return (
            item["identity"] != "catalog",
            item["low_sample"],
            prec is None,
            -(prec if prec is not None else -1.0),
            -(item["readable_rate"] if item["readable_rate"] is not None else -1.0),
            item["model"],
        )

    review_models.sort(key=_review_quality_key)

    # 3. Content quality (recorded content PR acceptance separated from delivery completion/merges and checks).
    content_models: list[dict[str, Any]] = []
    for model_name in sorted(set(content_write_by_model) | set(content_rev_by_model) | set(content_author_by_model)):
        w_rows = content_write_by_model.get(model_name, [])
        r_rows = content_rev_by_model.get(model_name, [])
        c_author = content_author_by_model.get(model_name)
        w_tasks = len(w_rows)
        w_done = sum(1 for r in w_rows if r.status == "done")
        w_landed = sum(1 for r in w_rows if r.landed)
        r_tasks = len(r_rows)
        r_done = sum(1 for r in r_rows if r.status == "done")
        r_verdict_rows = [r for r in r_rows if r.review is not None and r.review[0] in VERDICTS[:3]]
        r_verdicts = len(r_verdict_rows)
        r_approved = sum(1 for r in r_verdict_rows if r.review is not None and r.review[0] == "correct")
        reviewed_prs = int(c_author["prs"]) if c_author else 0
        c_first_round = c_author["first_round_approved"]["value"] if c_author else None
        c_first_ci = (
            _wilson(round(c_first_round * reviewed_prs), reviewed_prs)
            if (c_first_round is not None and reviewed_prs > 0)
            else None
        )
        c_eventually = c_author["approved_eventually"]["value"] if c_author else None
        c_rounds_per_pr = c_author["rounds_per_pr"]["value"] if c_author else None
        efforts = sorted({r.effort for r in (*w_rows, *r_rows) if r.effort != UNKNOWN_EFFORT})
        content_models.append({
            "model": model_name,
            "identity": identity(model_name),
            "efforts": efforts,
            "reviewed_prs": reviewed_prs,
            "first_round_approved": c_first_round,
            "first_round_ci": c_first_ci,
            "approved_eventually": c_eventually,
            "rounds_per_pr": c_rounds_per_pr,
            "acceptance_low_sample": reviewed_prs < LOW_SAMPLE,
            "writing_tasks": w_tasks,
            "writing_done": w_done,
            "writing_done_rate": round(w_done / w_tasks, 3) if w_tasks else None,
            "writing_landed": w_landed,
            "writing_landed_rate": round(w_landed / w_tasks, 3) if w_tasks else None,
            "review_tasks": r_tasks,
            "review_done": r_done,
            "review_results": r_verdicts,
            "review_approve_rate": round(r_approved / r_verdicts, 3) if r_verdicts else None,
            "low_sample": (w_tasks + r_tasks) < LOW_SAMPLE,
        })
    content_models.sort(key=lambda item: (
        item["identity"] != "catalog",
        item["reviewed_prs"] < LOW_SAMPLE,
        item["reviewed_prs"] == 0,
        -(item["first_round_approved"] if item["first_round_approved"] is not None else -1.0),
        -(item["approved_eventually"] if item["approved_eventually"] is not None else -1.0),
        item["rounds_per_pr"] if item["rounds_per_pr"] is not None else math.inf,
        item["low_sample"],
        -(item["writing_done_rate"] if item["writing_done_rate"] is not None else -1.0),
        -(item["writing_tasks"] + item["review_tasks"]),
        item["model"],
    ))

    return {
        "code_writing": code_models,
        "reviews": review_models,
        "content": content_models,
        "reviewer_refusals": _reviewer_refusals(rows, author_name, rounds),
    }


def summarize(rows: Iterable[_Row], fine: _Fine | None = None,
              prs: list[dict[str, Any]] | None = None, *,
              history: list[_Row] | _ReviewHistory | None = None,
              allowance: _WindowAllowance | None = None,
              touched: Mapping[_HeadPair, frozenset[str]] | None = None,
              accuracy_rows: list[_Row] | None = None, reviewer_name: Callable[[str], str] = str,
              record_prs: list[dict[str, Any]] | None = None,
              headline_prs: list[dict[str, Any]] | None = None,
              label_outcomes: list[dict[str, Any]] | None = None,
              rework: Sequence[Mapping[str, Any]] | None = None,
              code_rework: Sequence[Mapping[str, Any]] | None = None,
              author_name: Callable[[str], str] = str) -> dict[str, Any]:
    """Every figure of one window's rows. ``touched`` is ``scan_touched`` over these rows' head pairs. Reviewer
    accuracy settles findings on ``accuracy_rows`` (default: these rows), whose reviewer ids must be the recorded
    ones, and groups them under ``reviewer_name``. ``record_prs`` is the window's published cohort
    (``_prs(of_record=True)``; default: these rows'). ``headline_prs`` is the code-quality headline cohort
    (``_prs(include_published_pr=True)``; default: these rows'). ``label_outcomes`` is the window's per-reviewer
    outcome-label counts (default: none)."""
    selected = list(rows)
    fine = _fine(selected) if fine is None else fine
    prs = _prs(selected) if prs is None else prs
    record_prs = _prs(selected, of_record=True) if record_prs is None else record_prs
    headline_prs = _prs(selected, include_published_pr=True) if headline_prs is None else headline_prs
    models = _models(fine)
    if allowance is None:
        allowance = _WindowAllowance(selected)
    if not isinstance(history, _ReviewHistory):
        history = _review_history(selected if history is None else history)
    _stamp_allowance(models, selected, allowance)
    catalog_model_ids = current_catalog_model_ids(model_catalog_reading())
    used = {model for model, *_ in fine}
    known = [row for row in selected if row.effort != UNKNOWN_EFFORT]
    authors = _authors(prs)
    code_authors = _authors([pr for pr in headline_prs if _is_code_pr_class(pr.get("class"))])
    content_authors = _authors([pr for pr in record_prs if _is_ukrainian_pr_class(pr.get("class"))])
    reviewer_accuracy = {
        "findings": _finding_outcomes(selected if accuracy_rows is None else accuracy_rows,
                                      touched or {}, reviewer_name),
        "labels": [] if label_outcomes is None else label_outcomes,
        "planted_defect_recall": PLANTED_DEFECT_RECALL,
    }
    charts = _charts(models, prs, known)
    charts["work_categories"] = _work_categories(selected)
    charts["quality_leaders"] = _quality_leaders(
        selected,
        models,
        code_authors,
        reviewer_accuracy,
        rework if code_rework is None else code_rework,
        author_name,
        rounds=history.rounds,
        content_authors=content_authors,
    )
    return {
        "models": models, "authors": authors, "author_risks": _author_risks(record_prs, prs),
        "first_round_matrix": _matrix(prs),
        "reviewer_accuracy": reviewer_accuracy,
        "review_levels": _review_levels(selected, models, history),
        "allowance": _allowance_rows(selected, allowance), "charts": charts, "records": len(selected),
        "idle_catalog_models": sorted(catalog_model_ids - used) if catalog_model_ids is not None else None,
        # Which evidence landed each landed write task: its X-Agent trailer, its own merged delivery, or both.
        "landed_by": dict(sorted(Counter(
            "both" if row.trailer and row.delivery else "trailer" if row.trailer else "delivery"
            for row in selected if row.landed).items())),
    }


OTHER = "other"
ALL_CLASSES = "all"
_PAGE_CLASSES = frozenset({
    *TASK_FAMILIES, *MECHANICAL_FAMILIES, *UKRAINIAN_TASK_FAMILIES,
    "code", "infra", "docs", "difficulty-gate", "bounded", "bounded_implementation",
    "review", "code-review", "review-routing", "unclassified",
    *(f"{profile}/{risk}" for profile in VALID_REVIEW_PROFILES | {"ukrainian"} for risk in VALID_RISKS | {"unknown"}),
})


@lru_cache(maxsize=8)
def _catalog_models_for(epoch: int) -> dict[str, Any]:
    del epoch
    models = (model_catalog_reading() or {}).get("models")
    return dict(models) if isinstance(models, Mapping) else {}


class _CatalogModelsCache:
    """The models of the current stat-validated catalog reading; empty when unreadable."""

    def __call__(self) -> dict[str, Any]:
        epoch = catalog_reading_epoch()
        if epoch is None:
            models = (model_catalog_reading() or {}).get("models")
            return dict(models) if isinstance(models, Mapping) else {}
        return _catalog_models_for(epoch)

    def cache_clear(self) -> None:
        _catalog_models_for.cache_clear()


_catalog_models = _CatalogModelsCache()


@lru_cache(maxsize=8)
def _known_models_for(epoch: int) -> frozenset[str]:
    del epoch
    return frozenset({*_catalog_models(), *NATIVE_ALIASES, "unknown"})


class _KnownModelsCache:
    def __call__(self) -> frozenset[str]:
        epoch = catalog_reading_epoch()
        if epoch is None:
            return frozenset({*_catalog_models(), *NATIVE_ALIASES, "unknown"})
        return _known_models_for(epoch)

    def cache_clear(self) -> None:
        _known_models_for.cache_clear()


_known_models = _KnownModelsCache()


@lru_cache(maxsize=256)
def _model_runtime_levels_for(epoch: int, model: str) -> frozenset[str]:
    del epoch
    info = _catalog_models().get(model, {})  # without a catalog, no selector
    selectors = [*info.get("routing_wire_ids", {}).values(), *info.get("runtime_model_ids", ())]
    return frozenset(level for selector in selectors if (level := variant_effort(selector)))


class _ModelRuntimeLevelsCache:
    """Include catalogued selectors with no results yet, without guessing a level from a model name."""

    def __call__(self, model: str) -> frozenset[str]:
        epoch = catalog_reading_epoch()
        if epoch is None:
            info = _catalog_models().get(model, {})
            selectors = [*info.get("routing_wire_ids", {}).values(), *info.get("runtime_model_ids", ())]
            return frozenset(level for selector in selectors if (level := variant_effort(selector)))
        return _model_runtime_levels_for(epoch, model)

    def cache_clear(self) -> None:
        _model_runtime_levels_for.cache_clear()


_model_runtime_levels = _ModelRuntimeLevelsCache()


# What a model label that is not a catalog id stands for; the page groups and labels these apart.
_NOT_CONCRETE = {**dict.fromkeys(NATIVE_ALIASES, "alias"), "auto": "harness_choice", "unknown": "unreported",
                 "unrecognized": "unreported"}


def identity(model: str) -> str:
    """``catalog`` for a catalog id; else ``alias`` (version not observed), ``harness_choice`` (Cursor Auto),
    ``unreported`` (no model reported), ``joint`` (a PR reviewed for two author models) or ``not_in_catalog``."""
    try:
        if model in _catalog_models():
            return "catalog"
    except Exception:  # no catalog: no value is known to be a catalog id
        pass
    return _NOT_CONCRETE.get(model, "joint" if "+" in model else "not_in_catalog")


def metric_model(model: str) -> str:
    """A catalog model id (or a bare native alias) as itself; any other spelling is ``other``."""
    try:
        known = _known_models()
    except Exception:  # no catalog: no value is known
        return OTHER
    return model if model in known else OTHER


def _page_model(model: str) -> str:
    return model if model in _NOT_CONCRETE else metric_model(model)


def _page_author(author: str) -> str:
    """An author label on the page: each member of a joint author (``a+b``) bounded as a model label, so the page
    keeps who wrote the PR and each catalog member can pick it; members that all bound to ``other`` are ``other``."""
    return "+".join(sorted({_page_model(member) for member in author.split("+")}))


def _page_class(task_class: str) -> str:
    return task_class if task_class in _PAGE_CLASSES else OTHER


def _page_landing(landing: Mapping[str, Any]) -> dict[str, Any]:
    try:
        repos = load_fleet_repos()
    except FleetRepoError:
        repos = {}
    counts: Counter[str] = Counter()
    for repo, count in landing["trailer_task_ids_by_repository"].items():
        counts[repo if repo in repos else OTHER] += count
    return {**landing, "trailer_task_ids_by_repository": dict(sorted(counts.items()))}


def week_of(moment: datetime) -> str:
    year, week, _ = moment.isocalendar()
    return f"{year}-W{week:02d}"


_Weeks = dict[tuple[str, str, str, str], _Group]


def _week_groups(rows: Iterable[_Row]) -> _Weeks:
    """Counts per ISO week (by finish, else start), concrete model, effective effort and role."""
    groups: _Weeks = defaultdict(_Group)
    for row in rows:
        groups[(week_of(row.moment), row.model, row.effort, row.role)].add(row)
    return groups


def _weeks(groups: _Weeks) -> list[dict[str, Any]]:
    return [
        {"week": week, "model": model, "effort": effort, "role": role, "tasks": sum(g.status.values()),
         "landed": g.landed, "status": {name: g.status[name] for name in (*STATUSES, "other") if g.status[name]}}
        for (week, model, effort, role), g in sorted(groups.items())
    ]


def collect(batch_state_dir: Path, primary_root: Path, now: datetime | None = None, *,
            landing: Landing | None = None, public_only: bool = False, summary_only: bool = False) -> dict[str, Any]:
    """One snapshot: every window and the ISO-week buckets, from the summary rows, the publication ledger, one landing
    scan and one read of the files changed between blocked and approved review heads.

    The catalogs are read afresh for each collection: no reading of an earlier one, failed or valid, is reused.
    ``public_only`` keeps only confirmed-public rows (written with ``visibility`` "public" and still public under
    ``telemetry.emit.record_visibility``; a row written before that field existed is left out) and merges of public
    repositories (only public checkouts are scanned): the scope the shared, unauthenticated ``/metrics`` may show.
    """
    refresh_fleet_readings()
    with pinned_catalog_reading(fresh=True):
        return _collect_pinned(batch_state_dir, primary_root, now=now, landing=landing,
                               public_only=public_only, summary_only=summary_only)


def _collect_pinned(batch_state_dir: Path, primary_root: Path, now: datetime | None = None, *,
                    landing: Landing | None = None, public_only: bool = False, summary_only: bool = False) -> dict[str, Any]:
    until = now or datetime.now(UTC)
    if public_only and collector_task_batch(batch_state_dir / "tasks") is not None:
        raw_rows, row_counts = read_rows(batch_state_dir, independent=True)
    else:
        raw_rows, row_counts = read_rows(batch_state_dir)
    if summary_only and not public_only:
        # Planning needs only the last week's worker allowance. No landing scan or review joins.
        since = until - timedelta(days=7)
        recent = [row for row in _rows(raw_rows, Landing(), alias_resolver(raw_rows))
                  if since <= row.moment < until and not retired_subscription_model(row.model)]
        return {"worker_allowance": _worker_allowance(_clusters(recent))}
    catalog = fleet_catalog()
    confirmed = telemetry_reader.confirmed_public_pairs() if public_only else None
    if confirmed is not None:
        catalog = telemetry_reader.scoped_repos(catalog or {})
    keys = repository_keys(catalog)
    publications, publication_counts = read_publications(batch_state_dir)
    if confirmed is not None:
        publications = {task: [entry for entry in entries if entry["repository"].lower() in keys]
                        for task, entries in publications.items()}
        publication_counts = Counter(lines=sum(map(len, publications.values())))
    try:
        labels, contests, outcome_counts = read_finding_outcomes(batch_state_dir)
        requirements, requirement_counts = read_published_requirements(batch_state_dir, publications=publications)
        outcome_counts.update(requirement_counts)
        if confirmed is not None:
            identities = {repo.repository_id or repo.github.lower() for repo in (catalog or {}).values()}
            labels = {key: value for key, value in labels.items() if key[1] in identities}
            requirements = {key: value for key, value in requirements.items() if key[1] in identities}
            outcome_counts = Counter(labels=len(labels), requirements=len(requirements))
        outcomes = _Outcomes(labels, contests, requirements)
    except FleetRepoError:  # an unreadable registry cannot resolve repository identities: fail closed
        outcomes, outcome_counts = _Outcomes(), Counter({"registry_unreadable": 1})
    public_keys = frozenset(key for key, repo in (catalog or {}).items() if repo.authorized_visibility == "public")
    if public_only:
        raw_rows = [raw for raw in raw_rows
                    if catalog and raw.get("visibility") == "public" and record_visibility(raw, catalog) == "public"]
    if confirmed is not None:
        row_counts = Counter(rows=len(raw_rows))
    moments = [m for m in map(_moment, raw_rows) if m]
    first = min(moments, default=until)
    rows = [row for row in _rows(raw_rows, landing or Landing(), alias_resolver(raw_rows), publications, keys)
            if row.moment < until]
    # Build published Ukrainian PR identities before _prs() applies the effort filter and retired-model filter,
    # so matched curriculum publications with unknown effort stay excluded from code-only rework attribution.
    published_ukrainian_prs = frozenset(
        (str(row.raw.get("repo") or "public"), str(row.published_pr))
        for row in rows
        if row.review is not None and row.published is not None and row.published_pr is not None
        and _is_ukrainian_pr_class(row.task_class)
    )
    all_prs, all_record_prs = _prs(rows), _prs(rows, of_record=True)
    all_headline_prs = _prs(rows, include_published_pr=True)
    if landing is None:
        delivery_numbers = {(row.raw.get("repo") or "public", delivery["merge_sha"]): str(delivery["pr"])
                            for row in rows if row.role == "write" and (delivery := row.raw.get("landing"))}
        first_start = min((row.started for row in rows if row.started is not None), default=first)
        landing = scan_landing(primary_root, min(first, first_start) - _REWORK_WINDOW, delivery_numbers=delivery_numbers,
                               reviewed_prs={pr["key"] for pr in all_record_prs}, public_only=public_only)
        for row in rows:
            row.trailer = row.task_id in landing.task_ids
    for pr in all_record_prs:
        if (merged := landing.prs.get(pr["key"])) and merged.at < until:
            pr["diff_size"] = merged.size
    # Token spend covers every recorded model and effort, including historical routes absent from today's tables.
    token_rows = rows
    token_work = _token_work(token_rows, _settlements(batch_state_dir, until, catalog), landing.prs)
    merge_times = [pr.at for (repo, _number), pr in landing.prs.items()
                   if pr.at < until and (not public_only or repo in public_keys)]
    read_repositories = landing.repositories["read"]
    complete_landing = read_repositories > 0 and read_repositories == landing.repositories.total()
    rows = [replace(row, author=None, review_author=None)
            if row.review_author and retired_subscription_model(row.review_author) else row
            for row in rows if not retired_subscription_model(row.model)]
    merge_outcomes = [] if summary_only else _merge_outcomes(landing, rows, all_record_prs, until)
    code_merge_outcomes = [] if summary_only else _merge_outcomes(
        landing, rows, all_record_prs, until,
        code_only=True, published_ukrainian_prs=published_ukrainian_prs,
    )
    pairs = set() if summary_only else head_pairs(rows)
    touched = scan_touched(primary_root, pairs, catalog)
    # Group on page labels so tables and charts have one row per bucket. The raw repository remains the PR join key.
    page_rows = [] if summary_only else [replace(row, model=_page_model(row.model),
                         task_class=_page_class(row.task_class)) for row in rows]
    windows, metric_windows, page_windows, sample_windows, token_windows = {}, {}, {}, {}, {}
    history = _review_history(rows)
    worker_allowance: dict[str, dict[str, float | int]] = {}
    for name, days in WINDOWS.items():
        since = first if days is None else until - timedelta(days=days)
        rework_since = datetime.min.replace(tzinfo=UTC) if days is None else since
        selected = [row for row in rows if since <= row.moment]
        allowance = _WindowAllowance(selected)
        if name == "7d":
            worker_allowance = _worker_allowance(allowance.clusters)
        # A PR belongs to the window of its first review of record, and its rounds come from all of its history, so
        # a window that starts mid-PR never takes a later round for the first one.
        fine, prs = _fine(selected), [pr for pr in all_prs if since <= pr["first_at"]]
        record_prs = [pr for pr in all_record_prs if since <= pr["first_at"]]
        headline_prs = [pr for pr in all_headline_prs if since <= pr["first_at"]]
        window = {"name": name, "since": since.isoformat(), "until": until.isoformat(), "days": days,
                  "cohort": "finished_at, else started_at, in [since, until)"}
        merged_prs = sum(since <= at for at in merge_times) if complete_landing else None
        # /metrics labels come from a finite set: a model outside the catalog's known values is "other".
        # 24h stays off this label set.
        if name in METRIC_WINDOWS:
            metric_models = _models(_bounded(fine), include_samples=False)
            _stamp_allowance(metric_models, selected, allowance, model_of=metric_model)
            metric_windows[name] = {"models": metric_models, "authors": _authors(prs, metric_model)}
        if summary_only and name not in TOKEN_METRIC_WINDOWS:
            continue
        token_use, token_metrics, waste_metrics = _token_use(
            [row for row in token_rows if since <= row.moment], token_work, merged_prs,
            include_metrics=name in TOKEN_METRIC_WINDOWS)
        if name in TOKEN_METRIC_WINDOWS:
            token_windows[name] = {"rows": token_metrics, "waste": waste_metrics, "merged_prs": merged_prs}
        if summary_only:
            continue
        rework = _post_merge_rework(merge_outcomes, rework_since)
        code_rework = _post_merge_rework(code_merge_outcomes, rework_since)
        windows[name] = {"window": window, **summarize(
            selected, fine, prs, history=history, allowance=allowance, touched=touched, record_prs=record_prs,
            headline_prs=headline_prs,
            label_outcomes=_label_outcomes(outcomes, since=rework_since, until=until),
            rework=rework, code_rework=code_rework),
                         "token_use": token_use,
                         "post_merge_rework_proxy": rework}
        # Bound each member of the author id after deriving PR outcomes: a joint author stays joint, never a known model.
        page_prs, page_record_prs, page_headline_prs = (
            [{**pr, "author": _page_author(pr["author"]), "reviewer": _page_model(pr["reviewer"]),
              "class": _page_class(pr["class"])} for pr in cohort]
            for cohort in (prs, record_prs, headline_prs))
        page_selected = [row for row in page_rows if since <= row.moment]
        page_rework = _post_merge_rework(merge_outcomes, rework_since, _page_author)
        page_code_rework = _post_merge_rework(code_merge_outcomes, rework_since, _page_author)
        page_summary = summarize(
            page_selected, prs=page_prs, record_prs=page_record_prs, headline_prs=page_headline_prs,
            history=history, allowance=allowance,
            touched=touched, accuracy_rows=selected, reviewer_name=_page_model,
            label_outcomes=_label_outcomes(outcomes, since=rework_since, until=until, name=_page_model),
            rework=page_rework, code_rework=page_code_rework, author_name=_page_author)
        sample_windows[name] = {"window": window, "models": _sample_models(page_summary["models"])}
        page_windows[name] = {"window": window, **page_window(page_summary),
                              "token_use": token_use,
                              "post_merge_rework_proxy": page_rework}
        del allowance  # Release the previous window before building the next set of clusters.
    del history
    weeks = _week_groups(rows)
    bounded_weeks: _Weeks = defaultdict(_Group)
    for (week, model, effort, role), group in weeks.items():
        bounded_weeks[(week, metric_model(model), effort, role)].merge(group)
    metrics = {"windows": metric_windows, "weeks": _weeks(bounded_weeks), "token_windows": token_windows}
    if summary_only:
        return {"metrics": metrics}
    return {
        "schema_version": SCHEMA_VERSION,
        "observed_at": datetime.now(UTC).isoformat(),
        "ruff_quality": ruff_quality(batch_state_dir, raw_rows),
        "low_sample_below": LOW_SAMPLE,
        "first_record": first.isoformat() if moments else None,
        "windows": windows,
        "page_windows": page_windows,
        "sample_windows": sample_windows,
        "weeks": _weeks(weeks),
        "metrics": metrics,
        "worker_allowance": worker_allowance,
        "coverage": {"rows": dict(sorted(row_counts.items())), "landing": landing.to_dict(),
                     "publications": dict(sorted(publication_counts.items())),
                     "finding_outcomes": dict(sorted(outcome_counts.items())),
                     # Blocked-to-approved head pairs whose changed files were read from a local checkout.
                     "finding_heads": {"pairs": len(pairs), "read": len(touched)}},
    }


_RUFF_SIZE_BANDS = ((100, "0-100"), (1000, "101-1000"))


def _size_band(size: object) -> str:
    if type(size) is not int:
        return "unknown"
    return next((name for top, name in _RUFF_SIZE_BANDS if size <= top), "over-1000")


def _credit_index(rows: Iterable[Mapping[str, Any]]) -> dict[tuple[str, str], set[tuple[str, str, str]]]:
    """``(repository, commit)`` to every ``(task_id, model, class)`` that credited it at settlement.

    Only a row bound to the whole settlement identity credits anything: repository, writer task, run nonce, a model
    the runtime observed (``resolved_model_known is True``) and the dispatcher-computed credited set. A hook record,
    an ``X-Agent`` trailer or a requested model is never authorship proof.
    """
    index: dict[tuple[str, str], set[tuple[str, str, str]]] = defaultdict(set)
    for row in rows:
        commits, model, repository = row.get("credited_commits"), row.get("resolved_model"), row.get("repository")
        if (not isinstance(commits, list) or row.get("resolved_model_known") is not True
                or not isinstance(model, str) or model == "unknown" or not isinstance(repository, str)
                or not isinstance(row.get("run_nonce"), str) or not isinstance(row.get("task_id"), str)):
            continue
        for sha in commits:
            index[(repository, sha)].add((row["task_id"], model, str(row.get("class") or "unclassified")))
    return index


def _head_credit(receipt: Mapping[str, Any], index: Mapping[tuple[str, str], set[tuple[str, str, str]]]
                 ) -> tuple[str, str | None, str]:
    """``(attribution, model, task_family)``: ``model`` only when every commit of ``base..head`` is credited and all
    crediting tasks share one runtime-observed model; ``joint`` for two or more models; otherwise ``unknown``."""
    commits = receipt.get("head_commits")
    if not commits:
        return "unknown", None, "unknown"
    credit: set[tuple[str, str, str]] = set()
    for sha in commits:
        found = index.get((receipt["repository"], sha))
        if not found:
            return "unknown", None, "unknown"
        credit |= found
    models = {model for _, model, _ in credit}
    families = {family for _, _, family in credit}
    family = families.pop() if len(families) == 1 else "mixed"
    if len(models) == 1:
        return "model", models.pop(), family
    return "joint", None, family


def _review_risks(rows: Iterable[Mapping[str, Any]]) -> dict[tuple[str, int], str]:
    """The review risk of each PR's reviews (``profile/risk`` class); ``mixed`` when its reviews disagree."""
    risks: dict[tuple[str, int], set[str]] = defaultdict(set)
    for row in rows:
        task_class = row.get("class")
        if (row.get("role") == "review" and isinstance(row.get("repository"), str) and type(row.get("pr")) is int
                and isinstance(task_class, str) and task_class.count("/") == 1):
            risks[(row["repository"], row["pr"])].add(task_class.split("/", 1)[1])
    return {key: values.pop() if len(values) == 1 else "mixed" for key, values in risks.items()}


def _bucket_counts() -> dict[str, int]:
    return dict.fromkeys(RUFF_BUCKETS, 0)


def _code_failure_rate(buckets: Mapping[str, int]) -> dict[str, int]:
    # Only attempts with a proven lint outcome enter the rate; every other bucket is reported beside it.
    return {"numerator": buckets["ruff_code_failure"],
            "denominator": buckets["ruff_code_failure"] + buckets["ruff_pass"]}


def ruff_quality(batch_state_dir: Path, rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Report-only per-model CI Ruff results, from local ledgers only.

    Each stable attempt identity resolves to one winning receipt (``read_ruff_attempts``), classifies into one
    ``RUFF_BUCKETS`` bucket, and counts when its immutable start time is at or after the frozen
    ``pilot_window_start``. A head is credited to a model only through settled tasks' dispatcher-computed credited
    commits; ``joint`` and ``unknown`` heads stay out of every model's rate and are counted on their own. The
    ``ruff_code_failure_rate`` of a model is code failures over code failures plus passes; cancelled, infrastructure,
    missing-evidence, guard, base-only and ambiguous attempts are reported beside it, never inside it.
    """
    receipts, counts = read_ruff_attempts(batch_state_dir)
    if (confirmed := telemetry_reader.confirmed_public_pairs()) is not None:
        slugs = {slug for _, slug in confirmed}
        receipts = [receipt for receipt in receipts if receipt["repository"].lower() in slugs]
        counts = Counter(lines=len(receipts))
    try:
        state = read_ruff_state(batch_state_dir)
        state_reading = "absent" if state is None else "ok"
    except (OSError, ValueError, RecursionError):
        state, state_reading = None, "malformed"
    pilot = timestamp(state["pilot_window_start"]) if state else None
    index = _credit_index(rows)
    risks = _review_risks(rows)
    totals, groups = _bucket_counts(), {"joint": _bucket_counts(), "unknown": _bucket_counts()}
    models: dict[str, dict[str, int]] = defaultdict(_bucket_counts)
    keyed: dict[tuple[str, ...], dict[str, int]] = defaultdict(_bucket_counts)
    attribution: Counter[str] = Counter({"model": 0, "joint": 0, "unknown": 0})
    for receipt in receipts:
        started = timestamp(receipt["started_at"])
        if pilot is None or started is None:
            counts["untimed_or_no_pilot"] += 1
            continue
        if started < pilot:
            counts["before_pilot"] += 1
            continue
        bucket = classify_ruff_attempt(receipt)
        kind, model, family = _head_credit(receipt, index)
        totals[bucket] += 1
        attribution[kind] += 1
        (models[model] if model is not None else groups[kind])[bucket] += 1
        keyed[(receipt["repository"], family, risks.get((receipt["repository"], receipt["pr"]), "unknown"),
               _size_band(receipt["diff_size"]), str(receipt["check_version"]), kind, model or kind)][bucket] += 1
    denominator = sum(totals.values())
    return {
        "report_only": True,
        "state": state_reading,
        "pilot_window_start": state["pilot_window_start"] if state else None,
        "watermark": state["watermark"] if state else None,
        "incomplete_intervals": list(state["incomplete_intervals"]) if state else [],
        "denominator": denominator,
        "buckets": totals,
        "attribution": dict(attribution),
        "ruff_code_failure_rate": _code_failure_rate(
            {name: sum(group[name] for group in models.values()) for name in RUFF_BUCKETS}),
        "models": [{"model": name, "attempts": sum(group.values()), "buckets": group,
                    "ruff_code_failure_rate": _code_failure_rate(group)} for name, group in sorted(models.items())],
        "joint": {"attempts": sum(groups["joint"].values()), "buckets": groups["joint"]},
        "unknown": {"attempts": sum(groups["unknown"].values()), "buckets": groups["unknown"]},
        "by_key": [{"repository": key[0], "task_family": key[1], "risk": key[2], "diff_size": key[3],
                    "check_version": key[4], "attribution": key[5], "model": key[6] if key[5] == "model" else None,
                    "attempts": sum(group.values()), "buckets": group}
                   for key, group in sorted(keyed.items())],
        "coverage": dict(sorted(counts.items())),
    }


def _scoped_key(ctx: MonitorContext, name: str) -> str:
    """Construct canonical model-stats keys from the pre-resolved root without I/O, locks, or executor hops."""
    resolved = getattr(ctx.roots, "resolved_project_root", "")
    if isinstance(resolved, str) and resolved:
        return f"{resolved}:{name}:{SCHEMA_VERSION}"
    return ctx_scoped_ttl_key(ctx, name, SCHEMA_VERSION)


def _cache_key(ctx: MonitorContext) -> str:
    return _scoped_key(ctx, "model-stats")


def _public_cache_key(ctx: MonitorContext) -> str:
    return _scoped_key(ctx, "model-stats-public")


def confirmed_cache_key(ctx: MonitorContext, confirmed: frozenset[tuple[str, str]]) -> str:
    prefix = _scoped_key(ctx, "model-stats-confirmed") + ":"
    key = prefix + repr(sorted(confirmed))
    cache_retain(prefix, key)
    return key


def store_collector_summary(ctx: MonitorContext, public: bool, summary: dict[str, Any], observed_at: float) -> None:
    """Keep only the planning or metrics projection, never a second full analytics snapshot."""
    key = _public_cache_key(ctx) if public else _cache_key(ctx)
    cache_set(key + ":collector", (telemetry_reader.confirmed_public_pairs(), summary, max(0.0, time.time() - observed_at)))


def _compute(ctx: MonitorContext, *, public_only: bool = False) -> Callable[[], dict[str, Any]]:
    return lambda: collect(ctx.roots.batch_state_dir, ctx.roots.live_repo_root, public_only=public_only)


def _cold_wait_seconds() -> float:
    """Bound cold-request wait strictly below the Monitor's HTTP request timeout (even at the 0.1 s floor)."""
    return min(COLD_WAIT_SECONDS, request_timeout_s() / 2.0)


_REFRESH_OUTCOMES: tuple[tuple[str, str], ...] = (
    ("succeeded", "ok"),
    ("skipped", "already_in_flight"),
    ("skipped", "already_fresh"),
    ("failed", "thread_start_failed"),
    ("failed", "context_error"),
    ("failed", "timeout"),
    ("failed", "os_error"),
    ("failed", "collect_error"),
)

@dataclass(slots=True)
class _Flight:
    future: concurrent.futures.Future[dict[str, Any]]
    started_at: float
    scope: str


_log = logging.getLogger(__name__)
_monotonic: Callable[[], float] = time.monotonic
_flights: dict[str, _Flight] = {}
_refresh_counts: dict[str, Counter[tuple[str, str]]] = defaultdict(Counter)
_cold_failures: dict[str, tuple[float, str]] = {}
_refreshing_lock = threading.Lock()


def _failure_reason(exc: BaseException) -> str:
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
        return "timeout"
    if isinstance(exc, OSError):
        return "os_error"
    return "collect_error"


def _log_refresh(
    *,
    scope: str,
    outcome: str,
    reason: str,
    duration_s: float | None = None,
    in_flight_s: float | None = None,
    exc_info: bool | BaseException = False,
) -> None:
    if outcome == "failed":
        if duration_s is not None:
            _log.warning(
                "model-stats refresh failed: scope=%s reason=%s duration_s=%.1f",
                scope, reason, duration_s, exc_info=exc_info,
            )
        else:
            _log.warning("model-stats refresh failed: scope=%s reason=%s", scope, reason, exc_info=exc_info)
        return
    if outcome == "skipped":
        if in_flight_s is not None:
            if in_flight_s >= REFRESH_SECONDS:
                _log.warning(
                    "model-stats refresh skipped: scope=%s reason=%s in_flight_s=%.1f",
                    scope, reason, in_flight_s,
                )
            else:
                _log.info(
                    "model-stats refresh skipped: scope=%s reason=%s in_flight_s=%.1f",
                    scope, reason, in_flight_s,
                )
        else:
            _log.info("model-stats refresh skipped: scope=%s reason=%s", scope, reason)
        return
    if duration_s is not None and duration_s >= REFRESH_SECONDS:
        _log.warning(
            "model-stats refresh succeeded (slow): scope=%s reason=%s duration_s=%.1f",
            scope, reason, duration_s,
        )
    elif duration_s is not None:
        _log.info(
            "model-stats refresh succeeded: scope=%s reason=%s duration_s=%.1f",
            scope, reason, duration_s,
        )
    else:
        _log.info("model-stats refresh succeeded: scope=%s reason=%s", scope, reason)


def _refresh_counts_snapshot(key: str | None) -> Counter[tuple[str, str]]:
    if key is None:
        return Counter()
    with _refreshing_lock:
        counts = _refresh_counts.get(key)
        return Counter(counts) if counts is not None else Counter()


def _run_flight(key: str, flight: _Flight, compute: Callable[[], dict[str, Any]]) -> None:
    """Execute one single-flight collection on its dedicated thread, recording outcome once after cache write."""
    try:
        value = compute()
        cache_set(key, value)
    except Exception as exc:
        duration_s = max(0.0, _monotonic() - flight.started_at)
        reason = _failure_reason(exc)
        is_cold = flight.scope == "full" and cache_get_stored(key) is None
        with _refreshing_lock:
            _refresh_counts[key][("failed", reason)] += 1
            if is_cold:
                _cold_failures[key] = (_monotonic(), type(exc).__name__)
            if _flights.get(key) is flight:
                _flights.pop(key, None)
        _log_refresh(
            scope=flight.scope, outcome="failed", reason=reason,
            duration_s=duration_s, exc_info=exc,
        )
        if not flight.future.done():
            flight.future.set_exception(exc)
        return
    except BaseException as exc:
        with _refreshing_lock:
            if _flights.get(key) is flight:
                _flights.pop(key, None)
        if not flight.future.done():
            flight.future.set_exception(exc)
        raise

    duration_s = max(0.0, _monotonic() - flight.started_at)
    with _refreshing_lock:
        _cold_failures.pop(key, None)
        _refresh_counts[key][("succeeded", "ok")] += 1
        if _flights.get(key) is flight:
            _flights.pop(key, None)
    _log_refresh(scope=flight.scope, outcome="succeeded", reason="ok", duration_s=duration_s)
    if not flight.future.done():
        flight.future.set_result(value)


def _ensure_flight(
    key: str,
    compute: Callable[[], dict[str, Any]],
    *,
    scope: str,
    record_skip: bool,
) -> tuple[_Flight | None, dict[str, Any] | None, str | None]:
    """Claim or join the per-key single flight, owning its thread and future directly.

    Returns ``(flight, fresh_cached, active_cold_error)``:
    - If a flight is already running for ``key``, returns ``(existing, None, None)`` (recording
      ``skipped/already_in_flight`` when ``record_skip`` is True).
    - If a fresh cached snapshot exists, returns ``(None, cached, None)`` (recording
      ``skipped/already_fresh`` when ``record_skip`` is True).
    - For cold HTTP callers (``record_skip`` is False), returns ``(None, None, error_name)`` while a recent
      cold-flight failure is within ``COLD_FAILURE_TTL_SECONDS``.
    - Otherwise registers one ``_Flight`` and starts its dedicated daemon thread directly (never queuing into a
      shared ``ThreadPoolExecutor`` that could run an orphaned callable after a failed thread start).
    """
    now = _monotonic()
    skip_reason: str | None = None
    in_flight_s: float | None = None
    cached_value: dict[str, Any] | None = None
    existing: _Flight | None = None
    flight: _Flight | None = None
    with _refreshing_lock:
        existing = _flights.get(key)
        if existing is not None:
            in_flight_s = max(0.0, now - existing.started_at)
            if record_skip:
                _refresh_counts[key][("skipped", "already_in_flight")] += 1
                skip_reason = "already_in_flight"
        else:
            cached = cache_get(key, REFRESH_SECONDS)
            if cached is not None:
                cached_value = cast(dict[str, Any], cached)
                if record_skip:
                    _refresh_counts[key][("skipped", "already_fresh")] += 1
                    skip_reason = "already_fresh"
            else:
                if not record_skip and scope == "full" and cache_get_stored(key) is None:
                    failed = _cold_failures.get(key)
                    if failed is not None:
                        if (now - failed[0]) < COLD_FAILURE_TTL_SECONDS:
                            return None, None, failed[1]
                        _cold_failures.pop(key, None)
                flight = _Flight(future=concurrent.futures.Future(), started_at=now, scope=scope)
                _flights[key] = flight
    if existing is not None:
        if skip_reason is not None:
            _log_refresh(scope=scope, outcome="skipped", reason=skip_reason, in_flight_s=in_flight_s)
        return existing, None, None
    if cached_value is not None:
        if skip_reason is not None:
            _log_refresh(scope=scope, outcome="skipped", reason=skip_reason)
        return None, cached_value, None

    assert flight is not None
    try:
        threading.Thread(
            target=_run_flight if scope == "public" else bind_collector_batch(_run_flight),
            args=(key, flight, compute),
            name="model-stats-refresh", daemon=True,
        ).start()
    except Exception as exc:
        duration_s = max(0.0, _monotonic() - flight.started_at)
        is_cold = scope == "full" and cache_get_stored(key) is None
        with _refreshing_lock:
            if _flights.get(key) is flight:
                _flights.pop(key, None)
            _refresh_counts[key][("failed", "thread_start_failed")] += 1
            if is_cold:
                _cold_failures[key] = (_monotonic(), type(exc).__name__)
        _log_refresh(
            scope=scope, outcome="failed", reason="thread_start_failed",
            duration_s=duration_s, exc_info=exc,
        )
        if not flight.future.done():
            flight.future.set_exception(exc)
    except BaseException as exc:
        with _refreshing_lock:
            if _flights.get(key) is flight:
                _flights.pop(key, None)
        if not flight.future.done():
            flight.future.set_exception(exc)
        raise
    return flight, None, None


def drain_flights_for_tests(timeout_s: float = 10.0) -> None:  # not-a-parameter: test-only thread join bound
    """Wait for in-flight model-stats refresh threads before test teardown finishes."""
    deadline = time.monotonic() + timeout_s
    while True:
        with _refreshing_lock:
            pending = [flight.future for flight in _flights.values() if not flight.future.done()]
        if not pending:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        concurrent.futures.wait(pending, timeout=remaining)
    with _refreshing_lock:
        alive = [f"model-stats-refresh({key})" for key, flight in _flights.items() if not flight.future.done()]
    if alive:
        raise RuntimeError(f"model-stats refresh worker(s) still alive after drain: {', '.join(alive)}")


def _wait_future(flight: _Flight) -> asyncio.Future[dict[str, Any]]:
    """Create a per-request asyncio.Future fed by ``flight.future`` without propagating cancellation."""
    loop = asyncio.get_running_loop()
    waiter: asyncio.Future[dict[str, Any]] = loop.create_future()

    def _copy(done_cf: concurrent.futures.Future[dict[str, Any]]) -> None:
        if waiter.done():
            return
        if done_cf.cancelled():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(lambda: None if waiter.done() else waiter.cancel())
            return
        exc = done_cf.exception()
        if exc is not None:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(lambda: None if waiter.done() else waiter.set_exception(exc))
            return
        val = done_cf.result()
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(lambda: None if waiter.done() else waiter.set_result(val))

    flight.future.add_done_callback(_copy)
    return waiter


def _discard_waiter(waiter: asyncio.Future[dict[str, Any]]) -> None:
    """Cancel a pending request-local waiter or consume a settled exception without touching the shared flight."""
    if not waiter.done():
        waiter.cancel()
    elif not waiter.cancelled():
        waiter.exception()


def _refresh_off_loop(key: str, compute: Callable[[], dict[str, Any]], *, scope: str = "full") -> None:
    """Start at most one background refresh per key, through the shared single flight.

    The refresh is a TTL read, never a forced one: whichever caller starts the collect, a refresh that runs after
    that collect stored its snapshot finds it fresh and collects nothing (the flight stores the value before it
    releases the flight, so a caller sees either the running flight or the stored snapshot).
    """
    _ensure_flight(key, compute, scope=scope, record_skip=True)


def cached_snapshot(
    ctx: MonitorContext, *, public_only: bool = False, schedule_refresh: bool = True,
) -> tuple[dict[str, Any], float] | None:
    """The stored snapshot and its age; starts the single-flight refresh when absent or older than 300 s.

    ``public_only`` reads the separate public-scope snapshot that ``/metrics`` shows.
    ``schedule_refresh`` False is a cache-only read: it never starts a collection.
    """
    key = _public_cache_key(ctx) if public_only else _cache_key(ctx)
    if collector_task_batch(ctx.roots.batch_state_dir / "tasks") is not None:
        # Planning, orient and scrapes must not restart a heavy refresh in the parent.
        entry = cache_get_stored(key + ":collector")
        if entry is None:
            return None
        (pairs, summary, duration), age = cast(tuple[tuple[object, dict[str, Any], float], float], entry)
        if public_only and pairs != telemetry_reader.confirmed_public_pairs():
            return None
        return summary, age + duration
    stored = cache_get_stored(key)
    if schedule_refresh and (stored is None or stored[1] >= REFRESH_SECONDS):
        _refresh_off_loop(key, _compute(ctx, public_only=public_only), scope="public" if public_only else "full")
    return None if stored is None else (cast(dict[str, Any], stored[0]), stored[1])


def _sample_models(models: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Reply text for ``view=samples``: one row per model that has any. Empty mappings are omitted."""
    found = []
    for model in models:
        samples = model.get("unparsed_samples")
        if samples:
            found.append({"model": model["model"], "role": model["role"], "unparsed_samples": samples,
                          "unparsed_sample_efforts": model["unparsed_sample_efforts"]})
    return found


def page_window(payload: Mapping[str, Any]) -> dict[str, Any]:
    """The dashboard projection: model and effort totals plus chart series, without the class tree, week dump or
    reply text. ``PAGE_DROP`` is the only omission list."""
    models = []
    for model in payload.get("models", []):
        slim = {key: value for key, value in model.items() if key not in PAGE_DROP}
        slim["by_effort"] = [{key: value for key, value in effort.items() if key not in PAGE_DROP}
                             for effort in model.get("by_effort", [])]
        models.append(slim)
    return {key: value for key, value in {**payload, "models": models}.items() if key != "weeks"}


@router.get("")
async def model_stats(
    window: Literal["24h", "7d", "30d", "90d", "all"] = Query(
        default="7d", description="Window: 24h, 7d, 30d, 90d or all"),
    view: Literal["full", "page", "samples", "tokens"] = Query(
        default="full",
        description="full keeps every class; page is the dashboard projection without reply text; "
                    "samples is that reply text alone; tokens is the token-use summary alone"),
    ctx: MonitorContext = Depends(get_ctx),
) -> JSONResponse:
    """Write and review outcomes per model, effort, role and task class over one window.

    Serve one window of the cached snapshot; a refresh runs off-loop with the shared single flight.

    With no snapshot yet (a fresh Monitor), the request itself starts or joins that flight (and schedules no
    background refresh beside it), waits for it up to ``COLD_WAIT_SECONDS`` and is answered as soon as it finishes,
    so the first page load waits for the collect itself, never a poll interval.
    """
    confirmed = telemetry_reader.confirmed_public_pairs()
    key = _cache_key(ctx)
    if confirmed is not None:
        # All fifteen variants share one computation, never the trusted or pre-revocation aggregate.
        key = confirmed_cache_key(ctx, confirmed)
        await cache_get_or_compute_async(key, REFRESH_SECONDS, _compute(ctx, public_only=True))
        stored = cache_get_stored(key)
        if stored is None:
            return JSONResponse({"status": "unavailable"}, status_code=503)
    else:
        stored = cache_get_stored(key)
    if confirmed is None and stored is not None and stored[1] >= REFRESH_SECONDS:
        _refresh_off_loop(key, _compute(ctx), scope="full")
    if stored is None:
        flight, cached, failed_error = _ensure_flight(key, _compute(ctx), scope="full", record_skip=False)
        if failed_error is not None:
            return JSONResponse({"status": "unavailable", "schema_version": SCHEMA_VERSION,
                                 "error": failed_error}, status_code=503,
                                headers=snapshot_headers(None, FRESHNESS_BOUND_SECONDS, unavailable=True))
        if cached is not None:
            refreshed = cache_get_stored(key)
            stored = refreshed if refreshed is not None else (cached, 0.0)
        else:
            assert flight is not None
            if flight.future.done():
                try:
                    computed = flight.future.result()
                except Exception as exc:
                    return JSONResponse({"status": "unavailable", "schema_version": SCHEMA_VERSION,
                                         "error": type(exc).__name__}, status_code=503,
                                        headers=snapshot_headers(None, FRESHNESS_BOUND_SECONDS, unavailable=True))
            else:
                waiter = _wait_future(flight)
                try:
                    done, _ = await asyncio.wait({waiter}, timeout=_cold_wait_seconds())
                except BaseException:
                    _discard_waiter(waiter)
                    raise
                if not done:  # only this request's wait expired: the shared flight keeps running and the page asks again
                    _discard_waiter(waiter)
                    return JSONResponse({"status": "pending", "schema_version": SCHEMA_VERSION},
                                        headers={**snapshot_headers(None, FRESHNESS_BOUND_SECONDS, unavailable=True),
                                                 "Retry-After": "1"})
                try:
                    computed = waiter.result()
                except Exception as exc:  # the collect itself failed (any type): reported, never polled by the page
                    return JSONResponse({"status": "unavailable", "schema_version": SCHEMA_VERSION,
                                         "error": type(exc).__name__}, status_code=503,
                                        headers=snapshot_headers(None, FRESHNESS_BOUND_SECONDS, unavailable=True))
            stored = (computed, 0.0)
    snapshot, age = cast(dict[str, Any], stored[0]), stored[1]
    headers = snapshot_headers(age, FRESHNESS_BOUND_SECONDS)
    if view == "tokens":
        selected = snapshot["page_windows"][window]
        return JSONResponse({"schema_version": snapshot["schema_version"], "status": "ok", "age_seconds": round(age, 1),
                             **{key: selected[key] for key in ("window", "token_use")}}, headers=headers)
    if view == "samples":
        samples = snapshot.get("sample_windows")
        window_samples = samples.get(window) if isinstance(samples, Mapping) else None
        if not isinstance(window_samples, Mapping):
            return JSONResponse({"status": "unavailable", "schema_version": SCHEMA_VERSION,
                                 "error": "samples_unavailable"}, status_code=503,
                                headers=snapshot_headers(None, FRESHNESS_BOUND_SECONDS, unavailable=True))
        payload = {"schema_version": snapshot["schema_version"], "status": "ok",
                   "age_seconds": round(age, 1), **window_samples}
        return JSONResponse(payload, headers=headers)
    body = {name: value for name, value in snapshot.items() if name not in _UNSERVED}
    window_key = "windows"
    if view == "page":
        window_key = "page_windows"
        del body["weeks"]
        # The dashboard projection keeps its closed label set; the report-only Ruff figures are view=full (#1615).
        body.pop("ruff_quality", None)
        coverage = body["coverage"]
        body["coverage"] = {**coverage, "landing": _page_landing(coverage["landing"])}
    payload = {**body, **snapshot[window_key][window], "status": "ok", "age_seconds": round(age, 1)}
    return JSONResponse(payload, headers=headers)


@router.get("/planning")
def model_planning(ctx: MonitorContext = Depends(get_ctx), view: str | None = None) -> JSONResponse:
    """Open-issue blocker ranking, ready cards with disjoint write paths and pool allowance at next reset.

    Planning data is independent of the selected model-statistics window.

    Issue references are public only while GitHub confirms their exact repository public now.
    """
    payload = stored_planning(ctx, monitor=True) if view == "monitor" else stored_planning(ctx)
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


def stored_planning(ctx: MonitorContext, *, cache_only: bool = False, monitor: bool = False) -> dict[str, Any]:
    """The planning payload the route serves; ``cache_only`` starts no collection and never waits."""
    snapshot = cached_snapshot(ctx, schedule_refresh=False) if cache_only else cached_snapshot(ctx)
    rates = snapshot[0].get("worker_allowance", {}) if snapshot and snapshot[1] <= FRESHNESS_BOUND_SECONDS else {}
    if monitor:
        return planning.stored_payload(ctx, rates, cache_only=cache_only, monitor=monitor_projects())
    return planning.stored_payload(ctx, rates, cache_only=cache_only)


# Grafana's contract (docs/runbooks/model-stats.md): names and label sets change only with that runbook.
_LABELS = ["window", "model", "effort", "role"]
_WEEK_LABELS = ["week", "model", "effort", "role"]


def _gauge(name: str, help_text: str, labels: list[str]) -> GaugeMetricFamily:
    return GaugeMetricFamily(f"lu_model_stats_{name}", help_text, labels=labels)


class ModelStatsCollector:
    """Expose the public-scope snapshot on the shared ``/metrics``; a scrape never computes, it only schedules a refresh.

    Only confirmed-public settlements feed it, so a private or unclassified settlement never moves a series.
    """

    def __init__(self, context: MonitorContext) -> None:
        self.context = context
        self._context_errors = 0
        self._context_errors_lock = threading.Lock()

    def _refresh_counter(self) -> CounterMetricFamily:
        try:
            public_key: str | None = _public_cache_key(self.context)
        except Exception:
            public_key = None
        counts = _refresh_counts_snapshot(public_key)
        with self._context_errors_lock:
            context_errors = self._context_errors
        if context_errors:
            counts[("failed", "context_error")] += context_errors
        counter = CounterMetricFamily(
            "lu_model_stats_snapshot_refreshes",
            "Public model-stats snapshot refresh attempts by outcome and reason.",
            labels=["outcome", "reason"],
        )
        for outcome, reason in _REFRESH_OUTCOMES:
            counter.add_metric([outcome, reason], counts[(outcome, reason)])
        return counter

    def collect(self) -> Iterator[Metric]:
        try:
            stored = cached_snapshot(self.context, public_only=True)
        except Exception:  # an unusable context never breaks the scrape
            with self._context_errors_lock:
                self._context_errors += 1
            _log_refresh(scope="public", outcome="failed", reason="context_error", exc_info=True)
            stored = None
        health = GaugeMetricFamily("lu_model_stats_collection_success", "Whether a model-stats snapshot exists.")
        health.add_metric([], int(stored is not None))
        yield health
        yield self._refresh_counter()
        if stored is None:
            return
        snapshot, age = stored
        age_gauge = GaugeMetricFamily("lu_model_stats_snapshot_age_seconds", "Age of the model-stats snapshot.")
        age_gauge.add_metric([], round(age, 3))
        yield age_gauge
        yield from self._windows(snapshot["metrics"]["windows"])
        yield from self._weeks(snapshot["metrics"]["weeks"])
        yield from self._token_gauges(snapshot["metrics"].get("token_windows", {}), age)

    @staticmethod
    def _token_gauges(windows: Mapping[str, Mapping[str, Any]], age: float) -> Iterator[GaugeMetricFamily]:
        labels = ["window", "model", "work_type"]
        usage = {field: GaugeMetricFamily(f"lu_tokens_{field}", f"Recorded {field.replace('_', ' ')} tokens.",
                                          labels=labels) for field in TOKEN_FIELDS}
        per_pr = GaugeMetricFamily("lu_tokens_per_merged_pr", "Recorded tokens per observed merged PR.", labels=labels)
        waste = GaugeMetricFamily("lu_tokens_waste", "Recorded token volume by waste class.",
                                  labels=["window", "model", "waste_class"])
        token_age = GaugeMetricFamily("lu_token_data_age_seconds", "Age of the cached token snapshot.")
        token_age.add_metric([], round(age, 3))
        for name, window in windows.items():
            merged = window["merged_prs"]
            for model, kind, totals in window["rows"]:
                values = [name, model, kind]
                for count_name, gauge in usage.items():
                    gauge.add_metric(values, totals[count_name])
                if merged:
                    per_pr.add_metric(values, sum(totals.values()) / merged)
            for model, waste_class, totals in window["waste"]:
                waste.add_metric([name, model, waste_class], sum(totals.values()))
        yield from usage.values()
        yield per_pr
        yield waste
        yield token_age

    @staticmethod
    def _windows(windows: Mapping[str, Mapping[str, Any]]) -> Iterator[GaugeMetricFamily]:
        g = {
            "tasks": _gauge("tasks", "Settled tasks in the window.", _LABELS),
            "landed": _gauge("landed", "Write tasks in the window that landed on a registered main.", _LABELS),
            "not_done": _gauge("not_done", "Tasks in the window that ended in a status other than done.",
                               [*_LABELS, "status"]),
            "median": _gauge("wall_seconds_median", "Median task wall time in seconds.", _LABELS),
            "p90": _gauge("wall_seconds_p90", "90th percentile task wall time in seconds.", _LABELS),
            "output": _gauge("output_tokens_per_landed", "Output tokens of all write tasks per landed task.", _LABELS),
            "blocking": _gauge("blocking_findings_per_review", "P0-P1 findings per read review result.", _LABELS),
            "rounds": _gauge("review_rounds_per_pr", "Distinct reviewed heads per authored PR (role author).",
                             _LABELS),
            "allowance": _gauge("allowance_pct_points_per_landed",
                                "Weekly allowance points spent per landed task, tasks with both readings only.",
                                _LABELS),
        }
        for name, window in windows.items():
            for model in window["models"]:
                for entry in (model, *model["by_effort"]):
                    labels = [name, model["model"], entry["effort"], model["role"]]
                    g["tasks"].add_metric(labels, entry["tasks"])
                    for status in (*STATUSES[1:], "other"):
                        if entry["status"][status]:
                            g["not_done"].add_metric([*labels, status], entry["status"][status])
                    for key, value in (("median", entry["wall_seconds"]["median"]),
                                       ("p90", entry["wall_seconds"]["p90"])):
                        if value is not None:
                            g[key].add_metric(labels, value)
                    rates = (("output", "output_tokens_per_landed"), ("allowance", "allowance_pct_points_per_landed"),
                             ("blocking", "blocking_per_review"))
                    if model["role"] == "write":
                        g["landed"].add_metric(labels, entry["landed"])
                    for key, field_name in rates:
                        value = (entry.get(field_name) or {}).get("value")
                        if value is not None:
                            g[key].add_metric(labels, value)
            for author in window["authors"]:
                if author["rounds_per_pr"]["value"] is not None:
                    g["rounds"].add_metric([name, author["model"], ALL_EFFORTS, "author"],
                                           author["rounds_per_pr"]["value"])
        yield from g.values()

    @staticmethod
    def _weeks(weeks: Iterable[Mapping[str, Any]]) -> Iterator[GaugeMetricFamily]:
        tasks = _gauge("week_tasks", "Settled tasks per ISO week.", _WEEK_LABELS)
        landed = _gauge("week_landed", "Landed write tasks per ISO week.", _WEEK_LABELS)
        not_done = _gauge("week_not_done", "Tasks per ISO week that did not end done.", [*_WEEK_LABELS, "status"])
        for week in weeks:
            labels = [week["week"], week["model"], week["effort"], week["role"]]
            tasks.add_metric(labels, week["tasks"])
            if week["role"] == "write":
                landed.add_metric(labels, week["landed"])
            for status, count in week["status"].items():
                if status != "done":
                    not_done.add_metric([*labels, status], count)
        yield tasks
        yield landed
        yield not_done

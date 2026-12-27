"""Report committed dispatch work awaiting delivery or review fixes (#11212).

Only cadence state and explicitly requested Fleet messages are written.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import sys
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from lu_machinery.common import github_client, json_depth
from lu_machinery.common.journal_severity import prefix_lines
from lu_machinery.common.repo_root import MachineryConfigError, state_root
from lu_machinery.common.task_store_paths import tasks_dir as default_tasks_dir
from lu_machinery.fleet.ignored_task_output import succession_streams
from lu_machinery.fleet.pr_identity import RecordRepositoryRefusal, record_repository
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.fleet_comms.review_publication import DEFAULT_STATUS_CONTEXT
from lu_machinery.orchestration import stale_task_records as stale
from lu_machinery.orchestration.fleet_repos import (
    FleetRepo,
    FleetRepoError,
    MissingFleetCheckout,
    load_fleet_repos,
    resolve_active_fleet_repo,
    resolve_fleet_repo,
)
from lu_machinery.orchestration.fleet_taxonomy import load_fleet_taxonomy
from lu_machinery.orchestration.integration_sweep import GitHubAdapter, SweepError, lookup_verdict
from lu_machinery.orchestration.task_record_store import (
    TaskInventory,
    iter_indexed_task_records,
    iter_task_records,
    read_task_record,
)
from lu_machinery.orchestration.validate_fleet_taxonomy import (
    load_validated_assignments,
    validate_area_assignments_parity,
)
from lu_machinery.orchestration.worktree_claims import RELEASED_TASK_STATUSES
from lu_machinery.session_streams.store import TURN_HOLDER_HARNESS
from lu_machinery.session_supervisor.remote import (
    RemoteEpicClient,
    RemoteSupervisorError,
    RemoteUnreachableError,
    envelope_digest,
)

# This package's import name, from the unresolved file location: never from __package__, which a
# short import spelling (orchestration.x with scripts/ on sys.path) shortens. Its dotted parts
# are also its directories in checkout-relative paths.
_PACKAGE = f"{Path(os.path.abspath(__file__)).parents[1].name}.{Path(os.path.abspath(__file__)).parent.name}"
_MODULE = f"{_PACKAGE}.{Path(__file__).stem}"

UNPUSHED_STATUSES = frozenset({"needs_finalize", "failed", "timeout", "timed_out", "timed-out"})
TERMINAL = RELEASED_TASK_STATUSES | UNPUSHED_STATUSES
MAX_AGE_DAYS = 14
GRACE_SECONDS = 2 * 3600
# GitHub merge-queue candidate branches: gh-readonly-queue/<base>/pr-<number>-<base sha>.
MERGE_QUEUE_PREFIX = "gh-readonly-queue/"
# A held dispatch-turn lease after settlement or past its run budget is surfaced to claude-cto
# (DRIVERS-1122). Short settle grace avoids racing an in-flight supervisor release call.
TURN_LEASE_SETTLE_GRACE_SECONDS = 60
TURN_LEASE_OVERDUE_GRACE_SECONDS = 900
TURN_LEASE_RECORDLESS_GRACE_SECONDS = 120
_TURN_LEASE_RECOVERY_ADVICE = (
    "Confirm the turn scope and child tasks are gone; never use TTL takeover for dispatch-turn leases. "
    "Keep an active lease held until expired, then close using the exact fenced lease envelope "
    "(RemoteEpicClient.release / host_admission.release_turn; see docs/runbooks/session-supervisor.md; "
    "never unfenced session_supervisor release --force)."
)
# Every task-record field a report reads after loading, here or in the helpers it calls. ``auto_finalize`` and
# ``review`` are kept in part (kept_fields). A field missing here reads as absent, so add each new one.
RECORD_FIELDS = (
    "task_id", "run_nonce", "status", "mode", "initiator", "pr",
    "started_at", "finished_at", "duration_s",
    "repository", "repository_id", "repo",
    "worktree_branch", "worktree_path", "worktree_disposition", "review_branch",
    "worktree_base_sha", "final_branch_head_commit", "commits_ahead",
    "turn_lease",  # dispatcher.host_admission.TURN_LEASE_KEY
    "scope_runtime_max_s", "scope_stop_timeout_s", "hard_timeout",
)
# A persistent scan error stays in the journal without a line on every keeper minute.
_SUMMARY = timedelta(hours=1)
_CHECKPOINT_KEYS = frozenset({"report", "route", "github_backoff_until"})
# Bounded cooldown when GitHub reports pool_exhausted / github_rate_limited without a usable future reset_at.
RATE_LIMIT_DEFAULT_BACKOFF_SECONDS = 300
RATE_LIMIT_MAX_BACKOFF_SECONDS = 3600
_CLOSED_PRS_QUERY = """query($owner:String!, $name:String!, $cursor:String) {
  repository(owner:$owner, name:$name) {
    nameWithOwner
    pullRequests(first:100, after:$cursor, states:[CLOSED, MERGED],
                 orderBy:{field:UPDATED_AT, direction:DESC}) {
      nodes { number url updatedAt mergedAt headRefName headRefOid
              headRepository { nameWithOwner } mergeCommit { oid } }
      pageInfo { hasNextPage endCursor }
    }
  }
}"""


def closed_pull_pager(slug: str):
    """Fetch only the fields the merged-head index uses, in its 100-record pages."""
    owner, name = slug.split("/", 1)
    client = github_client.GitHubClient()
    cursor = None
    finished = False

    def page(_slug: str, number: int) -> list[dict[str, Any]]:
        nonlocal cursor, finished
        if finished:
            return []
        result = client.request(
            "POST", "graphql", payload={"query": _CLOSED_PRS_QUERY,
                                         "variables": {"owner": owner, "name": name, "cursor": cursor}},
            fresh=True,
        )
        try:
            target = result.require_fresh()["data"]["repository"]
            connection = target["pullRequests"]
            nodes, info = connection["nodes"], connection["pageInfo"]
            more, next_cursor = info["hasNextPage"], info["endCursor"]
            if (target["nameWithOwner"].casefold() != slug.casefold() or not isinstance(nodes, list)
                    or len(nodes) > 100 or type(more) is not bool
                    or (more and (len(nodes) != 100 or not isinstance(next_cursor, str) or next_cursor == cursor))):
                raise ValueError("incomplete closed PR page")
            rows = [
                {"number": node["number"], "html_url": node["url"], "updated_at": node["updatedAt"],
                 "merged_at": node["mergedAt"], "merge_commit_sha": (node["mergeCommit"] or {}).get("oid"),
                 "head": {"ref": node["headRefName"], "sha": node["headRefOid"],
                          "repo": {"full_name": (node["headRepository"] or {}).get("nameWithOwner")}}}
                for node in nodes
            ]
        except (KeyError, TypeError, AttributeError) as exc:
            raise ValueError("malformed closed PR page") from exc
        cursor, finished = next_cursor, not more
        return rows

    return page


# GraphQL commit field for the recorded review status. An alarm reads it to see that a reviewed change is waiting;
# it approves, queues and refuses nothing.
REVIEW_STATUS_FIELD = f'status {{ context(name: "{DEFAULT_STATUS_CONTEXT}") {{ state }} }}'


def review_status(commit: Mapping[str, Any]) -> str | None:
    """The state :data:`REVIEW_STATUS_FIELD` answered for ``commit``, or None when no review is recorded."""
    context = (commit["status"] or {}).get("context") or {}
    state: str | None = context.get("state")
    return state


def owner_lanes() -> dict[str, str]:
    """Resolve current slots and retired initiators through their registered stream."""
    raw_assignments = load_validated_assignments()["assignments"]
    areas = load_fleet_taxonomy().areas
    validate_area_assignments_parity(areas, raw_assignments)
    lanes = {slot: slot for entry in raw_assignments.values() for slot in entry["slots"]}
    stream_slots = {
        f"epic:{epic.number}": raw_assignments[area]["slots"]
        for area, spec in areas.items()
        for epic in spec.epics
    }
    succession, _ = succession_streams()
    for initiator, stream in succession.items():
        slots = stream_slots.get(stream, [])
        if initiator not in lanes and slots:
            # Keep the provider when its successor slot exists; otherwise use
            # the stream's first registered slot, never an invented identity.
            provider = initiator.split("-", 1)[0]
            lanes[initiator] = next((slot for slot in slots if slot.startswith(provider + "-")), slots[0])
    return lanes


def owner(record: dict[str, Any], lanes: dict[str, str]) -> str:
    """Dispatch initiator is the owner, independently of the worker's provider."""
    initiator = record.get("initiator")
    return lanes.get(initiator, "claude-cto") if isinstance(initiator, str) else "claude-cto"


def kept_fields(record: dict[str, Any]) -> dict[str, Any]:
    """The part of a task record a report reads, so a scan never holds whole records.

    A record is about 17 KB of JSON and a scan keeps thousands of them until it ends. Whole, they outgrow the
    memory limit of the service, which then spends its run on swapping (#3198).
    """
    kept = {key: record[key] for key in RECORD_FIELDS if key in record}
    if isinstance(finalize := record.get("auto_finalize"), dict):
        kept["auto_finalize"] = {"commit_sha": finalize.get("commit_sha")}
    if record.get("review"):
        kept["review"] = True
    return kept


def abandoned(record: dict[str, Any]) -> bool:
    receipt = record.get("worktree_abandon")
    return record.get("status") == "terminal_abandon" or (
        isinstance(receipt, dict)
        and receipt.get("schema") == "terminal-abandon.v1"
        and receipt.get("disposition") == "ABANDON"
    )


def _records(
    tasks: Path, errors: list[str], turn_ids: set[str] | None,
) -> Iterator[tuple[Path, dict[str, Any]]]:
    if turn_ids is not None:
        # A skipped hot record still shadows its archived namesake, even if damaged or too old.
        def shadowed(path: Path) -> bool:
            return path.parent != tasks and (tasks / path.name).is_file()

        def damaged(path: Path, exc: OSError | ValueError) -> None:
            if not shadowed(path):
                errors.append(f"task record {path.name}: {type(exc).__name__}")

        for path, indexed in iter_indexed_task_records(
            tasks, include_archive=True, strict=False, inventory=TaskInventory(damaged),
            match_index=lambda row: row.task_id in turn_ids,
        ):
            if not shadowed(path):
                yield path, indexed
        return

    seen = set()
    for path in iter_task_records(tasks, include_archive=True):
        # Hot slots win even when malformed or excluded by the lookback filter.
        if path.name in seen:
            continue
        seen.add(path.name)
        try:
            record = read_task_record(path)
        except (OSError, ValueError) as exc:
            errors.append(f"task record {path.name}: {type(exc).__name__}")
            continue
        if record is not None:
            yield path, record


def load_records(
    tasks: Path, now: datetime, *, turn_ids: set[str] | None = None,
) -> tuple[list[stale.Candidate], list[str]]:
    records: list[stale.Candidate] = []
    errors: list[str] = []
    for path, record in _records(tasks, errors, turn_ids):
        try:
            status = record.get("status")
            if status is not None and not isinstance(status, str):
                raise ValueError("malformed status")
            if turn_ids is not None and (record.get("task_id") or path.stem) not in turn_ids:
                continue
            stat = path.stat()
        except (OSError, ValueError) as exc:
            errors.append(f"task record {path.name}: {type(exc).__name__}")
            continue
        age = stale._record_age_days(record, stat.st_mtime_ns, now)
        # Keep live claims of any age; they still suppress duplicate repair work.
        if not abandoned(record) and (status not in TERMINAL or 0 <= age < MAX_AGE_DAYS):
            records.append(stale.Candidate(path, stat.st_mtime_ns, kept_fields(record), age))
    return records, errors


class _MissingRemoteObject(Exception):
    """An advertised remote head needed for a task's ancestry check is absent locally."""


def _local_git(checkout: Path, args: list[str], *, stdin: str | None = None) -> str:
    """Raw stdout of a local evidence read; a partial clone must not fetch missing objects for it."""
    result = stale._git(["--no-lazy-fetch", *args], cwd=checkout, timeout=30, stdin=stdin)
    if result is None or result.returncode:
        raise RuntimeError("git evidence unavailable: " + args[0])
    return result.stdout


def git_value(checkout: Path, args: list[str], *, stdin: str | None = None) -> str:
    return _local_git(checkout, args, stdin=stdin).strip()


def local_objects(checkout: Path, shas: tuple[str, ...]) -> dict[str, bool]:
    """Whether this checkout holds each object id: cat-file answers "<id>" or "<id> missing" per line."""
    if not shas:
        return {}
    listing = _local_git(checkout, ["cat-file", "--batch-check=%(objectname)"], stdin="".join(f"{sha}\n" for sha in shas))
    lines = listing.split("\n")
    if len(lines) != len(shas) + 1 or lines[-1] != "":
        raise RuntimeError("git evidence unavailable: cat-file")
    held = {}
    for sha, line in zip(shas, lines, strict=False):
        if line not in (sha, f"{sha} missing"):
            raise RuntimeError("git evidence unavailable: cat-file")
        held[sha] = line == sha
    return held


def live_ref(cwd: Path, ref: str) -> str | None:
    """The object id a full refname names now, or None when the ref is absent.

    Unlike reachability reads, this does not peel to a commit, so a ref naming a missing object still answers.
    """
    result = stale._git(["--no-lazy-fetch", "rev-parse", "--verify", "--quiet", ref], cwd=cwd, timeout=30)
    if result is not None and result.returncode == 1 and not result.stdout:
        return None
    if result is None or result.returncode:
        raise RuntimeError("git evidence unavailable: rev-parse")
    return result.stdout.strip()


def related(candidate: stale.Candidate, pr: dict[str, Any]) -> bool:
    record = candidate.record
    return (
        record.get("worktree_branch") == pr["headRefName"]
        or record.get("review_branch") == pr["headRefName"]
        or record.get("pr") == pr["number"]
    )


def finished(candidate: stale.Candidate) -> datetime:
    return stale._parse_ts(candidate.record.get("finished_at")) or datetime.fromtimestamp(candidate.mtime_ns / 1e9, UTC)


def _fetch_remote_streams() -> list[dict[str, Any]]:
    payload = RemoteEpicClient().streams()
    streams = payload.get("streams")
    if not isinstance(streams, list):
        raise RemoteSupervisorError("Monitor API returned malformed streams list")
    return [entry for entry in streams if isinstance(entry, dict)]


_MAX_TURN_BUDGET_SECONDS = 365 * 24 * 3600.0


def _parse_bounded_seconds(value: object, *, allow_zero: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("runtime budget must be a finite number")
    try:
        seconds = float(value)
    except OverflowError as exc:
        raise ValueError("runtime budget overflows float") from exc
    if not math.isfinite(seconds) or (seconds < 0 if allow_zero else seconds <= 0) or seconds > _MAX_TURN_BUDGET_SECONDS:
        raise ValueError("runtime budget out of supported range")
    return seconds


def _turn_overdue_budget_seconds(record: Mapping[str, Any]) -> float | None:
    runtime_max = record.get("scope_runtime_max_s")
    if runtime_max is not None:
        base = _parse_bounded_seconds(runtime_max, allow_zero=False)
        stop_timeout = record.get("scope_stop_timeout_s")
        stop = 30.0 if stop_timeout is None else _parse_bounded_seconds(stop_timeout, allow_zero=True)
        total = base + stop
        if not math.isfinite(total) or total > _MAX_TURN_BUDGET_SECONDS:
            raise ValueError("runtime budget sum out of supported range")
        return total
    hard_timeout = record.get("hard_timeout")
    if hard_timeout is not None:
        base = _parse_bounded_seconds(hard_timeout, allow_zero=False)
        total = base + TURN_LEASE_OVERDUE_GRACE_SECONDS
        if not math.isfinite(total) or total > _MAX_TURN_BUDGET_SECONDS:
            raise ValueError("hard_timeout budget sum out of supported range")
        return total
    return None


def _record_turn_lease_digest(record: Mapping[str, Any]) -> str | None:
    """The digest of the lease envelope a turn record claimed (host_admission.TURN_LEASE_KEY), or None without one."""
    from lu_machinery.dispatcher.host_admission import TURN_LEASE_KEY

    envelope = record.get(TURN_LEASE_KEY)
    lease = envelope.get("lease") if isinstance(envelope, Mapping) else None
    if not isinstance(lease, Mapping):
        return None
    try:
        return envelope_digest(lease)
    except (KeyError, TypeError, ValueError):
        return None


def _held_turns(streams: list[dict[str, Any]]) -> Iterator[tuple[str, dict[str, Any], Any]]:
    for entry in streams:
        stream_id = entry.get("stream_id")
        lease = entry.get("lease")
        if not isinstance(stream_id, str) or not stream_id or not isinstance(lease, dict):
            continue
        state = lease.get("state")
        if not isinstance(state, str) or state == "released":
            continue
        holder = lease.get("holder")
        if not isinstance(holder, dict) or holder.get("harness") != TURN_HOLDER_HARNESS:
            continue
        yield stream_id, lease, holder.get("task_id")


def _held_turn_lease_rows(
    candidates: list[stale.Candidate],
    streams: list[dict[str, Any]],
    *,
    now: datetime,
    errors: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Surface held dispatch-turn leases whose turn record is terminal, overdue, or missing (DRIVERS-1122)."""
    by_task = {c.task_id: c for c in candidates}
    found: list[dict[str, Any]] = []
    for stream_id, lease, task_id in _held_turns(streams):
        state = lease["state"]
        # Monitor publishes the exact envelope only as its digest; the turn record keeps the envelope it claimed.
        digest = lease.get("lease_digest")
        lease_digest = digest if isinstance(digest, str) and digest else None
        run_nonce: str | None = None
        generation = lease.get("generation")
        expires_at = stale._parse_ts(lease.get("expires_at"))
        heartbeat_at = stale._parse_ts(lease.get("heartbeat_at"))
        lease_expired = state == "expired" or (expires_at is not None and expires_at <= now)
        candidate = by_task.get(task_id) if isinstance(task_id, str) and task_id else None

        reason: str | None = None
        since: datetime | None = None
        if candidate is not None:
            rec = candidate.record
            rec_digest = _record_turn_lease_digest(rec)
            if rec_digest is not None and lease_digest is not None and rec_digest != lease_digest:
                reason = "turn_record_superseded"
                since = expires_at or heartbeat_at
            else:
                if rec_digest is not None and rec_digest == lease_digest:
                    rec_nonce = rec.get("run_nonce")
                    run_nonce = rec_nonce if isinstance(rec_nonce, str) else None
                status = rec.get("status")
                if isinstance(status, str) and status in TERMINAL:
                    settled = finished(candidate)
                    if lease_expired or (now - settled).total_seconds() >= TURN_LEASE_SETTLE_GRACE_SECONDS:
                        reason = f"terminal_turn:{status}"
                        since = settled
                else:
                    started = stale._parse_ts(rec.get("started_at"))
                    budget: float | None = None
                    try:
                        budget = _turn_overdue_budget_seconds(rec)
                    except ValueError as exc:
                        if errors is not None:
                            errors.append(f"{candidate.task_id}: malformed turn runtime budget ({exc})")
                    record_overdue = (
                        started is not None
                        and budget is not None
                        and (now - started).total_seconds() >= budget
                    )
                    if lease_expired or record_overdue:
                        reason = "overdue_turn_lease_expired" if lease_expired else "overdue_turn_record"
                        if lease_expired and expires_at is not None:
                            since = expires_at
                        elif started is not None and budget is not None:
                            try:
                                since = started + timedelta(seconds=budget)
                            except (OverflowError, ValueError):
                                since = heartbeat_at
                                if errors is not None:
                                    errors.append(f"{candidate.task_id}: turn overdue timestamp overflow")
                        else:
                            since = heartbeat_at
        elif lease_expired:
            reason = "missing_turn_record_expired"
            since = expires_at or heartbeat_at
        elif heartbeat_at is not None and (now - heartbeat_at).total_seconds() >= TURN_LEASE_RECORDLESS_GRACE_SECONDS:
            reason = "missing_turn_record"
            since = heartbeat_at

        if reason is None:
            continue
        found.append(
            {
                "task_id": task_id if isinstance(task_id, str) and task_id else "unknown",
                "lane": "claude-cto",
                "repository": "monitor",
                "kind": "held_turn_lease",
                "commit": None,
                "pr": None,
                "stream_id": stream_id,
                "lease_digest": lease_digest,
                "generation": generation if isinstance(generation, int) and not isinstance(generation, bool) else None,
                "run_nonce": run_nonce if isinstance(run_nonce, str) else None,
                "lease_state": state,
                "reason": reason,
                "recovery": _TURN_LEASE_RECOVERY_ADVICE,
                "since": since.isoformat() if since else None,
                "age_hours": round((now - since).total_seconds() / 3600, 2) if since else None,
            }
        )
    return found


def _rate_limit_backoff_until(reset_at: object, *, now: datetime) -> int:
    """Compute a bounded UTC epoch backoff deadline from a GitHub rate-limit ``reset_at``."""
    now_ts = int(now.timestamp())
    if type(reset_at) is int and reset_at > now_ts:
        return min(reset_at, now_ts + RATE_LIMIT_MAX_BACKOFF_SECONDS)
    return now_ts + RATE_LIMIT_DEFAULT_BACKOFF_SECONDS


def _extract_rate_limit(exc: BaseException) -> tuple[str, int | None] | None:
    """Return ``(reason, reset_at)`` when ``exc`` reflects a GitHub rate-limit or pool-exhausted refusal."""
    if isinstance(exc, github_client.GitHubRateLimited):
        return (exc.reason or "github_rate_limited", exc.reset_at)
    refusal = github_client.refusal_of(exc)
    if refusal is not None:
        return (refusal.reason or "github_rate_limited", refusal.reset_at)
    cause = exc.__cause__
    if isinstance(cause, github_client.GitHubRateLimited):
        return (cause.reason or "github_rate_limited", cause.reset_at)
    if isinstance(exc, SweepError):
        lowered = str(exc).lower()
        if "pool_exhausted" in lowered:
            return ("pool_exhausted", None)
        if "github_rate_limited" in lowered or "rate limit" in lowered:
            return ("github_rate_limited", None)
    return None


def scan(
    tasks: Path,
    checkouts: Mapping[str, Path | None],
    *,
    repos: Mapping[str, FleetRepo],
    now: datetime,
    adapter_factory=GitHubAdapter,
    stream_fetcher=None,
) -> dict[str, Any]:
    """Use batched fresh remote refs, complete open PRs, and trusted exact-head verdicts."""
    candidates, errors = load_records(tasks, now)
    lanes = owner_lanes()
    rows: list[dict[str, Any]] = []
    unknown_tasks: set[str] = set()
    needs_git_evidence: set[str] = set()
    groups: dict[str, list[stale.Candidate]] = defaultdict(list)
    unbound: Counter[str] = Counter()
    for candidate in candidates:
        record = candidate.record
        try:
            slug = record_repository(record, repos)
        except RecordRepositoryRefusal as exc:
            if (
                record.get("status") in TERMINAL
                and record.get("mode") == "read-only"
                and not record.get("worktree_branch")
                and not record.get("worktree_path")
                and not stale.recorded_work_commits(record)
            ):
                # A settled read-only record that never had a worktree has no work to deliver and
                # yields no row of its own, so its unknown repository is a disposition, not an error.
                unbound[exc.code] += 1
            elif record.get("worktree_branch") or record.get("review_branch") or record.get("pr"):
                errors.append(f"{candidate.task_id}: {exc.code}")
            continue
        # The reused classifier expects its input's repository field to be the slug.
        record["repository"] = slug
        groups[slug].append(candidate)
    terminal_count = 0
    open_count = 0
    cached_login: str | None = None
    rate_limited_info: dict[str, Any] | None = None

    def record_rate_limit(reason: str, reset_at: int | None) -> dict[str, Any]:
        nonlocal rate_limited_info
        backoff_until = _rate_limit_backoff_until(reset_at, now=now)
        rate_limited_info = {
            "reason": reason,
            "reset_at": reset_at,
            "backoff_until": backoff_until,
        }
        return rate_limited_info

    def add(candidate, kind, commit, since, pr=None):
        rows.append(
            {
                "task_id": candidate.task_id if candidate else "unknown",
                "lane": owner(candidate.record, lanes) if candidate else "claude-cto",
                "repository": slug,
                "kind": kind,
                "commit": commit,
                "pr": pr,
                "since": since.isoformat() if since else None,
                "age_hours": round((now - since).total_seconds() / 3600, 2) if since else None,
            }
        )

    for stored_slug, checkout in checkouts.items():
        if rate_limited_info is not None:
            break
        group = groups[stored_slug]
        terminal = [c for c in group if c.record.get("status") in TERMINAL]
        live = [c for c in group if c.record.get("status") not in TERMINAL]
        terminal_count += len(terminal)
        if checkout is None:
            # A catalogued repository this host never checked out has no work to inspect here; the
            # gap is an error only when a task record belongs to that repository.
            if group:
                errors.append(f"{stored_slug}: missing_fleet_checkout")
            continue
        try:
            slug = resolve_active_fleet_repo(stored_slug, repos=repos).active_github
        except FleetRepoError:
            errors.append(f"{stored_slug}: repository_resolution_failed")
            continue
        facts = stale.collect_repo_facts(slug, checkout, stale.fleet_fetch_target(slug))
        if facts.error or facts.fetch_error:
            errors.append(f"{slug}: git repository evidence unavailable")
            continue
        adapter = adapter_factory(checkout)
        try:
            prs = adapter.list_open_prs(slug)
            if cached_login is None:
                cached_login = adapter.identity()
            login = cached_login
        except (SweepError, RuntimeError, OSError, ValueError) as exc:
            rl = _extract_rate_limit(exc)
            if rl is not None:
                record_rate_limit(*rl)
                errors.append(f"{slug}: GitHub rate limited ({rl[0]})")
                break
            errors.append(f"{slug}: GitHub evidence unavailable ({type(exc).__name__})")
            continue
        open_count += len(prs)
        by_branch = {pr["headRefName"]: pr for pr in prs}
        pending_prs = []
        # Cache reachability across reused worktrees and repeated task records.
        reachability: dict[tuple[str, tuple[str, ...]], str] = {}
        remote_heads = facts.remote_heads or {}
        # A merge-queue candidate is built from the base and the queued PR head, each listed on its own,
        # and is rarely fetched: it proves no extra publication, so it is no exclusion.
        published_tips = tuple(
            sorted({sha for name, sha in remote_heads.items() if not name.startswith(MERGE_QUEUE_PREFIX)})
        )
        held: dict[str, bool] = {}
        branches = facts.local_branches or {}

        def read_objects(shas: tuple[str, ...], *, checkout=checkout, held=held) -> None:
            held.update(local_objects(checkout, tuple(dict.fromkeys(sha for sha in shas if sha not in held))))

        def ahead(tip, exclusions, *, local_tip=False, reachability=reachability, checkout=checkout,
                  held=held, read_objects=read_objects):
            # ls-remote can name a head this checkout has not fetched yet (a merge-queue
            # candidate, a push from another clone); rev-list refuses an unknown ^object.
            # A local tip's presence is always established: the caller tells a broken ref by it.
            read_objects((*exclusions, tip) if local_tip else exclusions)
            if tip in exclusions:
                return ""
            key = (tip, exclusions)
            if key not in reachability:
                # A local ref snapshot can outlive a settled task's deleted branch or pruned tip.
                if local_tip and not held[tip]:
                    return ""
                known = tuple(sha for sha in exclusions if held[sha])
                commit = git_value(
                    checkout, ["rev-list", "--max-count=1", tip, "--stdin"],
                    stdin="".join(f"^{sha}\n" for sha in known),
                )
                # Reachable from a fetched head is proof; otherwise an unfetched head may still hold it.
                if commit and len(known) != len(exclusions):
                    raise _MissingRemoteObject
                reachability[key] = commit
            return reachability[key]

        for c in live:
            branch = stale._normalize_branch(c.record.get("worktree_branch"))
            tree = c.record.get("worktree_path")
            if not branch and not tree:
                continue  # Some live dispatches have no worktree at all.
            if isinstance(tree, str) and (Path(tree) / ".git").exists():
                continue
            local_tip, remote_tip = (branches.get(branch), remote_heads.get(branch)) if branch else (None, None)
            live_tips = tuple(sha for sha in (local_tip, remote_tip) if sha)
            try:
                read_objects(live_tips)
            except RuntimeError as exc:
                errors.append(f"{c.task_id}: {exc}")
                continue
            if not any(held[sha] for sha in live_tips):
                if remote_tip:
                    needs_git_evidence.add(c.task_id)
                else:
                    unknown_tasks.add(c.task_id)

        for c in terminal:
            branch = stale._normalize_branch(c.record.get("worktree_branch"))
            if not branch or c.record.get("review"):
                continue
            status = c.record.get("status")
            settled = status != "needs_finalize"
            removed = settled and c.record.get("worktree_disposition") == "removed"
            tree = c.record.get("worktree_path")
            worktree = Path(tree) if not removed and isinstance(tree, str) else None
            if worktree is not None and not (worktree / ".git").exists():
                worktree = None
            since = finished(c)
            try:
                unpushed = None
                if status in UNPUSHED_STATUSES:
                    # Each tip with the refs that named it, so a missing object can be told from a gone ref.
                    tips: dict[str, list[tuple[Path, str]]] = defaultdict(list)
                    if branch in branches:
                        tips[branches[branch]].append((checkout, f"refs/heads/{branch}"))
                    if worktree is not None:
                        tips[git_value(worktree, ["rev-parse", "--verify", "HEAD"])].append((worktree, "HEAD"))
                    # A renamed branch can retain the recorded work after its
                    # original checkout and branch name disappear.
                    recorded = set(stale.recorded_work_commits(c.record))
                    for name, sha in branches.items():
                        if sha in recorded:
                            tips[sha].append((checkout, f"refs/heads/{name}"))
                    broken = None
                    for tip, refs in tips.items():
                        unpushed = ahead(tip, published_tips, local_tip=True)
                        if unpushed:
                            add(c, "unpushed", unpushed, since)
                            break
                        # A ref that still names a missing object is repository damage, not a deleted branch.
                        if held.get(tip) is False and broken is None and any(live_ref(*r) == tip for r in refs):
                            broken = tip
                    if not unpushed and broken:
                        add(c, "broken_ref", broken, since)
                        continue
                if unpushed:
                    continue
                remote = remote_heads.get(branch)
                # Already landed branches are cleanup debt, not stalled work.
                if (
                    remote
                    and branch not in by_branch
                    and c.age_days * 86400 > GRACE_SECONDS
                ):
                    main = remote_heads.get("main")
                    if main is None:
                        raise RuntimeError("remote_main_unavailable")
                    if remote == main:
                        continue
                    read_objects((remote, main))
                    if not held[remote]:
                        raise _MissingRemoteObject
                    if settled and worktree is None and not held[main]:
                        continue
                    if ahead(remote, (main,)):
                        pending_prs.append((c, remote, since))
            except _MissingRemoteObject:
                # This task's ancestry is unresolved. Other tasks can still have complete evidence.
                needs_git_evidence.add(c.task_id)
            except RuntimeError as exc:
                errors.append(f"{c.task_id}: {exc}")

        if pending_prs:
            # Squash merges do not make the old branch head an ancestor of main.
            # Existing merged-PR indexing supplies the exact head identity instead.
            pager_rate_limit: list[tuple[str, int | None]] = []
            raw_pager = closed_pull_pager(slug)

            def _tracked_pager(
                page_slug: str,
                page_number: int,
                *,
                _pager=raw_pager,
                _captured=pager_rate_limit,
            ) -> list[dict[str, Any]]:
                try:
                    page_rows: list[dict[str, Any]] = _pager(page_slug, page_number)
                    return page_rows
                except (SweepError, RuntimeError, OSError, ValueError) as exc:
                    rl = _extract_rate_limit(exc)
                    if rl is not None:
                        _captured.append(rl)
                    raise

            merged = stale.build_pull_index(
                slug,
                oldest_start=min(c.task_start or since for c, _, since in pending_prs),
                pager=_tracked_pager,
                max_pages=stale.DEFAULT_MAX_PR_PAGES,
            )
            if pager_rate_limit:
                record_rate_limit(*pager_rate_limit[0])
                errors.append(f"{slug}: GitHub rate limited ({pager_rate_limit[0][0]})")
                break
            if merged.error or merged.covered_since is not None:
                errors.append(f"{slug}: merged PR evidence incomplete")
            else:
                for candidate, remote, since in pending_prs:
                    if remote not in merged.merged_by_sha:
                        add(candidate, "no_open_pr", remote, since)

        for pr in prs:
            if any(related(c, pr) for c in live):
                continue
            try:
                comments = adapter.comments(slug, pr["number"])
                verdict = lookup_verdict(comments, pr["headRefOid"], login)
                if verdict.state == "unknown":
                    add(None, "verdict_unknown", pr["headRefOid"], None, pr["number"])
                    rows[-1]["reason"] = verdict.reason
                    continue
                if verdict.state != "CHANGES_REQUESTED" or verdict.review_mode != "cross_family":
                    continue
                # lookup_verdict selects the standing trusted marker. Use its posting
                # time too, so a late publication gets the full repair grace period.
                posted = [
                    stale._parse_ts(cm.get("created_at") or cm.get("createdAt"))
                    for cm in comments
                    if (selected := lookup_verdict([cm], pr["headRefOid"], login)).state == "CHANGES_REQUESTED"
                    and selected.task == verdict.task
                    and selected.started == verdict.started
                ]
                matches = sorted(
                    (c for c in terminal if related(c, pr)),
                    key=lambda c: (
                        c.record.get("mode") == "read-only" or bool(c.record.get("review_branch")),
                        c.age_days,
                    ),
                )
                times = [t for t in [verdict.started, *posted] if t is not None]
                if matches:
                    times.append(finished(matches[0]))
                since = max(times)
                if (now - since).total_seconds() > GRACE_SECONDS:
                    add(matches[0] if matches else None, "changes_requested", pr["headRefOid"], since, pr["number"])
            except (SweepError, RuntimeError, OSError, ValueError) as exc:
                rl = _extract_rate_limit(exc)
                if rl is not None:
                    record_rate_limit(*rl)
                    errors.append(f"{slug} PR #{pr['number']}: GitHub rate limited ({rl[0]})")
                    break
                errors.append(f"{slug} PR #{pr['number']}: comments unavailable ({type(exc).__name__})")
        if rate_limited_info is not None:
            break
    if stream_fetcher is not None:
        try:
            streams = stream_fetcher()
        except RemoteUnreachableError as exc:
            errors.append(f"monitor: turn lease state unavailable ({exc.reason_code})")
        except (RemoteSupervisorError, RuntimeError, OSError, ValueError) as exc:
            errors.append(f"monitor: turn lease state unavailable ({type(exc).__name__})")
        else:
            rows.extend(_held_turn_lease_rows(candidates, streams, now=now, errors=errors))
    rows.sort(key=lambda row: (row["lane"], row["task_id"], row["kind"]))
    report: dict[str, Any] = {
        "rows": rows,
        "errors": errors,
        "unknown_tasks": sorted(unknown_tasks | needs_git_evidence),
        "needs_git_evidence": dict.fromkeys(sorted(needs_git_evidence), "missing_remote_object"),
        "terminal_records": terminal_count,
        "open_prs": open_count,
        "unbound_terminal_records": dict(sorted(unbound.items())),
    }
    if rate_limited_info is not None:
        report["rate_limited"] = rate_limited_info
    return report


def route(report: dict[str, Any], *, cycle: int, service: AuthorityService) -> list[str]:
    """Retry stable messages in a cycle; unresolved rows return in the next cycle.

    Ordinary stalled-work routing requires an error-free report. Verified ``held_turn_lease``
    rows still emit their deduplicated CTO alert when unrelated scan errors (such as a damaged
    task record or forge failure) occur, so the error that caused a turn to hold its lease never
    suppresses the recovery alert.
    """
    groups = defaultdict(list)
    turn_lease_rows: list[dict[str, Any]] = []
    for row in report["rows"]:
        stripped = {k: v for k, v in row.items() if k != "age_hours"}
        if row.get("kind") == "held_turn_lease":
            turn_lease_rows.append(stripped)
        else:
            groups[row["lane"]].append(stripped)
    incomplete = bool(report["errors"])
    if incomplete and not turn_lease_rows:
        raise ValueError("routing refused: incomplete report")
    messages = []
    if not incomplete:
        # A separate summary is still sent when unknown owners route to the CTO.
        packets = [(lane, "lane", rows) for lane, rows in sorted(groups.items())]
        if groups:
            packets.append(("claude-cto", "summary", [r for _, rs in sorted(groups.items()) for r in rs]))
        for lane, kind, rows in packets:
            rows = sorted(rows, key=lambda row: json.dumps(row, sort_keys=True))
            payload = json.dumps(rows, sort_keys=True, separators=(",", ":"))
            digest = hashlib.sha256(payload.encode()).hexdigest()
            key = f"stalled:{cycle}:{kind}:{lane}:{digest}"
            message = service.publish_message(
                sender="claude-cto",
                recipients=(lane,),
                kind="request",
                body=f"Stalled work {kind}. Return each row to its owning lane until landed or explicitly abandoned.\n{payload}",
                correlation_id=f"stalled:{cycle}",
                idempotency_key=key,
            )
            messages.append(message.message_id)
    for row in sorted(
        turn_lease_rows,
        key=lambda r: (
            str(r.get("stream_id")), str(r.get("lease_digest")), str(r.get("generation")), str(r.get("task_id"))
        ),
    ):
        # Only stable public lease fields: the key stays fixed for the lease, so the body must too. The row's
        # run_nonce comes from a matching turn record, which can appear or age out between cycles.
        identity = {
            "kind": "held_turn_lease",
            "stream_id": row.get("stream_id"),
            "lease_digest": row.get("lease_digest"),
            "generation": row.get("generation"),
            "task_id": row.get("task_id"),
        }
        payload = json.dumps(identity, sort_keys=True, separators=(",", ":"))
        stream_key = str(row.get("stream_id") or "unknown")
        lease_key = str(
            row.get("lease_digest") or row.get("task_id") or hashlib.sha256(payload.encode()).hexdigest()[:16]
        )
        gen_key = str(row["generation"]) if row.get("generation") is not None else "unknown"
        key = f"stalled:held-turn-lease:{stream_key}:{lease_key}:{gen_key}"
        message = service.publish_message(
            sender="claude-cto",
            recipients=("claude-cto",),
            kind="request",
            body=(
                f"Held dispatch-turn lease on {stream_key} (lease_digest={lease_key}, generation={gen_key}). "
                f"{_TURN_LEASE_RECOVERY_ADVICE}\n{payload}"
            ),
            correlation_id=f"held-turn-lease:{stream_key}:{lease_key}:{gen_key}",
            idempotency_key=key,
        )
        messages.append(message.message_id)
    return messages


def _run_held_turn_leases_only(args, *, now: datetime) -> dict[str, Any]:
    """Check and optionally route Monitor held dispatch-turn leases without making GitHub calls."""
    streams: list[dict[str, Any]] = []
    monitor_error = None
    try:
        streams = _fetch_remote_streams()
    except RemoteUnreachableError as exc:
        monitor_error = f"monitor: turn lease state unavailable ({exc.reason_code})"
    except (RemoteSupervisorError, RuntimeError, OSError, ValueError) as exc:
        monitor_error = f"monitor: turn lease state unavailable ({type(exc).__name__})"
    ids = {tid for _, _, tid in _held_turns(streams) if isinstance(tid, str) and tid}
    candidates, errors = load_records(args.tasks_dir, now, turn_ids=ids)
    if monitor_error:
        errors.append(monitor_error)
    rows = _held_turn_lease_rows(candidates, streams, now=now, errors=errors)
    rows.sort(key=lambda row: (row["lane"], row["task_id"], row["kind"]))
    report: dict[str, Any] = {
        "skipped": "github_rate_limited",
        "rows": rows,
        "errors": errors,
    }
    if args.route and rows:
        with AuthorityService(root=None) as service:
            report["messages"] = route(report, cycle=int(now.timestamp()) // args.cadence_seconds, service=service)
    return report


def run(args, *, now: datetime) -> dict[str, Any]:
    repos = load_fleet_repos()
    primary = state_root()
    checkouts: dict[str, Path | None] = {}
    for key, repo in repos.items():
        try:
            _, checkout = resolve_fleet_repo(key, primary_root=primary, repos=repos)
        except MissingFleetCheckout:
            checkout = None
        checkouts[repo.github] = checkout
    report = scan(
        args.tasks_dir,
        checkouts,
        repos=repos,
        now=now,
        stream_fetcher=_fetch_remote_streams,
    )
    has_held_turn_leases = any(row.get("kind") == "held_turn_lease" for row in report["rows"])
    if args.route and (not report["errors"] or has_held_turn_leases):
        with AuthorityService(root=None) as service:
            report["messages"] = route(report, cycle=int(now.timestamp()) // args.cadence_seconds, service=service)
    return report


def _empty_journal() -> dict[str, Any]:
    return {"errors": [], "errors_at": None, "rows": None, "unknown_tasks": []}


def _parse_stamp(value: object) -> datetime | None:
    if value is None:
        return None
    if type(value) is not str:
        raise ValueError("cadence checkpoint malformed")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("cadence checkpoint malformed") from exc
    if parsed.tzinfo is None:
        raise ValueError("cadence checkpoint malformed")
    return parsed


def _journal_from(value: object) -> dict[str, Any]:
    if value is None:
        return _empty_journal()
    if type(value) is not dict or any(key not in _empty_journal() for key in value):
        raise ValueError("cadence checkpoint malformed")
    errors = value.get("errors", [])
    if type(errors) is not list or any(type(item) is not str for item in errors) or errors != sorted(errors):
        raise ValueError("cadence checkpoint malformed")
    _parse_stamp(value.get("errors_at"))
    rows = value.get("rows")
    if rows is not None and type(rows) is not str:
        raise ValueError("cadence checkpoint malformed")
    unknown_tasks = value.get("unknown_tasks", [])
    if (type(unknown_tasks) is not list or any(type(task) is not str for task in unknown_tasks)
            or unknown_tasks != sorted(set(unknown_tasks))):
        raise ValueError("cadence checkpoint malformed")
    return {"errors": list(errors), "errors_at": value.get("errors_at"), "rows": rows, "unknown_tasks": unknown_tasks}


def _load_checkpoint(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"journal": _empty_journal()}
    last = json_depth.loads(path.read_text(), max_depth=512)
    if type(last) is not dict:
        raise ValueError("cadence checkpoint malformed")
    for key, value in last.items():
        if key == "journal":
            continue
        if key not in _CHECKPOINT_KEYS or type(value) is not int or value < 0:
            raise ValueError("cadence checkpoint malformed")
    last["journal"] = _journal_from(last.get("journal"))
    return last


def _write_checkpoint(path: Path, last: dict[str, Any]) -> None:
    temporary = path.with_suffix(".tmp")
    with temporary.open("w") as state:
        json.dump(last, state)
        state.flush()
        os.fsync(state.fileno())
    temporary.replace(path)


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _json_list(value: object) -> list[Any]:
    if isinstance(value, list):
        return value
    return []


def _row_digest(report: Mapping[str, Any]) -> str:
    rows = []
    for row in _json_list(report.get("rows")):
        if isinstance(row, dict):
            rows.append({key: value for key, value in row.items() if key != "age_hours"})
        else:
            rows.append(row)
    payload = json.dumps(rows, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def journal_lines(
    report: Mapping[str, Any], journal: Mapping[str, Any], now: datetime
) -> tuple[list[str], dict[str, Any]]:
    """Lines for one tick: new errors and unknown tasks, plus an hourly summary of persistent errors.

    A cadence skip and an unchanged clean report print nothing. Exit status stays with the report.
    """
    errors = _json_list(journal.get("errors"))
    state: dict[str, Any] = {
        "errors": errors,
        "errors_at": journal.get("errors_at"),
        "rows": journal.get("rows"),
        "unknown_tasks": journal.get("unknown_tasks", []),
    }
    if report.get("skipped") in {"cadence", "github_rate_limited"}:
        return [], state
    raw = report.get("errors")
    if isinstance(raw, list):
        current = sorted(
            _one_line(item if type(item) is str else f"stalled scan failed ({type(item).__name__})") for item in raw
        )
    elif raw:
        current = ["stalled scan failed (ValueError)"]
    else:
        current = []
    previous_unknown = set(_json_list(state["unknown_tasks"]))
    unknown = set(_json_list(report.get("unknown_tasks")))
    lines = [f"stalled-work: unknown: {_one_line(task)}: git evidence unavailable"
             for task in sorted(unknown - previous_unknown)]
    # An incomplete scan cannot establish that a previously unknown task has recovered.
    state["unknown_tasks"] = sorted(unknown | previous_unknown if current else unknown)
    if current:
        if current != errors:
            previous, seen = Counter(errors), Counter(current)
            for text, count in sorted(seen.items()):
                lines.extend(f"stalled-work: error: {text}" for _ in range(count - previous.get(text, 0)))
            for text, count in sorted(previous.items()):
                lines.extend(f"stalled-work: cleared: {text}" for _ in range(count - seen.get(text, 0)))
            errors = current
            state["errors"] = errors
            state["errors_at"] = now.isoformat()
        else:
            stamp = _parse_stamp(state["errors_at"])
            if stamp is None or now - stamp >= _SUMMARY:
                lines.append(f"stalled-work: summary: {len(current)} error(s): {'; '.join(current)}")
                state["errors_at"] = now.isoformat()
        return lines, state
    lines.extend(f"stalled-work: cleared: {text}" for text in errors)
    state["errors"] = []
    state["errors_at"] = None
    digest = _row_digest(report)
    count = len(_json_list(report.get("rows")))
    if digest != state["rows"] and (state["rows"] is not None or count):
        lines.append(f"stalled-work: rows={count}")
    state["rows"] = digest
    return lines, state


def _remember_failure(args, report: Mapping[str, Any], now: datetime) -> list[str]:
    """Record a scan failure the tick did not get to write. A malformed checkpoint is left untouched."""
    args.state_file.parent.mkdir(parents=True, exist_ok=True)
    with args.state_file.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        last = _load_checkpoint(args.state_file)
        lines, journal = journal_lines(report, last["journal"], now)
        last["journal"] = journal
        _write_checkpoint(args.state_file, last)
        return lines


def tick(args, *, now: datetime) -> dict[str, Any]:
    """Serialize keeper invocations and checkpoint only a complete successful cycle.

    Errors leave the cycle open so the next minute retries the scan. The journal in the same
    file remembers which of those errors were already printed.
    """
    args.journal_lines = []
    args.state_file.parent.mkdir(parents=True, exist_ok=True)
    with args.state_file.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        last = _load_checkpoint(args.state_file)
        cycle = int(now.timestamp()) // args.cadence_seconds
        mode = "route" if args.route else "report"
        if last.get(mode) == cycle:
            return {"skipped": "cadence", "cycle": cycle}
        backoff_until = last.get("github_backoff_until")
        if backoff_until is not None:
            if int(now.timestamp()) < backoff_until:
                # Skip all GitHub probes during cooldown, but keep Monitor held-lease detection and routing active.
                if getattr(args, "tasks_dir", None) is not None:
                    lease_report = _run_held_turn_leases_only(args, now=now)
                    lease_report["backoff_until"] = backoff_until
                    if lease_report["errors"]:
                        args.journal_lines = [f"stalled-work: error: {_one_line(err)}" for err in lease_report["errors"]]
                    return lease_report
                return {"skipped": "github_rate_limited", "backoff_until": backoff_until}
            last.pop("github_backoff_until", None)
        try:
            report = run(args, now=now)
        except github_client.GitHubRateLimited as exc:
            reason = exc.reason or "github_rate_limited"
            report = {
                "errors": [f"stalled scan rate limited ({reason})"],
                "rate_limited": {
                    "reason": reason,
                    "reset_at": exc.reset_at,
                    "backoff_until": _rate_limit_backoff_until(exc.reset_at, now=now),
                },
            }
        if type(report) is not dict:
            report = {"errors": ["stalled scan failed (ValueError)"]}
        lines, journal = journal_lines(report, last["journal"], now)
        last["journal"] = journal
        rate_limited = report.get("rate_limited")
        if isinstance(rate_limited, dict):
            backoff = rate_limited.get("backoff_until")
            last["github_backoff_until"] = (
                backoff
                if type(backoff) is int and backoff >= 0
                else _rate_limit_backoff_until(rate_limited.get("reset_at"), now=now)
            )
        elif not report.get("errors"):
            last.pop("github_backoff_until", None)
            last[mode] = cycle
        _write_checkpoint(args.state_file, last)
        args.journal_lines = lines
        return report


def _stdout_priority(line: str) -> int:
    """sd-daemon priority for one keeper line.

    Cleared errors, unknown tasks, and row-count notes are info. Error lines, hourly summaries,
    and any unrecognised line are errors, so a new message cannot be stored at
    info and disappear from a priority count.
    """
    if line.startswith(("stalled-work: cleared:", "stalled-work: rows=", "stalled-work: unknown:")):
        return 6
    return 3


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Report committed dispatch work stalled before landing.\nUse for supervision, never for branch or task-record repair.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""Examples:
  .venv/bin/python -m {_MODULE} stalled
  .venv/bin/python -m {_MODULE} stalled --route
  .venv/bin/python -m {_MODULE} stalled --tick
Outputs: JSON on stdout. needs_git_evidence maps task IDs to reasons for missing local Git evidence.
--tick prints each task with missing Git evidence once per episode.
It prints each new or changed error at once, repeats a summary once an hour, and still exits 1 on errors.
It prints nothing on a cadence skip or an unchanged error-free report.
--tick prefixes each line with its sd-daemon priority: <3> for an error or summary, <6> for a
cleared line, an unknown task, or a row count. A continuation line is <7>, so one record is one journal entry.
Git reads remote heads without fetching scan refs or changing task records or dispatch branches.
Exit codes: 0 complete or cadence skip; 1 incomplete evidence; 2 invalid usage/config.
Related: #11212; docs/runbooks/stalled-work.md; stale_task_records.py
""",
    )
    parser.add_argument(
        "command", choices=["stalled"], help="Report stalled terminal dispatch work from the last 14 days"
    )
    parser.add_argument(
        "--tasks-dir",
        type=Path,
        help="Task store, default shared batch_state/tasks; example: ./fixture-tasks",
    )
    parser.add_argument(
        "--route", action="store_true", help="Enqueue lane requests and a CTO summary, default report-only"
    )
    parser.add_argument(
        "--tick",
        action="store_true",
        help="Keeper entry point; obey cadence and LU_STALLED_WORK_ROUTE_ENABLED, default off",
    )
    parser.add_argument(
        "--cadence-minutes",
        type=int,
        default=os.environ.get("LU_STALLED_WORK_CADENCE_MINUTES", "30"),
        help="Tick cadence in minutes, default 30 or LU_STALLED_WORK_CADENCE_MINUTES; example: 60",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        help="Tick checkpoint, default shared batch_state/stalled-work/cadence.json; example: ./cadence.json",
    )
    args = parser.parse_args(argv)
    try:
        args.tasks_dir = args.tasks_dir or default_tasks_dir()
        args.state_file = args.state_file or default_tasks_dir().parent / "stalled-work" / "cadence.json"
    except MachineryConfigError as exc:
        parser.error(str(exc))
    if args.cadence_minutes <= 0:
        parser.error("cadence must be positive")
    enabled = os.environ.get("LU_STALLED_WORK_ROUTE_ENABLED", "0")
    if enabled not in {"0", "1"}:
        parser.error("LU_STALLED_WORK_ROUTE_ENABLED must be 0 or 1")
    args.route = args.route or (args.tick and enabled == "1")
    args.cadence_seconds = args.cadence_minutes * 60
    now = datetime.now(UTC)
    try:
        report = tick(args, now=now) if args.tick else run(args, now=now)
    except (OSError, RuntimeError, ValueError) as exc:
        report = {"errors": [f"stalled scan failed ({type(exc).__name__})"]}
        if args.tick:
            try:
                args.journal_lines = _remember_failure(args, report, now)
            except (OSError, RuntimeError, ValueError):
                args.journal_lines = [f"stalled-work: error: {report['errors'][0]}"]
    if args.tick:
        for line in args.journal_lines:
            print(prefix_lines(line, _stdout_priority(line)))
    else:
        print(json.dumps(report, indent=2, sort_keys=True))
    return 1 if report.get("errors") else 0


if __name__ == "__main__":
    raise SystemExit(main())

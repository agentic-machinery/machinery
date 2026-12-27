"""Lane health tracker -- checks recent task outcomes to detect and demote unhealthy lanes.

Part of the routing-budget guard (epic #4707).

Coding health tracks consecutive spawn failures. Within the same scan window,
formal-review health tracks consecutive failed or crashed receipt-gated reviews
regardless of duration. Two failures by default make a lane unavailable for
reviewer selection. A done review, including a successful contract canary run,
clears the streak. Pre-launch refusals, Ukrainian verdicts, timeouts,
cancellations, and non-review tasks leave the streak unchanged. Each Claude
account and AGY Gemini pool keeps its own formal-review streak. Claude API
credit exhaustion belongs to the key until positive recovery evidence arrives.
"""

import logging
import math
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from lu_machinery.agent_identity import normalize_seat, seat_read_aliases
from lu_machinery.agent_runtime.agy_accounts import AGY_ACCOUNT_POOLS, DEFAULT_AGY_ACCOUNT, agy_account_of_record
from lu_machinery.agent_runtime.attempt_boundary import CLAUDE_API_KEY_ACCOUNT_LABELS, DEFAULT_CLAUDE_ACCOUNT
from lu_machinery.api.lane_health_redaction import REDACTION_PLACEHOLDER_RE, redact_lane_health_diagnostics
from lu_machinery.common.task_store_paths import collector_task_batch, read_monitor_task
from lu_machinery.dispatcher import pool_selector, store
from lu_machinery.dispatcher.types import ClaudeProviderRefusal
from lu_machinery.fleet.claude_account_lane import account_from_record
from lu_machinery.orchestration.dispatch_admission import iter_terminal_status_records, subscription_meter
from lu_machinery.orchestration.task_record_store import ARCHIVE_DIR_NAME, iter_task_record_stats, locate_task_record
from lu_machinery.review.language_lane import is_ukrainian_review
from lu_machinery.review.model_catalog import resolve_catalog_model_id
from lu_machinery.secret_redactor import redact_text

logger = logging.getLogger("lane_health")

# Constants per specification
# Default window for scan is 120 minutes (M)
DEFAULT_WINDOW_MINUTES = 120
# Default consecutive failures before marking lane unhealthy is 2 (N)
DEFAULT_FAILURES_THRESHOLD = 2
# Spawn-phase failure duration threshold (seconds)
# We tune this to 120s because typical sandbox/startup/provider credential issues
# manifest immediately during startup (under 2 minutes), whereas longer durations
# indicate task-specific work (e.g. executing tests or building files) rather than
# lane-spawning failure.
DEFAULT_SPAWN_DURATION_THRESHOLD_S = 120
# Cap on the sanitized provider error excerpt carried in health records (#8514).
MAX_ERROR_EXCERPT_CHARS = 200

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def redact_lane_health_text(text: str) -> str:
    """Apply shared secrets, then lane-health-only diagnostic redaction (#9899).

    Only the served copy is rewritten; stored task records and other callers
    of the shared redactor retain their existing behavior.
    """
    return redact_lane_health_diagnostics(redact_text(text) or "")


def sanitize_error_excerpt(raw: Any) -> str | None:
    """Reduce a raw task stderr_excerpt to a single-line, ANSI-free excerpt.

    Task records persist provider CLI output verbatim, including terminal
    color escapes (e.g. opencode's red ``Error:`` banner). Health records ride
    the routing-budget JSON into capacity_pick notes, so they must be plain.
    Before serving, the excerpt passes through the repository redactors so
    host names, private paths, addresses and credential-bearing URLs never
    leave the local task record (#9899).
    """
    if not isinstance(raw, str):
        return None
    text = " ".join(_ANSI_ESCAPE_RE.sub("", raw).split())
    if not text:
        return None
    text = redact_lane_health_text(text)
    cutoff = MAX_ERROR_EXCERPT_CHARS
    for match in REDACTION_PLACEHOLDER_RE.finditer(text):
        if match.start() < cutoff < match.end():
            cutoff = match.start()
            break
    return text[:cutoff].rstrip()


def is_spawn_phase_failure(
    record: dict[str, Any], duration_threshold_s: int = DEFAULT_SPAWN_DURATION_THRESHOLD_S
) -> bool:
    """Determine if a task record represents a spawn-phase failure.

    A spawn-phase failure is defined as:
    - status is "failed", "error" or "crashed" and the worker did not hit the runaway guard
    - returncode is not None and not 0
    - duration_s is not None and less than the duration threshold
    """
    status = record.get("status")
    returncode = record.get("returncode")
    duration_s = record.get("duration_s")

    is_failed_status = status in ("failed", "error", "crashed") and record.get("kill_reason") != "worker_runaway"
    # ``needs_finalize`` and ``no_deliverable`` are completion-contract failures,
    # not provider spawn failures. Keep them out of lane availability scoring.
    # If returncode is None, the process is still running or hasn't updated its returncode yet.
    is_non_zero_rc = returncode is not None and returncode != 0
    is_short_duration = duration_s is not None and duration_s < duration_threshold_s

    return bool(is_failed_status and is_non_zero_rc and is_short_duration)


def normalize_agent_name(raw_agent: str | None) -> str | None:
    """Normalize agent name to match standard subscription/API lane names.

    Matches _agent_key from state_router.py. Permanent alias: grok-build → grok.
    """
    if not raw_agent:
        return None
    agent = str(raw_agent).lower().strip()
    # Permanent native-seat alias (see agent_identity.SEAT_ALIASES).
    if agent in {"grok", "grok-build"} or agent.startswith("grok ") or agent.startswith("grok("):
        return "grok"
    canonical = normalize_seat(agent)
    for name in ("claude", "codex", "gemini", "grok", "cursor", "kimi", "deepseek"):
        if canonical == name or agent in seat_read_aliases(name):
            return name
        if agent == name or agent.startswith(f"{name} ") or agent.startswith(f"{name}("):
            return name
    return canonical or agent


# ``basis`` values of a published lane-health record (#9740 A1).
BASIS_RECENT_TASKS = "recent_tasks"
BASIS_SCAN_OBSERVED_IDLE = "scan_observed_idle"
BASIS_SCAN_UNAVAILABLE = "scan_unavailable"
AGY_GEMINI_POOL = AGY_ACCOUNT_POOLS[DEFAULT_AGY_ACCOUNT]
_CLAUDE_TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


@dataclass(frozen=True)
class LaneHealthScan:
    """Typed outcome of one task-record scan (#9740 A1).

    ``observed`` is True when the scan ran; ``records`` holds the lanes that
    ran tasks in the window (the :func:`compute_lane_health` dict contract).
    ``formal_review_pools`` holds model-specific signals when a pool had a
    qualifying outcome in the window.
    """

    observed: bool
    records: dict[str, dict[str, Any]] = field(default_factory=dict)
    window_minutes: int = DEFAULT_WINDOW_MINUTES
    error: str | None = None
    formal_review_pools: dict[str, dict[str, bool | int]] = field(default_factory=dict)

    def health_for(self, lane: str) -> dict[str, Any]:
        """Health record for ``lane`` with its ``basis``.

        A lane with recent tasks keeps its computed record. After a successful
        scan, a lane with no tasks in the window is observed healthy (nothing
        failed). A scan error or missing directory is unknown: ``healthy`` and
        the failure counts are null, never filled in as healthy. Every served
        free-text field passes through the repository redactors (#9899).
        """
        record = self.records.get(lane)
        if record is not None:
            served = {**record, "basis": BASIS_RECENT_TASKS}
            if isinstance(served.get("last_error"), str):
                served["last_error"] = sanitize_error_excerpt(served["last_error"])
            return served
        if self.observed:
            return {
                "healthy": True,
                "consecutive_failures": 0,
                "span_minutes": 0,
                "last_error": None,
                "basis": BASIS_SCAN_OBSERVED_IDLE,
                "window_minutes": self.window_minutes,
            }
        return {
            "healthy": None,
            "consecutive_failures": None,
            "span_minutes": None,
            "last_error": None,
            "basis": BASIS_SCAN_UNAVAILABLE,
            "error": redact_lane_health_text(self.error) if self.error else None,
        }


def _claude_pre_model_refusal(record: dict[str, Any]) -> bool:
    usage = record.get("usage")
    total_cost = usage.get("total_cost_usd") if isinstance(usage, dict) else None
    return (
        record.get("provider_terminal_error_code") in tuple(ClaudeProviderRefusal)
        and normalize_agent_name(record.get("agent")) == "claude"
        and record.get("resolved_model_known") is False
        and record.get("resolved_model") in (None, "unknown")
        and isinstance(usage, dict)
        and usage.get("modelUsage", {}) == {}
        and (total_cost is None or (type(total_cost) in (int, float) and total_cost == 0))
        and all(type(usage.get(key)) is int and usage[key] == 0 for key in _CLAUDE_TOKEN_FIELDS)
    )


def _credit_failure(record: dict[str, Any], path: Path) -> bool:
    if (record.get("agent") != "claude" or record.get("claude_account") not in CLAUDE_API_KEY_ACCOUNT_LABELS
            or record.get("never_started_reason") or record.get("status") not in ("failed", "rate_limited")):
        return False
    if any(pool_selector.pool_exhausted(value) for key in ("error", "provider_terminal_error", "stderr_excerpt")
           if isinstance(value := record.get(key), str)):
        return True
    # Archiving moves the record but leaves its provider log in place. A new
    # hot record for the same ID takes precedence over the archived one.
    root = store.tasks_dir()
    if path.stem != record.get("task_id") or path.parent not in (root, root / ARCHIVE_DIR_NAME):
        return False
    return locate_task_record(root, path.stem) == path and pool_selector._provider_exhausted(record)


def exhausted_claude_accounts(root: Path, now: datetime) -> set[str]:
    """Keep billing evidence beyond the spawn window using the existing terminal index."""
    failed: dict[str, datetime] = {}
    statuses = frozenset({"failed", "rate_limited"})
    batch = collector_task_batch(root)
    failures = batch.matching(statuses, archive=True) if batch is not None else iter_terminal_status_records(
        root, statuses=statuses, include_archive=True,
        match_metadata=lambda _, agent, provider, label, *_rest: agent == "claude" and label in CLAUDE_API_KEY_ACCOUNT_LABELS,
    )
    for path, record in failures:
        at = pool_selector.timestamp(record.get("finished_at") or record.get("started_at"))
        if at and at <= now and _credit_failure(record, path):
            label = record["claude_account"]
            failed[label] = max(failed.get(label, at), at)
    if not failed:
        return set()

    # An estimate of spend is not a balance reading. Only the matching pool's
    # confirmed positive reading can clear a refusal without a successful run.
    try:
        pools = pool_selector.read_policy().pools
    except (OSError, KeyError, TypeError, ValueError):
        pools = ()
    for pool in pools:
        if pool.kind == "api" and pool.agent == "claude" and pool.account is not None and pool.account in failed:
            at = pool_selector.timestamp(pool.last_operator_reading_at)
            if (pool.operator_reading_confirmed and (pool.last_operator_reading or 0) > 0 and at
                    and failed[pool.account] < at <= now):
                del failed[pool.account]

    for path, stat in iter_task_record_stats(root, include_archive=True):
        if not failed:
            break
        if stat and stat.st_mtime < min(failed.values()).timestamp():
            continue
        try:
            task = read_monitor_task(path, tasks_dir=root, retain=False)
        except (OSError, ValueError):
            continue
        if (not task or task.get("agent") != "claude" or task.get("status") != "done"
                or task.get("never_started_reason") or task.get("provider_terminal_failure")
                or type(task.get("returncode")) is not int or task["returncode"] != 0):
            continue
        label = task.get("claude_account")
        at = pool_selector.timestamp(task.get("finished_at") or task.get("started_at"))
        if isinstance(label, str) and label in failed and at and failed[label] < at <= now:
            del failed[label]
    return set(failed)


def _formal_review_streak(tasks: list[dict[str, Any]], *, agy_gemini_only: bool = False) -> int | None:
    """Consecutive failed formal reviews, newest first."""
    failures = 0
    for record in reversed(tasks):
        status = record.get("status")
        if (
            record.get("schema_version") != 2
            or record.get("require_review_verdict") is not True
            or record.get("never_started_reason")
            or is_ukrainian_review(record)
            or status not in ("done", "failed", "crashed")
            or (status == "failed" and _claude_pre_model_refusal(record))
        ):
            continue
        if agy_gemini_only:
            # Admission defaults ambiguous AGY models to the Gemini meter. A
            # health observation requires a positive catalog identity instead.
            model = record.get("model")
            model_id = resolve_catalog_model_id(model) if isinstance(model, str) else None
            if (
                not model_id
                or not model_id.startswith("gemini-")
                or subscription_meter("agy", model=model_id) != AGY_GEMINI_POOL
            ):
                continue
        if status == "done":
            return failures
        failures += 1
    return failures or None


def _formal_review_fields(failures: int, threshold: int) -> dict[str, bool | int]:
    return {
        "formal_review_healthy": failures < threshold,
        "formal_review_consecutive_failures": failures,
    }


def compute_lane_health(
    batch_state_dir: Path | str,
    now: datetime | None = None,
    window_minutes: int = DEFAULT_WINDOW_MINUTES,
    failures_threshold: int = DEFAULT_FAILURES_THRESHOLD,
    spawn_duration_threshold_s: int = DEFAULT_SPAWN_DURATION_THRESHOLD_S,
) -> dict[str, dict[str, Any]]:
    """Scan recent batch task records to compute health status per lane.

    Lanes without tasks in the window are absent. A scan error yields an empty
    result; :func:`scan_lane_health` tells the two apart.
    """
    return scan_lane_health(
        batch_state_dir,
        now=now,
        window_minutes=window_minutes,
        failures_threshold=failures_threshold,
        spawn_duration_threshold_s=spawn_duration_threshold_s,
    ).records


def scan_lane_health(
    batch_state_dir: Path | str,
    now: datetime | None = None,
    window_minutes: int = DEFAULT_WINDOW_MINUTES,
    failures_threshold: int = DEFAULT_FAILURES_THRESHOLD,
    spawn_duration_threshold_s: int = DEFAULT_SPAWN_DURATION_THRESHOLD_S,
) -> LaneHealthScan:
    """Scan recent batch task records; the typed outcome says whether the scan ran.

    Unreadable individual records are skipped (the scan still ran). A missing
    tasks directory or a directory scan error is ``observed=False``.

    A file whose fingerprint is unchanged is not read again. The window and
    the failure streak are computed from the current ``now`` on every scan.
    """
    if now is None:
        now = datetime.now(UTC)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=UTC)

    health_data: dict[str, dict[str, Any]] = {}
    formal_review_pools: dict[str, dict[str, bool | int]] = {}
    lane_tasks: dict[str, list[dict[str, Any]]] = {}

    tasks_path = Path(batch_state_dir)
    if not tasks_path.exists() or not tasks_path.is_dir():
        logger.debug("Tasks directory does not exist: %s", tasks_path)
        return LaneHealthScan(observed=False, window_minutes=window_minutes, error="tasks directory missing")

    # Bounded by mtime cutoff
    cutoff_dt = now - timedelta(minutes=window_minutes)
    # 5 min buffer to prevent clock skew/file write delays from dropping edge files
    cutoff_timestamp = now.timestamp() - (window_minutes * 60) - 300

    try:
        # The shared iterator omits unavailable directories. Probe readability
        # first so a failed scan cannot be reported as observed idle/healthy.
        batch = collector_task_batch(tasks_path)
        if batch is not None:
            for directory, listing in batch.directories().items():
                if directory in listing.failures:
                    raise OSError("task directory unreadable")
        else:
            for directory in (tasks_path, tasks_path / ARCHIVE_DIR_NAME):
                if directory == tasks_path or directory.exists():
                    with os.scandir(directory):
                        pass
        for exhausted_label in exhausted_claude_accounts(tasks_path, now):
            health_data[f"claude:{exhausted_label}"] = {"healthy": False, "reason": "credit_exhausted"}
        for entry, listed in iter_task_record_stats(tasks_path, include_archive=True):

            try:
                # Fast mtime check to prevent loading massive directories
                stat = listed or entry.stat()
                if stat.st_mtime < cutoff_timestamp:
                    continue

                record = read_monitor_task(entry, tasks_dir=tasks_path, retain=False)

                # A runaway command neither increments nor clears the spawn and account review streaks.
                if not isinstance(record, dict) or record.get("kill_reason") == "worker_runaway":
                    continue

                started_at_str = record.get("started_at")
                if not started_at_str:
                    continue

                # Standardize datetime parsing
                started_at_str = started_at_str.replace("Z", "+00:00")
                started_at_dt = datetime.fromisoformat(started_at_str)
                if started_at_dt.tzinfo is None:
                    started_at_dt = started_at_dt.replace(tzinfo=UTC)

                if started_at_dt < cutoff_dt:
                    continue

                agent = record.get("agent")
                if not agent:
                    continue

                agent_norm = normalize_agent_name(agent)
                if not agent_norm:
                    continue
                if _credit_failure(record, entry) or (
                    agent_norm == "claude" and record.get("refusal_reason") == "credit_exhausted"
                ):
                    continue

                # Save parsed datetime to avoid parsing it again during sorting
                record["_started_at_dt"] = started_at_dt
                lane_tasks.setdefault(agent_norm, []).append(record)

            except Exception as e:
                # Fail-open per file: log debug note, proceed
                logger.debug("Skipping invalid task record %s: %s", entry.name, e)

    except Exception as e:
        # The scan did not run: health is unknown, not healthy.
        logger.debug("Error scanning task records: %s", e)
        return LaneHealthScan(
            observed=False, window_minutes=window_minutes, error=f"task record scan failed: {type(e).__name__}"
        )

    # Compute health per lane
    for lane, tasks in lane_tasks.items():
        # Sort oldest to newest
        tasks.sort(key=lambda t: t["_started_at_dt"])

        consecutive_failures = 0
        streak_tasks = []

        # Count consecutive spawn failures walking backward from the newest task
        observed_outcome = False
        saw_spawn_task = False
        for record in reversed(tasks):
            # Claude formal reviews already have an account-local outcome below.
            # A short review failure must not also trip the shared spawn streak.
            if lane == "claude" and record.get("schema_version") == 2 and record.get("require_review_verdict") is True:
                continue
            saw_spawn_task = True
            # Active or incomplete records provide no settled lane outcome.
            duration = record.get("duration_s")
            if (
                record.get("status") not in (
                    "done", "complete", "failed", "error", "crashed", "timeout", "cancelled",
                    "rate_limited", "needs_finalize", "no_deliverable", "dry_run",
                )
                or type(record.get("returncode")) is not int
                or isinstance(duration, bool)
                or not isinstance(duration, (int, float))
                or not math.isfinite(duration)
                or duration < 0
            ):
                continue
            observed_outcome = True
            if is_spawn_phase_failure(record, spawn_duration_threshold_s):
                consecutive_failures += 1
                streak_tasks.append(record)
            else:
                # Preserve the existing settled-outcome streak rule.
                break

        # A review-only window is idle for coding, unlike an active, unsettled coding window.
        coding_health_observed = observed_outcome or not saw_spawn_task
        is_healthy = consecutive_failures < failures_threshold if coding_health_observed else None

        span_minutes = 0
        if not is_healthy and streak_tasks:
            # Time elapsed from the oldest failure in the consecutive streak to now
            oldest_streak_task = streak_tasks[-1]
            delta = now - oldest_streak_task["_started_at_dt"]
            span_minutes = max(1, round(delta.total_seconds() / 60))

        # Newest failure in the streak carries the provider error text so
        # routing surfaces (capacity_pick) can say WHY the lane is down (#8514).
        newest_failure = streak_tasks[0] if streak_tasks else {}
        last_error = sanitize_error_excerpt(
            newest_failure.get("error") if newest_failure.get("schema_version") == 2
            else newest_failure.get("stderr_excerpt")
        )

        if lane in {"agy", "claude"}:
            account_tasks: dict[str, list[dict[str, Any]]] = {}
            for record in tasks:
                if lane == "agy":
                    label = DEFAULT_AGY_ACCOUNT if record.get("agy_account") is None else agy_account_of_record(record)
                    pool = AGY_ACCOUNT_POOLS.get(label) if label is not None else None
                else:
                    label = account_from_record(record, agent=lane).label
                    pool = f"claude:{label}" if label is not None else None
                if pool is not None:
                    account_tasks.setdefault(pool, []).append(record)
            for pool, account_records in account_tasks.items():
                failures = _formal_review_streak(account_records, agy_gemini_only=lane == "agy")
                if failures is not None:
                    formal_review_pools[pool] = _formal_review_fields(failures, failures_threshold)

        formal_review = (
            formal_review_pools.get(f"claude:{DEFAULT_CLAUDE_ACCOUNT}", _formal_review_fields(0, failures_threshold))
            if lane == "claude"
            else _formal_review_fields(_formal_review_streak(tasks) or 0, failures_threshold)
        )

        health_data[lane] = {
            "healthy": is_healthy,
            "consecutive_failures": consecutive_failures if coding_health_observed else None,
            "span_minutes": span_minutes if coding_health_observed else None,
            "last_error": last_error,
            **formal_review,
        }

    return LaneHealthScan(
        observed=True, records=health_data, window_minutes=window_minutes, formal_review_pools=formal_review_pools,
    )

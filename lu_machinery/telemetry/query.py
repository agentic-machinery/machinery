"""Caller-scoped telemetry queries over the ``telemetry-event.v2`` log (TRACETEL-1128 plan Slice 4).

One reader for the Monitor routes under ``/api/telemetry/v1`` and for the agent CLI
(``.venv/bin/python -m lu_machinery.telemetry.query``). ``trace`` and ``work-item`` show a timeline by task,
ticket or PR, from dispatch through review, CI and merge; ``trace`` also groups the task's events, metrics, logs and
trace context by its ``task_id`` (``records``).
Other queries include ``errors`` (failures in a window), ``triggers`` (per reviewed head: an observed CI trigger, a clean exact run, or
missing coverage), ``tests`` (the exact failing tests of one CI attempt), ``deploy-check`` (the live service
revision and a regression check against a comparable baseline), ``capacity`` (recorded admission constraints
versus unknown) and ``stage-aggregate`` (where delivered runs spend their execution: queue, review, CI or authoring).

Caller scope is decided by the caller of this module, never by a request parameter: :data:`PUBLIC_CALLER` reads
only ``events/public/`` (re-classified against the fleet registry, so private, unclassified and legacy v1 records
never contribute) and :data:`TRUSTED_CALLER` also reads ``events/private/``. A lookup that matches nothing the
caller may see raises :class:`NotFound` whether the identifier is unknown or private, so a public answer never
depends on private data. Results carry typed codes and bounded fields only: no error text, stderr, paths or
parameterized test ids. ``None`` in a result means unknown, never zero.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cached_property
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.common.safe_open import safe_open_below
from lu_machinery.telemetry import emit, reader

QUERY_SCHEMA = "telemetry-query.v1"


@dataclass(frozen=True)
class Caller:
    """Which scopes a caller may read. Built only by trusted code (the route's transport check, or the CLI)."""

    name: str
    scopes: tuple[str, ...]


PUBLIC_CALLER = Caller("public", (emit.PUBLIC,))
TRUSTED_CALLER = Caller("trusted", emit.SCOPES)


@dataclass(frozen=True)
class QuerySettings:
    """Bounds of one query. Production uses the defaults; tests and operators pass their own."""

    default_window_hours: int = 24
    stage_window_hours: int = 7 * 24  # stage-aggregate's default window: the card's 7-day denominator (#1752)
    max_window_hours: int = 14 * 24
    max_items: int = 200  # timeline entries, failures and per-head rows returned
    deploy_min_samples: int = 5  # settlements each window needs before a regression verdict
    junit_max_files: int = 64
    junit_max_file_bytes: int = 8 * 1024 * 1024
    # The task-keyed stores a trace reads besides the v2 log (#1712): (record kind, source name, directory below the
    # batch state, file name pattern, bounded fields returned from the newest matching record).
    task_ledgers: tuple[tuple[str, str, tuple[str, ...], str, tuple[str, ...]], ...] = (
        ("events", "telemetry_v1", ("telemetry", "events"), r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.jsonl", ()),
        ("events", "primary_integrity", ("telemetry", "primary-integrity"), r"events\.jsonl", ()),
        ("metrics", "model_stats", ("model-stats",), r"rows\.jsonl",
         ("status", "started_at", "finished_at", "duration_s", "tokens", "usage_known")),
        ("metrics", "review_publications", ("model-stats",), r"publications\.jsonl", ()),
        ("metrics", "verdict_receipts", ("model-stats",), r"verdict-receipts\.jsonl", ()),
        ("metrics", "finding_outcomes", ("model-stats",), r"finding-outcomes\.jsonl", ()),
        ("metrics", "api_usage", ("api_usage",), r"usage_[A-Za-z0-9._-]+\.jsonl", ()),
    )
    task_log_dir: tuple[str, ...] = ("tasks", "logs")
    ledger_max_bytes: int = 256 * 1024 * 1024  # per file; a larger file makes its store unknown, never partly read


DEFAULT_SETTINGS = QuerySettings()


class NotFound(LookupError):
    """Nothing the caller may see matches: an unknown, private or unclassified identifier look the same."""


class QueryError(ValueError):
    """The query's own arguments are malformed (independent of any stored data)."""


class Unavailable(RuntimeError):
    """A scope the caller may read cannot be read safely (for example a symlinked telemetry directory)."""


_FAILED_CI = frozenset({"failure", "timed_out", "startup_failure", "cancelled", "action_required", "stale"})
_PIPELINE = ("admission", "run", "review", "ci", "merge_group", "landing")
_REPO_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
# A served test id: a repository-relative ``*.py`` path of plain segments, then ``::``-separated identifiers.
_TEST_FILE = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*[A-Za-z0-9_][A-Za-z0-9_.-]*\.py")
_TEST_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_MAX_TEST_ID = 300


def _now() -> datetime:
    return emit._utcnow()


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds")


def _parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)


def _event_timestamp(event: Mapping[str, Any]) -> str:
    emitted_at: str = event["ts"]
    if event["event_type"] == emit.SETTLEMENT_EVENT:
        finished_at: str | None = event.get("finished_at")
        return finished_at or emitted_at
    return emitted_at


def _event_time(event: Mapping[str, Any]) -> datetime:
    return _parse_ts(_event_timestamp(event))


class _Read:
    """The validated events one caller may see, loaded after argument validation."""

    def __init__(self, batch_state: Path, caller: Caller, *, repos: Mapping[str, Any] | None,
                 limits: emit.EventLogLimits | None, today: datetime | None, host_id: str | None = None) -> None:
        if host_id is not None and not emit.valid_event_host_id(host_id):
            raise QueryError("host_id must be an opaque server ID or unknown")
        self.batch_state = batch_state
        self.caller = caller
        self.host_id = host_id
        self._source = (repos, limits, today)
        self.counters: dict[str, Any] = {}

    @cached_property
    def all_events(self) -> list[dict[str, Any]]:
        return self._load()

    @cached_property
    def events(self) -> list[dict[str, Any]]:
        return self.matching_host(self.all_events)

    def matching_host(self, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if self.host_id is None:
            return events
        return [event for event in events if reader.event_host_id(event) == self.host_id]

    @cached_property
    def stage_events(self) -> _StageEvents:
        return _StageEvents(self.all_events)

    def as_of(self, until: datetime) -> _Read:
        """Pin the read before deduplication, so an append cannot replace a row on a later page."""
        repos, limits, today = self._source
        snapshot = _Read(self.batch_state, self.caller, repos=repos, limits=limits, today=today, host_id=self.host_id)
        snapshot.all_events = snapshot._load(until=until)
        return snapshot

    def _load(self, *, until: datetime | None = None) -> list[dict[str, Any]]:
        repos, limits, today = self._source
        found: list[dict[str, Any]] = []
        for scope in self.caller.scopes:
            try:
                found.extend(reader.events(self.batch_state, scope, limits=limits, today=today, repos=repos,
                                            trusted=self.caller is TRUSTED_CALLER))
            except OSError as exc:
                raise Unavailable(f"telemetry scope {scope} is unreadable") from exc
            self.counters[scope] = reader.scope_counters(self.batch_state, scope)
        # A snapshot's visibility cutoff and log freshness use emission time.
        events = _dedupe(found if until is None else (event for event in found if _parse_ts(event["ts"]) <= until))
        events.sort(key=lambda event: _parse_ts(event["ts"]))
        return events

    def envelope(self, query: str, result: dict[str, Any], *, window: tuple[datetime, datetime] | None = None,
                 considered: int | None = None,
                 dataset_events: Sequence[Mapping[str, Any]] | None = None) -> dict[str, Any]:
        events = self.events
        events_last_ts = events[-1]["ts"] if events else None
        dataset_last_ts = (
            max(dataset_events, key=lambda event: _parse_ts(event["ts"]))["ts"]
            if dataset_events
            else None
        )
        dropped: dict[str, Any] = {}
        complete = True
        for scope, counters in self.counters.items():
            if counters is None:
                dropped[scope] = None
                complete = False
            else:
                # Counts are lifetime totals; ``last_loss_at`` dates the latest, so a window that starts after it
                # lost nothing even while the totals stay non-zero.
                lost = {reason: count for reason, count in counters["dropped"].items() if count}
                last_loss, since = counters.get("last_loss_at"), counters.get("counted_since")
                dropped[scope] = {"dropped": lost, "emit_errors": counters["emit_errors"], "last_loss_at": last_loss}
                before_window = window is not None and last_loss is not None and _parse_ts(last_loss) < window[0]
                # A window that starts before counting began may hold a drop the reserve refused to count.
                uncounted = window is not None and since is not None and _parse_ts(since) > window[0]
                complete = complete and (before_window or (not lost and not counters["emit_errors"] and not uncounted))
        return {
            "schema": QUERY_SCHEMA,
            "query": query,
            "caller_scope": self.caller.name,
            "host_id": self.host_id,
            "scopes": list(self.caller.scopes),
            "generated_at": _iso(_now()),
            "window": None if window is None else {"since": _iso(window[0]), "until": _iso(window[1])},
            "freshness": {"events_last_ts": events_last_ts, "dataset_last_ts": dataset_last_ts},
            "denominators": {"events_read": len(events), "events_considered": considered,
                             "log_loss": dropped, "log_complete": complete},
            "provenance": {"source": [f"{emit.EVENT_SCHEMA_V2}:{scope}" for scope in self.caller.scopes]},
            "result": result,
        }

    def in_window(self, window: tuple[datetime, datetime]) -> list[dict[str, Any]]:
        since, until = window
        return [event for event in self.events if since <= _event_time(event) <= until]


def event_counts_by_host(events: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    return dict(sorted(Counter(reader.event_host_id(event) for event in events).items()))


def _key(event: Mapping[str, Any]) -> tuple[Any, ...]:
    kind = event["event_type"]
    if kind == emit.SETTLEMENT_EVENT:
        return (kind, event["task_id"], event["run_nonce"])
    if kind == emit.REVIEW_EVENT:
        return (kind, event["task_id"], event["run_nonce"], event["reviewed_sha"], event["review_round"])
    if kind == emit.CI_EVENT:
        return (kind, tuple(sorted(_pr_keys(event))), _ci_head(event), event.get("run_id"), event.get("run_attempt"))
    if kind == emit.LANDING_EVENT:
        return (kind, event["repo"], event["pr"])
    return (kind, event["repo"], event.get("tested_sha") or _ci_head(event),
            event.get("run_id"), event.get("run_attempt"))


def _dedupe(events: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the latest event per identity, breaking equal finish times by emission time.

    An unbound CI or merge-group refresh cannot replace an exact record of the same attempt.
    """
    latest: dict[tuple[Any, ...], dict[str, Any]] = {}
    for event in sorted(events, key=lambda event: (_event_time(event), _parse_ts(event["ts"]))):
        key = _key(event)
        kept = latest.get(key)
        if (kept is not None and event["event_type"] in {emit.CI_EVENT, emit.MERGE_GROUP_EVENT}
                and _exact_attempt(kept) and not _exact_attempt(event)):
            continue
        latest[key] = event
    return list(latest.values())


def _stage(event: Mapping[str, Any]) -> str:
    kind = event["event_type"]
    if kind == emit.SETTLEMENT_EVENT:
        return "admission" if event.get("never_started_reason") or _reason_unknown(event) else "run"
    return {emit.REVIEW_EVENT: "review", emit.CI_EVENT: "ci", emit.MERGE_GROUP_EVENT: "merge_group",
            emit.LANDING_EVENT: "landing"}[kind]


def _reason_unknown(event: Mapping[str, Any]) -> bool:
    return "never_started_reason" in (event.get("invalid_fields") or ())


def _binding(event: Mapping[str, Any]) -> str | None:
    binding = event.get("binding", event.get("ci_binding"))
    return binding if isinstance(binding, str) else None


def _exact_attempt(event: Mapping[str, Any]) -> bool:
    # A PR association and evidence for the Actions attempt are independent.
    if "ci_binding" in event:
        attempt_binding = event["ci_binding"]
        return isinstance(attempt_binding, str) and attempt_binding == "exact"
    return _binding(event) in {"exact", "by_head_sha"}


_REVIEW_OUTCOMES = {"APPROVED": "approved", "CHANGES_REQUESTED": "changes_requested"}


def _outcome(event: Mapping[str, Any]) -> str:
    kind = event["event_type"]
    if kind == emit.SETTLEMENT_EVENT:
        status = event["status"]
        if status == "no_deliverable":
            cause = event.get("settle_cause")
            legacy_error = str(event.get("error") or "").partition(":")[0]
            if event.get("delegated_children") or "orchestrator_orphaned_children" in (cause, legacy_error):
                return "delegated"
            if not cause and not event.get("never_started_reason") and not event.get("timeout_code"):
                return "unknown"
        return "ok" if status == "done" else "failed"
    if kind == emit.REVIEW_EVENT:
        return _REVIEW_OUTCOMES.get(event["verdict"], "unrecorded")
    if kind == emit.LANDING_EVENT:
        return "ok"  # written only for a PR proven MERGED
    conclusion = event.get("conclusion")
    if conclusion == "pending":
        return "pending"
    if not _exact_attempt(event):
        return "unknown"
    if conclusion == "success":
        return "ok"
    return "failed" if conclusion in _FAILED_CI else "unknown"


def _failure_code(event: Mapping[str, Any]) -> str:
    if _reason_unknown(event):
        return "reason_unknown"
    code = (event.get("timeout_code") or event.get("never_started_reason") or event.get("settle_cause")
            or event.get("status") or event.get("conclusion"))
    return code if isinstance(code, str) else "failed"


def _pr_keys(event: Mapping[str, Any]) -> set[tuple[str, int]]:
    """Explicit associations, including the old integer PR, landing and merge-group receipt fields."""
    value, repo = event.get("pr"), event.get("repo")
    if not isinstance(repo, str):
        return set()
    refs = value if isinstance(value, list) else [value]
    keys = {(repo, ref) for ref in refs if type(ref) is int}
    keys.update((repo, number) for number in event.get("delivery_prs") or ())
    keys.update((repo, number) for number in event.get("opened_prs") or ())
    keys.update((repo, receipt["pr"]) for receipt in event.get("receipts") or ())
    return keys


def _ci_head(event: Mapping[str, Any]) -> str | None:
    head = event.get("head_sha") or event.get("pr_head_sha")
    return head if isinstance(head, str) else None


def _matches_task(event: Mapping[str, Any], task_id: str) -> bool:
    return task_id in (event.get("task_id"), event.get("requested_task_id"))


def _ticket(event: Mapping[str, Any]) -> str | None:
    ticket = emit.ticket_reference(event.get("ticket"))
    return ticket.lower() if ticket is not None and ticket != "none" else None


def _unknown_reason(event: Mapping[str, Any]) -> str | None:
    if _stage(event) in {"ci", "merge_group"}:
        binding = _binding(event)
        if binding not in {"exact", "by_head_sha"}:
            reason = event.get("binding_reason")
            if isinstance(reason, str):
                return reason
            if binding in {"stale_head", "ambiguous", "missing"}:
                return f"legacy_ci_binding_{binding}"
            return "ci_binding_reason_not_recorded"
        if event.get("conclusion") != "pending" and _outcome(event) == "unknown":
            if not _exact_attempt(event):
                return "ci_attempt_not_bound"
            return "ci_conclusion_unavailable"
    if event["event_type"] == emit.SETTLEMENT_EVENT and _outcome(event) == "unknown":
        return "settlement_cause_not_recorded"
    return None


_ENTRY_FIELDS = ("status", "never_started_reason", "agent", "model", "repo", "pr", "ticket", "pinned_head", "reviewed_sha",
                 "review_round", "verdict", "pr_head_sha", "tested_sha", "run_id", "run_attempt", "ci_binding",
                 "conclusion", "failed_jobs", "attribution", "blamed_pr", "receipt_state", "trace_id", "span_id",
                 "delivery_prs", "opened_prs", "pr_source", "review_author_span_id",
                 "head_sha", "merged_at", "timeline_state", "ci_state", "binding", "binding_reason",
                 "requested_task_id", "settle_cause", "codex_exec_rejection_reasons",
                 *dict.fromkeys((*emit.STAGE_TIMES, *emit.DISPATCH_START_TIMES)))
# A run's stages: each lasts from one stage time to the next (emit.STAGE_TIMES order).
RUN_STAGES = ("admission", "setup", "execution", "closeout")
_DISPATCH_START_STAGES = ("request_to_reserve", "reserve_to_start", "start_to_first_output")


def _stage_durations(
    event: Mapping[str, Any], fields: tuple[str, ...], stages: tuple[str, ...],
) -> dict[str, float | None]:
    """A missing endpoint or backwards clock step leaves the duration unknown."""
    times = [_parse_ts(value) if isinstance(value := event.get(name), str) else None for name in fields]
    seconds: dict[str, float | None] = {}
    for stage, start, end in zip(stages, times[:-1], times[1:], strict=True):
        span = None if start is None or end is None else (end - start).total_seconds()
        seconds[stage] = None if span is None or span < 0 else round(span, 3)
    return seconds


def _run_stages(event: Mapping[str, Any]) -> tuple[dict[str, float | None], str | None]:
    """Seconds per run stage. Name the slowest stage only when every stage is known."""
    seconds = _stage_durations(event, emit.STAGE_TIMES, RUN_STAGES)
    known = {stage: value for stage, value in seconds.items() if value is not None}
    slowest = max(known, key=lambda stage: known[stage]) if len(known) == len(RUN_STAGES) else None
    return seconds, slowest


def _entry(event: Mapping[str, Any]) -> dict[str, Any]:
    entry = {"ts": event.get("merged_at", _event_timestamp(event)), "stage": _stage(event),
             "event_type": event["event_type"], "outcome": _outcome(event), "visibility": event["visibility"],
             "host_id": reader.event_host_id(event)}
    if "task_id" in event:
        entry["task_id"] = event["task_id"]
        entry["run_nonce"] = event["run_nonce"]
    entry.update({name: event[name] for name in _ENTRY_FIELDS if event.get(name) is not None})
    if entry["outcome"] == "failed":
        entry["failure_code"] = _failure_code(event)
    if (reason := _unknown_reason(event)) is not None:
        entry["unknown_reason"] = reason
    if event["event_type"] == emit.SETTLEMENT_EVENT:
        if (diagnostic := emit.refusal_diagnostic(event)) is not None:
            entry.update({name: event[name] for name in emit.REFUSAL_FIELDS})
            entry["refusal_message"] = diagnostic.message
        if event.get("agent") == "claude":
            entry.update({name: event.get(name) for name in emit.CLAUDE_REQUEST_FIELDS})
            primary = [row for row in event.get("claude_model_usage") or () if row["main_thread"]]
            for name in ("canonical_model", "context_window_tokens"):
                reports = {row[name] for row in primary}
                entry[name] = reports.pop() if len(reports) == 1 else None
        entry["run_stages_s"], entry["slowest_run_stage"] = _run_stages(event)
        entry["dispatch_to_first_output_s"] = _stage_durations(
            event, emit.DISPATCH_START_TIMES, _DISPATCH_START_STAGES,
        )
    return entry


def _stage_summary(entries: Sequence[Mapping[str, Any]]) -> tuple[dict[str, str], str | None, list[str]]:
    latest: dict[str, str] = {}
    for entry in entries:  # oldest first: the last outcome of a stage stands
        latest[entry["stage"]] = entry["outcome"]
    failed = next((stage for stage in _PIPELINE if latest.get(stage) == "failed"), None)
    unknown = [stage for stage in _PIPELINE if latest.get(stage) == "unknown"]
    return {stage: latest[stage] for stage in _PIPELINE if stage in latest}, failed, unknown


def _task_id(value: object) -> str:
    if not isinstance(value, str) or not emit._TASK_ID.match(value):
        raise QueryError("task_id is malformed")
    return value


def _validate_offset(offset: int) -> None:
    if type(offset) is not int or offset < 0:
        raise QueryError("offset must be nonnegative")


def _caller_time(value: object, name: str) -> datetime:
    """A caller-supplied ISO 8601 time with an offset, in UTC; anything else (including an out-of-range value whose
    conversion overflows) is a QueryError."""
    if not isinstance(value, str):
        raise QueryError(f"{name} is not an ISO 8601 time")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise QueryError(f"{name} is not an ISO 8601 time") from exc
    if parsed.utcoffset() is None:
        raise QueryError(f"{name} needs a UTC offset")
    try:
        return parsed.astimezone(UTC)
    except OverflowError as exc:
        raise QueryError(f"{name} is out of range") from exc


def _window(since: str | None, hours: int | None, settings: QuerySettings, *,
            until: str | None = None) -> tuple[datetime, datetime]:
    if since is not None and hours is not None:
        raise QueryError("give since or hours, not both")
    now = _now()
    end = now if until is None else _caller_time(until, "until")
    if not now - timedelta(hours=settings.max_window_hours) <= end <= now:
        raise QueryError(f"until must be within the last {settings.max_window_hours} hours")
    if since is not None:
        start = _caller_time(since, "since")
    else:
        span = settings.default_window_hours if hours is None else hours
        if type(span) is not int or not 1 <= span <= settings.max_window_hours:
            raise QueryError(f"hours must be 1..{settings.max_window_hours}")
        start = end - timedelta(hours=span)
    if not end - timedelta(hours=settings.max_window_hours) <= start <= end:
        raise QueryError(f"since must be within the last {settings.max_window_hours} hours")
    return start, end


def _criterion_state(criterion: Mapping[str, Any], valid_evidence: object) -> str:
    if not criterion["applicable"]:
        return "not_applicable"
    if not isinstance(valid_evidence, Mapping):
        return "unknown"
    observed = valid_evidence.get(criterion["id"], [])
    if not isinstance(observed, list) or not all(isinstance(kind, str) for kind in observed):
        return "unknown"
    return "evidenced" if set(criterion["required_evidence"]).issubset(observed) else "pending"


def _acceptance_criteria(root: Path, repository: str, number: int) -> list[dict[str, str]] | None:
    from lu_machinery.orchestration import task_lifecycle

    path = task_lifecycle.issue_lifecycle_path(root, repository, number)
    try:
        if not path.is_file():
            return None
        ledger = task_lifecycle.load_lifecycle(path)
    except (OSError, ValueError, RecursionError):
        return None
    identity = ledger["identity"]
    if identity["repository"] != repository or identity["github_issue_number"] != number:
        return None
    receipts = ledger["observation_receipts"]
    projection = receipts[-1]["observation"].get("projection") if receipts else None
    evidence = projection.get("valid_evidence") if isinstance(projection, Mapping) else None
    return [{"id": criterion["id"], "due_state": criterion["due_state"], "state": _criterion_state(criterion, evidence)}
            for criterion in ledger["ac_snapshot"]["criteria"]]


def _task_events(events: Sequence[dict[str, Any]], task_id: str) -> list[dict[str, Any]]:
    own = [
        event for event in events
        if _matches_task(event, task_id)
        or (event.get("parent_task_id") == task_id and event["event_type"] != emit.SETTLEMENT_EVENT)
    ]
    if not own:
        raise NotFound(task_id)
    spans = {(event.get("trace_id"), event.get("span_id")) for event in own
             if event["event_type"] == emit.SETTLEMENT_EVENT and event.get("trace_id") and event.get("span_id")}
    named = {id(event) for event in own}  # an event naming the task and linked by span is still one event
    for event in events:
        kind = event["event_type"]
        if kind == emit.SETTLEMENT_EVENT or id(event) in named:
            continue
        if ((kind == emit.REVIEW_EVENT and (event.get("trace_id"), event.get("parent_span_id")) in spans)
                or (kind == emit.CI_EVENT and (event.get("trace_id"), event.get("span_id")) in spans)
                or any((link["trace_id"], link["span_id"]) in spans for link in event.get("span_links") or ())):
            own.append(event)
    return own


def _work_events(events: Sequence[dict[str, Any]], seed: Sequence[dict[str, Any]],
                 tickets: set[str], prs: set[tuple[str, int]]) -> list[dict[str, Any]]:
    # A ticket can establish its PRs. A candidate listing multiple PRs cannot make those PRs
    # part of the same work item. Likewise a repo+PR lookup does not expand to sibling PRs on its ticket.
    ticket_events = [event for event in events if _ticket(event) in tickets] if tickets else []
    for event in ticket_events:
        if event["event_type"] != emit.MERGE_GROUP_EVENT:
            prs.update(_pr_keys(event))
    selected = {id(event) for event in (*seed, *ticket_events)}
    if prs:
        selected.update(id(event) for event in events if _pr_keys(event) & prs)
    review_runs = {(event["task_id"], event["run_nonce"]) for event in events
                   if id(event) in selected and event["event_type"] == emit.REVIEW_EVENT}
    return [event for event in events if id(event) in selected
            or (event["event_type"] == emit.SETTLEMENT_EVENT
                and (event["task_id"], event["run_nonce"]) in review_runs)]


_MERGE_GROUP_UNATTRIBUTED = "merge_group_failure_not_attributed_to_selected_pr"


def _unattributed_merge_group_failure(event: Mapping[str, Any], outcome: str,
                                      prs: set[tuple[str, int]]) -> bool:
    return (outcome == "failed" and event["event_type"] == emit.MERGE_GROUP_EVENT
            and (event.get("repo"), event.get("blamed_pr")) not in prs)


def _linked_ticket(events: Sequence[Mapping[str, Any]]) -> str | None:
    linked = {_ticket(event) for event in events} - {None}
    return next(iter(linked)) if len(linked) == 1 else None


def _work_result(read: _Read, events: Sequence[dict[str, Any]], *, query: str, task_id: str | None,
                 ticket: str | None, prs: set[tuple[str, int]], state_root: Path | None,
                 offset: int, settings: QuerySettings) -> dict[str, Any]:
    review_runs = {(event["task_id"], event["run_nonce"]) for event in events
                   if event["event_type"] == emit.REVIEW_EVENT}
    if ticket is None:
        ticket = _linked_ticket(events)
    entries = sorted((_entry(event) for event in events), key=_event_time)
    for entry in entries:
        if _unattributed_merge_group_failure(entry, entry["outcome"], prs):
            entry["outcome"] = "unknown"
            entry["unknown_reason"] = _MERGE_GROUP_UNATTRIBUTED
            entry.pop("failure_code", None)
        if (entry["event_type"] == emit.SETTLEMENT_EVENT
                and (entry["task_id"], entry["run_nonce"]) in review_runs):
            entry["run_role"] = "review"
    stages, failed, unknown = _stage_summary(
        [entry for entry in entries if entry.get("run_role") != "review" or entry["task_id"] == task_id]
    )
    ticket_url = None
    criteria = None
    if ticket is not None and ticket != "none":
        repository, _, number = ticket.partition("#")
        ticket_url = f"https://github.com/{repository}/issues/{number}"
        if read.caller is TRUSTED_CALLER:
            criteria = _acceptance_criteria(state_root or read.batch_state.parent, repository, int(number))
    recorded = set(stages)
    unknown_reasons = {
        stage: "no_linked_event_in_retained_log" for stage in _PIPELINE if stage not in recorded
    }
    for entry in entries:
        stage = entry["stage"]
        if stage in unknown and entry.get("unknown_reason"):
            unknown_reasons[stage] = entry["unknown_reason"]
    if not prs:
        unknown_reasons["pr"] = "no_recorded_pr_link"
    if ticket is None:
        unknown_reasons["ticket"] = "no_recorded_ticket_link"
    end = max(0, len(entries) - offset)
    start = max(0, end - settings.max_items)
    page = entries[start:end]
    result = {"task_id": task_id, "stages": stages, "failed_stage": failed, "unknown_stages": unknown,
              "ticket": ticket, "ticket_url": ticket_url, "acceptance_criteria": criteria,
              "prs": [{"repo": repo, "number": number} for repo, number in sorted(prs)],
              "unknown_reasons": unknown_reasons,
              "timeline": page, "timeline_truncated": len(page) < len(entries), "timeline_total": len(entries),
              "next_offset": offset + len(page) if start else None,
              "runs": read.matching_host(_task_runs(read.stage_events, task_id))[-settings.max_items:]
              if task_id is not None else []}
    return read.envelope(query, result, considered=len(entries), dataset_events=events)


def trace(read: _Read, task_id: str, *, state_root: Path | None = None, offset: int = 0,
          settings: QuerySettings = DEFAULT_SETTINGS) -> dict[str, Any]:
    """A task and its work item's timeline. Links come from recorded identities, never task name similarity."""
    task_id = _task_id(task_id)
    _validate_offset(offset)
    own = _task_events(read.all_events, task_id)
    ordered = sorted(own, key=_event_time)
    ticket = next((event["ticket"] for event in reversed(ordered)
                   if _matches_task(event, task_id) and event.get("ticket") is not None), None)
    tickets = {ticket.lower()} if ticket is not None and ticket != "none" else set()
    prs = set().union(*(_pr_keys(event) for event in own if event["event_type"] != emit.MERGE_GROUP_EVENT))
    selected = read.matching_host(_work_events(read.all_events, own, tickets, prs))
    answer = _work_result(read, selected, query="trace", task_id=task_id, ticket=ticket, prs=prs,
                          state_root=state_root, offset=offset, settings=settings)
    answer["result"]["records"] = task_records(read, task_id, read.matching_host(own), selected, settings=settings)
    return answer


# --- One task's records of every kind (#1712) ----------------------------------------------------------------------
#
# Every record a dispatched task writes carries its ``task_id``: the v2 events, the legacy v1 events and the
# primary-integrity log as a field, the model-stats and usage ledgers as a field, the task's own logs in their file
# names (``<task_id>.stdout.log``, ``<task_id>.stderr.log``, ``<task_id>.<run_nonce>.sources.jsonl``), and its trace
# context on its events. ``records`` groups them by kind. A source is ``present`` (with a count), ``missing`` (no
# store, or no record of this task in it), ``unknown`` (unreadable, oversize, or lines naming the task that do not
# parse) or ``withheld`` (a public caller reads only the public v2 log). A kind is ``present`` when any source is,
# else ``unknown`` when any source is, else ``withheld`` or ``missing``: never an empty list.

RECORD_KINDS = ("events", "metrics", "logs", "traces")
_LOG_STREAMS = ("stdout", "stderr")
_WITHHELD = {"state": "withheld", "reason": "trusted_scope_only"}


def _open_store(batch_state: Path, parts: Sequence[str]) -> int:
    """A directory fd below ``batch_state``, opened one component at a time without following a link below it."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(batch_state, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)  # the caller chose the store root
    try:
        for part in parts:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def _bounded(value: object) -> bool:
    if value is None or isinstance(value, bool | int | float):
        return True
    if isinstance(value, str):
        return len(value) <= 64
    return isinstance(value, dict) and len(value) <= 8 and all(
        isinstance(key, str) and len(key) <= 64 and (item is None or type(item) is int) for key, item in value.items())


def _ledger(directory: int, names: Sequence[str], ids: Sequence[str], fields: Sequence[str],
            settings: QuerySettings) -> dict[str, Any]:
    """Count the records naming one of ``ids`` in the ``names`` files of one store (a cheap byte filter first)."""
    needles = [json.dumps(task_id).encode() for task_id in ids]
    count = unparsed = 0
    newest: Mapping[str, Any] | None = None
    for name in names:
        try:
            fd = safe_open_below(directory, name, os.O_RDONLY)
        except FileNotFoundError:
            continue  # removed by retention between the listing and the open
        except OSError:
            return {"state": "unknown", "reason": "store_unreadable"}
        with os.fdopen(fd, "rb") as stream:
            if os.fstat(stream.fileno()).st_size > settings.ledger_max_bytes:
                return {"state": "unknown", "reason": "store_oversize"}
            for line in stream:
                if not any(needle in line for needle in needles):
                    continue
                try:
                    record = json_depth.loads(line, max_depth=64)
                except (ValueError, RecursionError):
                    unparsed += 1
                    continue
                if isinstance(record, dict) and record.get("task_id") in ids:
                    count += 1
                    newest = record
    if count:
        found: dict[str, Any] = {"state": "present", "count": count}
        if fields and newest is not None:
            found["latest"] = {name: newest.get(name) for name in fields if _bounded(newest.get(name))}
        return found
    if unparsed:
        return {"state": "unknown", "reason": "unparsed_lines_name_the_task"}
    return {"state": "missing", "reason": "no_record_of_the_task"}


def _ledger_source(batch_state: Path, parts: Sequence[str], pattern: str, ids: Sequence[str], fields: Sequence[str],
                   settings: QuerySettings) -> dict[str, Any]:
    try:
        directory = _open_store(batch_state, parts)
    except FileNotFoundError:
        return {"state": "missing", "reason": "no_store"}
    except OSError:
        return {"state": "unknown", "reason": "store_unreadable"}
    try:
        names = sorted(name for name in os.listdir(directory) if re.fullmatch(pattern, name))
        return _ledger(directory, names, ids, fields, settings) if names else {
            "state": "missing", "reason": "no_store"}
    except OSError:
        return {"state": "unknown", "reason": "store_unreadable"}
    finally:
        os.close(directory)


def _log_sources(batch_state: Path, ids: Sequence[str], runs: Iterable[tuple[str, str]],
                 settings: QuerySettings) -> dict[str, dict[str, Any]]:
    """The task's own log files by stream: their count and total size, never their text or location."""
    names = {stream: [f"{task_id}.{stream}.log" for task_id in ids] for stream in _LOG_STREAMS}
    names.update({f"sources.{nonce}": [f"{task_id}.{nonce}.sources.jsonl"] for task_id, nonce in sorted(runs)})
    try:
        directory = _open_store(batch_state, settings.task_log_dir)
    except FileNotFoundError:
        return {"logs": {"state": "missing", "reason": "no_store"}}
    except OSError:
        return {"logs": {"state": "unknown", "reason": "store_unreadable"}}
    found: dict[str, dict[str, Any]] = {}
    try:
        for stream, files in names.items():
            sizes = []
            for name in files:
                try:
                    fd = safe_open_below(directory, name, os.O_RDONLY)
                except FileNotFoundError:
                    continue
                except OSError:
                    found[stream] = {"state": "unknown", "reason": "store_unreadable"}
                    break
                try:
                    sizes.append(os.fstat(fd).st_size)
                finally:
                    os.close(fd)
            else:
                if sizes:
                    found[stream] = {"state": "present", "count": len(sizes), "bytes": sum(sizes)}
                elif stream in _LOG_STREAMS:  # a run without a Sources relay writes no capture
                    found[stream] = {"state": "missing", "reason": "no_record_of_the_task"}
    finally:
        os.close(directory)
    return found


def _trace_source(own: Sequence[Mapping[str, Any]], ids: Sequence[str], settings: QuerySettings) -> dict[str, Any]:
    spans = [{"trace_id": event["trace_id"], "span_id": event.get("span_id"),
              "parent_span_id": event.get("parent_span_id"), "run_nonce": event.get("run_nonce")}
             for event in sorted(own, key=_event_time)
             if event["event_type"] in {emit.SETTLEMENT_EVENT, emit.REVIEW_EVENT} and event.get("task_id") in ids
             and isinstance(event.get("trace_id"), str)]
    if not spans:
        return {"state": "missing", "reason": "no_trace_context_recorded"}
    return {"state": "present", "count": len(spans), "trace_ids": sorted({span["trace_id"] for span in spans}),
            "spans": spans[-settings.max_items:]}


def _kind_state(sources: Mapping[str, Mapping[str, Any]]) -> str:
    states = {source["state"] for source in sources.values()}
    return next((state for state in ("present", "unknown", "withheld") if state in states), "missing")


def task_records(read: _Read, task_id: str, own: Sequence[Mapping[str, Any]], selected: Sequence[Mapping[str, Any]],
                 *, settings: QuerySettings = DEFAULT_SETTINGS) -> dict[str, Any]:
    """One task's events, metrics, logs and traces by kind; a public caller gets only the public v2 log.

    A refused dispatch looked up by the ID its caller requested is stored under the refusal's own ``task_id``, so
    every ``task_id`` the task's events name is searched."""
    mine = [event for event in own if _matches_task(event, task_id)]
    ids = sorted({task_id, *(event["task_id"] for event in mine if isinstance(event.get("task_id"), str))})
    by_type = Counter(event["event_type"] for event in mine)
    sources: dict[str, dict[str, dict[str, Any]]] = {kind: {} for kind in RECORD_KINDS}
    # A task found only through a child's parent link (it has not settled yet, or its settlement aged out) has no
    # event of its own: that is missing, never a present zero.
    sources["events"]["telemetry_v2"] = (
        {"state": "present", "count": len(mine), "by_type": dict(sorted(by_type.items()))} if mine
        else {"state": "missing", "reason": "no_record_of_the_task"}) | {"linked": len(selected) - len(mine)}
    sources["traces"]["trace_context"] = _trace_source(own, ids, settings)
    trusted = read.caller is TRUSTED_CALLER and read.host_id is None
    withheld = _WITHHELD if read.caller is PUBLIC_CALLER else {"state": "withheld", "reason": "server_scope_unavailable"}
    for kind, name, parts, pattern, fields in settings.task_ledgers:
        sources[kind][name] = (_ledger_source(read.batch_state, parts, pattern, ids, fields, settings)
                               if trusted else dict(withheld))
    runs = {(event["task_id"], event["run_nonce"]) for event in mine if event["event_type"] == emit.SETTLEMENT_EVENT}
    sources["logs"] = (_log_sources(read.batch_state, ids, runs, settings) if trusted
                       else {stream: dict(withheld) for stream in _LOG_STREAMS})
    return {kind: {"state": _kind_state(sources[kind]), "sources": sources[kind]} for kind in RECORD_KINDS}


def work_item(read: _Read, *, ticket: str | None = None, repo: str | None = None, pr: int | None = None,
              state_root: Path | None = None, offset: int = 0,
              settings: QuerySettings = DEFAULT_SETTINGS) -> dict[str, Any]:
    """A timeline selected by a qualified issue ticket or by a fleet repository key and PR number."""
    _validate_offset(offset)
    prs: set[tuple[str, int]] = set()
    tickets: set[str] = set()
    if ticket is not None:
        if repo is not None or pr is not None or emit.ticket_reference(ticket) in (None, "none"):
            raise QueryError("give a qualified ticket or repo and pr")
        tickets.add(ticket.lower())
    else:
        prs.add((_repo(repo), _pr(pr)))
    selected = read.matching_host(_work_events(read.all_events, (), tickets, prs))
    if not selected:
        raise NotFound("work item")
    return _work_result(read, selected, query="work-item", task_id=None, ticket=ticket, prs=prs,
                        state_root=state_root, offset=offset, settings=settings)


# --- Stage spans inside a run (#1752) ------------------------------------------------------------------------------
#
# A delivered run's execution (``running_at`` to ``provider_exited_at``) splits into time with its PR in the merge
# queue, time with a review of its PR outstanding, time with PR CI outstanding, and the remainder ("authoring / other
# execution": the author's own work, local checks and anything else). Raw spans are kept as observed; the additive
# split clips them to the execution interval and gives each instant to one stage in the order queue, review, CI, so
# concurrent spans are never counted twice. Every stage total is clipped; ``slowest_stage`` is the largest clipped
# total. Evidence that is missing, open-ended or conflicting makes that stage, every stage after it in that order and
# the remainder null: unknown, never zero. Zero needs proof: a complete timeline with no queue stay, no review, or
# equal endpoints.

SPAN_STAGES = ("queue", "review", "ci", "authoring_other")
_UNDELIVERED = frozenset({"legacy", "no_delivery"})
_SPAN_ORDER = SPAN_STAGES[:-1]
_REVIEW_MODE = "read-only"

Interval = tuple[datetime, datetime]


def _union(intervals: Iterable[Interval]) -> list[Interval]:
    merged: list[Interval] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _length(intervals: Iterable[Interval]) -> float:
    return sum((end - start).total_seconds() for start, end in intervals)


def _clip(interval: Interval, bound: Interval) -> Interval | None:
    start, end = max(interval[0], bound[0]), min(interval[1], bound[1])
    return (start, end) if start <= end else None


def _time(value: object) -> datetime | None:
    return _parse_ts(value) if isinstance(value, str) else None


def _span(stage: str, pr: int, head: str | None, number: int | None, start: datetime | None, end: datetime | None,
          reason: str | None) -> dict[str, Any]:
    seconds = None if start is None or end is None or end < start else round((end - start).total_seconds(), 3)
    return {"stage": stage, "pr": pr, "head_sha": head, "round_or_attempt": number,
            "start": None if start is None else _iso(start), "end": None if end is None else _iso(end),
            "seconds": seconds, "reason": reason}


def _review_of_run(event: Mapping[str, Any], run: Mapping[str, Any]) -> bool | None:
    if isinstance(span := event.get("review_author_span_id"), str):
        return span == run.get("span_id")
    if event.get("parent_task_id") == run["task_id"] and isinstance(nonce := event.get("parent_run_nonce"), str):
        return nonce == run.get("run_nonce")
    return None


def _run_spans(events: Sequence[Mapping[str, Any]], run: Mapping[str, Any], prs: set[int], runs_of_task: int,
               execution: Interval | None) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """The raw spans of one delivered run's PRs and, per stage, why its total is unknown (absent: known)."""
    repo, task_id = run.get("repo"), run["task_id"]
    spans: list[dict[str, Any]] = []
    unknown: dict[str, str] = {}
    landings = {event["pr"]: event for event in events
                if event["event_type"] == emit.LANDING_EVENT and event["repo"] == repo and event["pr"] in prs}
    verdicts = {(event["task_id"], event["run_nonce"], event["pr"]): event for event in events
                if event["event_type"] == emit.REVIEW_EVENT and event["repo"] == repo and event["pr"] in prs}
    reviewers = {(event["task_id"], event["run_nonce"], event["pr"]): event for event in events
                 if event["event_type"] == emit.SETTLEMENT_EVENT and event.get("repo") == repo
                 and event.get("pr") in prs and event.get("mode") == _REVIEW_MODE and event["task_id"] != task_id}
    other_authors = {pr for event in events if event["event_type"] == emit.SETTLEMENT_EVENT
                     and event.get("repo") == repo and event.get("mode") == "workspace-write"
                     and event["task_id"] != task_id
                     for field in ("opened_prs", "delivery_prs") for pr in event.get(field) or ()}
    heads: dict[int, set[str]] = {pr: set() for pr in prs}
    for key, review in sorted(reviewers.items(), key=lambda item: item[1]["ts"]):
        verdict = verdicts.get(key)
        start, end = _time(review.get("requested_at")), _time(review.get("finished_at"))
        matches = _review_of_run(review, run)
        verdict_matches = _review_of_run(verdict, run) if verdict is not None else None
        if matches is not None and verdict_matches is not None and matches != verdict_matches:
            unknown["review"] = "review_run_unattributed"
            continue
        matches = matches if matches is not None else verdict_matches
        if matches is False:
            continue
        reversed_times = start is not None and end is not None and end < start
        outside = execution is not None and not reversed_times and (
            (start is not None and start >= execution[1]) or (end is not None and end <= execution[0])
        )
        if matches is None and outside:
            continue
        if verdict is not None and not outside:
            heads[verdict["pr"]].add(verdict["reviewed_sha"])
        if matches is None and (runs_of_task > 1 or review["pr"] in other_authors):
            unknown["review"] = "review_run_unattributed"
            continue
        spans.append(_span("review", review["pr"], review.get("pinned_head"),
                           verdict["review_round"] if verdict else None, start, end,
                           verdict["verdict"] if verdict else "no_verdict"))
    for key, verdict in verdicts.items():
        if key in reviewers or verdict["task_id"] == task_id:
            continue
        # A verdict whose review run is unseen (its settlement event was never written or is not visible) keeps
        # review time unknown unless the evidence rules this run out: it names another run of this task, or it was
        # published (after the review ended) before this run began. Publication after the run says nothing about
        # when the review ran.
        matches = _review_of_run(verdict, run)
        if matches is False or (matches is None and execution is not None and _event_time(verdict) < execution[0]):
            continue
        heads[verdict["pr"]].add(verdict["reviewed_sha"])
        unknown.setdefault("review", "review_settlement_missing")
    for pr in sorted(prs):
        landing = landings.get(pr)
        if landing is None:
            unknown.setdefault("queue", "landing_missing")
            unknown.setdefault("ci", "landing_missing")
            continue
        heads[pr].add(landing["head_sha"])
        if landing["timeline_state"] != "recorded":
            unknown.setdefault("queue", f"timeline_{landing['timeline_state']}")
        elif landing.get("queue_stays") is None:
            unknown.setdefault("queue", "queue_stays_missing")  # recorded state without its list: never zero
        for stay in landing.get("queue_stays") or ():
            # The timeline names no head per stay; an open stay (no exit seen) has a null end.
            spans.append(_span("queue", pr, None, None, _time(stay["entered_at"]), _time(stay["left_at"]),
                               None if stay["left_at"] else "exit_missing"))
        if landing["ci_state"] != "recorded":
            unknown.setdefault("ci", f"ci_{landing['ci_state']}")
            continue
        attempts = landing.get("ci_attempts") or ()
        for attempt in attempts:
            spans.append(_span("ci", pr, attempt["head_sha"], attempt["run_attempt"], _time(attempt["started_at"]),
                               _time(attempt["completed_at"]), None))
        if heads[pr] - {attempt["head_sha"] for attempt in attempts}:
            unknown.setdefault("ci", "head_ci_missing")  # a reviewed or final head with no recorded CI attempt
    for span in spans:
        if span["seconds"] is None:
            unknown.setdefault(span["stage"], "endpoint_missing")
    return spans, unknown


def _split_with_overlap(execution: Interval, spans: Sequence[Mapping[str, Any]],
                        unknown: Mapping[str, str]) -> tuple[dict[str, float | None], float | None]:
    """Clipped, non-overlapping seconds per stage plus the concurrent overlap avoided across queue, review and CI."""
    seconds: dict[str, float | None] = dict.fromkeys(SPAN_STAGES)
    covered: list[Interval] = []
    raw_clipped_sum = 0.0
    for stage in _SPAN_ORDER:
        if stage in unknown:
            return seconds, None
        mine = [clipped for span in spans if span["stage"] == stage
                and (clipped := _clip((_parse_ts(span["start"]), _parse_ts(span["end"])), execution)) is not None]
        raw_clipped_sum += _length(_union(mine))
        before = _length(covered)
        covered = _union([*covered, *mine])
        seconds[stage] = round(_length(covered) - before, 3)
    covered_len = _length(covered)
    seconds["authoring_other"] = round(_length([execution]) - covered_len, 3)
    overlap_s = round(max(0.0, raw_clipped_sum - covered_len), 3)
    return seconds, overlap_s


def _split(execution: Interval, spans: Sequence[Mapping[str, Any]],
           unknown: Mapping[str, str]) -> dict[str, float | None]:
    """Clipped, non-overlapping seconds per stage; a stage after an unknown one (and the remainder) is null."""
    seconds, _ = _split_with_overlap(execution, spans, unknown)
    return seconds


def _outside_execution_s(run: Mapping[str, Any]) -> float | None:
    """Seconds in admission, setup and closeout (the run time outside ``execution``); None if any endpoint is missing."""
    run_stages, _ = _run_stages(run)
    parts = [run_stages[name] for name in ("admission", "setup", "closeout")]
    if any(value is None for value in parts):
        return None
    return round(sum(value for value in parts if value is not None), 3)


def _opened_landings(events: Sequence[Mapping[str, Any]]) -> dict[tuple[str, str], dict[int, datetime]]:
    """Join unique verified opener receipts to GitHub landing receipts by repository and PR number."""
    landed = {(event["repo"], event["pr"]): _parse_ts(event["merged_at"])
              for event in events if event["event_type"] == emit.LANDING_EVENT}
    openers: dict[tuple[str, int], list[tuple[str, str]]] = {}
    for event in events:
        if event["event_type"] == emit.SETTLEMENT_EVENT and event.get("mode") == "workspace-write":
            for pr in event.get("opened_prs") or ():
                key = (event.get("repo"), pr)
                if key in landed:
                    openers.setdefault(key, []).append((event["task_id"], event["run_nonce"]))
    by_run: dict[tuple[str, str], dict[int, datetime]] = {}
    for key, owners in openers.items():
        if len(owners) == 1:
            by_run.setdefault(owners[0], {})[key[1]] = landed[key]
    return by_run


class _StageEvents:
    """Index the visible events once for all stage windows on one read."""

    def __init__(self, events: Sequence[Mapping[str, Any]]) -> None:
        self.events = events
        self.opened_landings = _opened_landings(events)
        self.settlements: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
        self.pr_offsets: dict[tuple[str | None, int], list[int]] = defaultdict(list)
        for offset, event in enumerate(events):
            kind = event["event_type"]
            if kind == emit.SETTLEMENT_EVENT:
                task_id = event["task_id"]
                self.settlements[task_id].append(event)
                requested = event.get("requested_task_id")
                if requested is not None and requested != task_id:
                    self.settlements[requested].append(event)
                if event.get("mode") == "workspace-write":
                    prs = set(event.get("opened_prs") or ()) | set(event.get("delivery_prs") or ())
                elif event.get("mode") == _REVIEW_MODE and event.get("pr") is not None:
                    prs = {event["pr"]}
                else:
                    continue
            elif kind in {emit.LANDING_EVENT, emit.REVIEW_EVENT}:
                prs = {event["pr"]}
            else:
                continue
            for pr in prs:
                self.pr_offsets[event.get("repo"), pr].append(offset)

    def for_prs(self, repo: str | None, prs: set[int]) -> list[Mapping[str, Any]]:
        # A writer can appear under several PRs. Keep each event once, in source order,
        # so equal timestamps and repeated evidence resolve as in the original event stream.
        offsets = {offset for pr in prs for offset in self.pr_offsets.get((repo, pr), [])}
        return [self.events[offset] for offset in sorted(offsets)]


def _delivered_prs(run: Mapping[str, Any], opened_landings: set[int]) -> set[int]:
    return set(run.get("delivery_prs") or ()) | opened_landings


def run_split(events: Sequence[Mapping[str, Any]], run: Mapping[str, Any], runs_of_task: int,
              opened_landings: set[int]) -> dict[str, Any]:
    """One run's stage spans and additive split (``runs[]`` of ``trace``; ``split_state`` says why it may be
    incomplete: ``legacy`` (settled before delivery was recorded), ``no_delivery``, ``incomplete`` or
    ``complete``)."""
    start, end = _time(run.get("running_at")), _time(run.get("provider_exited_at"))
    execution = None if start is None or end is None or end < start else (start, end)
    prs = _delivered_prs(run, opened_landings)
    block: dict[str, Any] = {"run_nonce": run["run_nonce"], "settled_at": run["ts"], "host_id": reader.event_host_id(run),
                             "execution_s": None if execution is None else round(_length([execution]), 3),
                             "delivery_prs": sorted(prs) if prs else run.get("delivery_prs"), "spans": [],
                             "stage_seconds": dict.fromkeys(SPAN_STAGES), "overlap_s": None,
                             "outside_execution_s": _outside_execution_s(run), "slowest_stage": None,
                             "reconciliation_delta_s": None, "unknown_reasons": {}}
    if "delivery_prs" not in run and not prs:
        return {**block, "split_state": "legacy"}
    if "delivery_prs" in (run.get("invalid_fields") or ()):
        # A delivery the dispatcher recorded but the event could not carry: delivered, split unknown.
        return {**block, "split_state": "incomplete",
                "unknown_reasons": dict.fromkeys(SPAN_STAGES, "delivery_prs_invalid")}
    if not prs:
        return {**block, "split_state": "no_delivery"}
    spans, unknown = _run_spans(events, run, prs, runs_of_task, execution)
    if execution is None:
        unknown = {**dict.fromkeys(_SPAN_ORDER, "execution_unknown"), **unknown}
    block.update(spans=spans, unknown_reasons=dict(sorted(unknown.items())))
    if execution is None:
        return {**block, "split_state": "incomplete"}
    seconds, overlap_s = _split_with_overlap(execution, spans, unknown)
    block["stage_seconds"] = seconds
    if any(value is None for value in seconds.values()):
        return {**block, "split_state": "incomplete"}
    block["overlap_s"] = overlap_s
    block["slowest_stage"] = _slowest(seconds)
    block["reconciliation_delta_s"] = round(block["execution_s"] - sum(value or 0 for value in seconds.values()), 3)
    return {**block, "split_state": "complete"}


def _slowest(seconds: Mapping[str, float | None]) -> str:
    """The stage with the largest clipped total (ties: the earlier stage in SPAN_STAGES)."""
    return max(SPAN_STAGES, key=lambda stage: seconds[stage] or 0.0)


def _task_runs(index: _StageEvents, task_id: str, *,
               until: datetime | None = None) -> list[dict[str, Any]]:
    settled = index.settlements.get(task_id, [])
    splits = []
    for run in settled:
        if until is not None and _event_time(run) > until:
            continue
        opened = {pr for pr, merged_at in index.opened_landings.get((run["task_id"], run["run_nonce"]), {}).items()
                  if until is None or merged_at <= until}
        events = index.for_prs(run.get("repo"), _delivered_prs(run, opened))
        splits.append(run_split(events, run, len(settled), opened))
    return splits


def _percentile(values: Sequence[float], percent: int) -> float | None:
    """Nearest-rank percentile (integer ``percent``) of ``values``; None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, -(-percent * len(ordered) // 100) - 1)]


def stage_aggregate(read: _Read, *, since: str | None = None, hours: int | None = None, until: str | None = None,
                    settings: QuerySettings = DEFAULT_SETTINGS) -> dict[str, Any]:
    """Per-stage split over delivered tasks settled in a window (default ``settings.stage_window_hours``, ending at
    ``until`` or now).

    A task with a delivering run in the window counts once. A late landing enters the window once both
    the opener settlement and the merge have occurred. Its split still uses the opener's own execution.
    A task's split is known only when every delivering run is complete. p50 and p95 cover known tasks.
    The GitHub-backed landing count includes unmatched landings, whose task eligibility is unknown.
    """
    if since is None and hours is None:
        hours = settings.stage_window_hours
    window = _window(since, hours, settings, until=until)
    since_time, until_time = window
    events = read.events
    index = read.stage_events
    tasks: set[str] = set()
    linked: set[tuple[str, int]] = set()
    settled = legacy = 0
    settled_events: list[dict[str, Any]] = []
    for event in events:
        if event["event_type"] != emit.SETTLEMENT_EVENT or (settled_at := _event_time(event)) > until_time:
            continue
        recorded = set(event.get("delivery_prs") or ())
        opened = {pr: merged_at for pr, merged_at in index.opened_landings.get(
            (event["task_id"], event["run_nonce"]), {}).items() if merged_at <= until_time}
        linked.update((event["repo"], pr) for pr in recorded)
        linked.update((event["repo"], pr) for pr in opened)
        if since_time <= settled_at:
            settled += 1
            settled_events.append(event)
            if event["status"] == "done" and event.get("mode") != _REVIEW_MODE and (
                    ("delivery_prs" not in event and not opened)
                    or "delivery_prs" in (event.get("invalid_fields") or ())):
                legacy += 1
            if recorded:
                tasks.add(event["task_id"])
        if any(since_time <= max(settled_at, merged_at) for pr, merged_at in opened.items() if pr not in recorded):
            tasks.add(event["task_id"])
    landings = [event for event in events if event["event_type"] == emit.LANDING_EVENT
                and since_time <= _parse_ts(event["merged_at"]) <= until_time]
    unmatched = [{"repo": event["repo"], "number": event["pr"], "merged_at": event["merged_at"]}
                 for event in landings if (event["repo"], event["pr"]) not in linked]
    rows: list[dict[str, Any]] = []
    for task_id in sorted(tasks):
        # Every run whose delivery was recorded, carried or not: one that could not be carried keeps the task's split
        # unknown, wherever it falls in the task's history.
        runs = [run for run in read.matching_host(_task_runs(index, task_id, until=until_time))
                if run["split_state"] not in _UNDELIVERED]
        complete = all(run["split_state"] == "complete" for run in runs)
        totals = {stage: round(sum(run["stage_seconds"][stage] for run in runs), 3) if complete else None
                  for stage in SPAN_STAGES}
        overlap_total = round(sum(run["overlap_s"] for run in runs), 3) if complete else None
        outside_total = (
            round(sum(run["outside_execution_s"] for run in runs), 3)
            if complete and runs and all(run["outside_execution_s"] is not None for run in runs)
            else None
        )
        rows.append({"task_id": task_id, "runs": len(runs), "complete": complete, "stage_seconds": totals,
                     "overlap_s": overlap_total, "outside_execution_s": outside_total,
                     "slowest_stage": _slowest(totals) if complete else None})
    stages = {}
    for stage in SPAN_STAGES:
        known = [row["stage_seconds"][stage] for row in rows if row["stage_seconds"][stage] is not None]
        stages[stage] = {"known": len(known), "unknown": len(rows) - len(known),
                         "p50_s": _percentile(known, 50), "p95_s": _percentile(known, 95)}
    known_overlap = [row["overlap_s"] for row in rows if row["overlap_s"] is not None]
    known_outside = [row["outside_execution_s"] for row in rows if row["outside_execution_s"] is not None]
    complete_splits = sum(1 for row in rows if row["complete"])
    result = {"delivered_tasks": len(rows), "complete_splits": complete_splits,
              "unknown_splits": len(rows) - complete_splits,
              "stages": stages,
              "overlap": {"known": len(known_overlap), "unknown": len(rows) - len(known_overlap),
                          "p50_s": _percentile(known_overlap, 50), "p95_s": _percentile(known_overlap, 95)},
              "outside_execution": {"known": len(known_outside), "unknown": len(rows) - len(known_outside),
                                    "p50_s": _percentile(known_outside, 50), "p95_s": _percentile(known_outside, 95)},
              "slowest_stage_counts": dict(sorted(Counter(
                  row["slowest_stage"] for row in rows if row["slowest_stage"]).items())),
              "legacy_unclassified_runs": legacy, "denominator_complete": legacy == 0,
              "landed_prs": len(landings), "unmatched_landed_prs": len(unmatched),
              "unmatched_landings": unmatched[-settings.max_items:],
              "tasks": rows[-settings.max_items:]}
    return read.envelope("stage-aggregate", result, window=window, considered=settled,
                         dataset_events=settled_events + landings)


_FAILURE_CODE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


def _logical_task_id(event: Mapping[str, Any]) -> str | None:
    requested = event.get("requested_task_id")
    if isinstance(requested, str) and requested:
        return requested
    task_id = event.get("task_id")
    return task_id if isinstance(task_id, str) and task_id else None


def _is_cancelled(event: Mapping[str, Any], entry: Mapping[str, Any]) -> bool:
    stage = entry["stage"]
    return (
        (stage == "run" and event.get("status") == "cancelled")
        or (stage == "ci" and event.get("conclusion") == "cancelled")
    )


def _work_key(event: Mapping[str, Any], entry: Mapping[str, Any]) -> tuple[Any, ...]:
    stage = entry["stage"]
    if stage in {"run", "admission"}:
        logical = _logical_task_id(event)
        if logical is not None:
            return ("task", logical)
    if stage == "ci":
        prs = _pr_keys(event)
        head = _ci_head(event)
        if len(prs) == 1 and head is not None:
            repo, pr = next(iter(prs))
            return ("ci", repo, pr, head)
        return ("ci_event", event.get("repo"), event.get("run_id"), event.get("run_attempt"), entry["ts"])
    if stage == "merge_group":
        blamed = event.get("blamed_pr")
        if isinstance(event.get("repo"), str) and type(blamed) is int:
            return ("merge_group", event["repo"], blamed)
        return ("merge_group_event", event.get("repo"), event.get("run_id"), event.get("run_attempt"), entry["ts"])
    return (stage, event.get("repo"), entry["ts"], event.get("run_nonce"))


def _classify_window_errors(
    read: _Read,
    window_events: Sequence[dict[str, Any]],
    entries: Sequence[dict[str, Any]],
    settings: QuerySettings,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Partition every window event without overlap and group non-ok events into deduplicated work items.

    Every non-ok event (outcome ``failed`` or ``unknown``) lands in exactly one bucket:
    ``failed_work``, ``recovered``, ``refused``, ``cancelled`` or ``reporting_faults``.
    Recovery and CI-to-task links require exact recorded task, PR, and revision matches (never guessed).
    """
    done_by_logical: dict[str, list[datetime]] = defaultdict(list)
    started_by_logical: dict[str, list[datetime]] = defaultdict(list)
    ci_ok_by_head: dict[tuple[str, int, str], list[datetime]] = defaultdict(list)
    landed_by_pr: dict[tuple[str, int], list[datetime]] = defaultdict(list)
    review_ok_by_head: dict[tuple[str, int, str], list[datetime]] = defaultdict(list)
    tasks_by_pr_head: dict[tuple[str, int, str], set[str]] = defaultdict(set)

    for ev in read.events:
        kind = ev["event_type"]
        dt = _event_time(ev)
        if kind == emit.SETTLEMENT_EVENT:
            logical = _logical_task_id(ev)
            if logical is not None:
                if not ev.get("never_started_reason") and not _reason_unknown(ev):
                    started_by_logical[logical].append(dt)
                if ev.get("status") == "done":
                    done_by_logical[logical].append(dt)
            if ev.get("mode") != _REVIEW_MODE and isinstance(ev.get("pinned_head"), str):
                for repo, pr in _pr_keys(ev):
                    if isinstance(ev.get("task_id"), str):
                        tasks_by_pr_head[(repo, pr, ev["pinned_head"])].add(ev["task_id"])
        elif kind == emit.CI_EVENT and _exact_attempt(ev) and _outcome(ev) == "ok":
            head = _ci_head(ev)
            if head is not None:
                for repo, pr in _pr_keys(ev):
                    ci_ok_by_head[(repo, pr, head)].append(dt)
        elif kind == emit.LANDING_EVENT:
            landed_by_pr[(ev["repo"], ev["pr"])].append(_parse_ts(ev["merged_at"]))
        elif kind == emit.REVIEW_EVENT and ev.get("verdict") in _REVIEW_OUTCOMES:
            review_ok_by_head[(ev["repo"], ev["pr"], ev["reviewed_sha"])].append(dt)

    for bucket_map in (done_by_logical, started_by_logical, ci_ok_by_head, landed_by_pr, review_ok_by_head):
        for stamps in bucket_map.values():
            stamps.sort()

    def _recovery_after(ev: Mapping[str, Any], stage: str, ev_dt: datetime) -> tuple[str, datetime] | None:
        if stage == "run":
            logical = _logical_task_id(ev)
            if logical is not None:
                later = next((t for t in done_by_logical.get(logical, ()) if t > ev_dt), None)
                if later is not None:
                    return ("later_attempt_succeeded", later)
            if ev.get("mode") == _REVIEW_MODE:
                if isinstance(ev.get("repo"), str) and type(ev.get("pr")) is int and isinstance(ev.get("pinned_head"), str):
                    later = next(
                        (t for t in review_ok_by_head.get((ev["repo"], ev["pr"], ev["pinned_head"]), ()) if t > ev_dt),
                        None,
                    )
                    if later is not None:
                        return ("later_review_recorded", later)
            else:
                prs = _pr_keys(ev)
                if len(prs) == 1:
                    later = next((t for t in landed_by_pr.get(next(iter(prs)), ()) if t > ev_dt), None)
                    if later is not None:
                        return ("pr_merged", later)
            return None
        if stage == "ci":
            prs = _pr_keys(ev)
            if len(prs) != 1:
                return None
            repo, pr = next(iter(prs))
            head = _ci_head(ev)
            if head is not None:
                later = next((t for t in ci_ok_by_head.get((repo, pr, head), ()) if t > ev_dt), None)
                if later is not None:
                    return ("later_ci_passed_same_head", later)
            later = next((t for t in landed_by_pr.get((repo, pr), ()) if t > ev_dt), None)
            if later is not None:
                return ("pr_merged", later)
            return None
        if stage == "merge_group":
            blamed = ev.get("blamed_pr")
            if isinstance(ev.get("repo"), str) and type(blamed) is int:
                later = next((t for t in landed_by_pr.get((ev["repo"], blamed), ()) if t > ev_dt), None)
                if later is not None:
                    return ("pr_merged", later)
        return None

    bucket_counts = {"failed_work": 0, "recovered": 0, "refused": 0, "cancelled": 0, "reporting_faults": 0}
    normal_events = 0
    started_runs = 0
    missing_trace_runs = 0

    work_groups: dict[tuple[Any, ...], list[tuple[datetime, dict[str, Any], dict[str, Any]]]] = defaultdict(list)
    refused_groups: dict[str, list[tuple[datetime, dict[str, Any], dict[str, Any]]]] = defaultdict(list)
    cancelled_groups: dict[tuple[Any, ...], list[tuple[datetime, dict[str, Any], dict[str, Any]]]] = defaultdict(list)
    unknown_items: list[tuple[datetime, dict[str, Any], dict[str, Any]]] = []

    for ev, entry in zip(window_events, entries, strict=True):
        if ev["event_type"] == emit.SETTLEMENT_EVENT and entry["stage"] == "run":
            started_runs += 1
            if not ev.get("trace_id"):
                missing_trace_runs += 1
        outcome = entry["outcome"]
        if outcome not in {"failed", "unknown"}:
            normal_events += 1
            continue
        ev_dt = _event_time(ev)
        stage = entry["stage"]
        if stage == "admission":
            bucket_counts["refused"] += 1
            logical = _logical_task_id(ev) or f"unknown:{entry['ts']}"
            refused_groups[logical].append((ev_dt, ev, entry))
        elif _is_cancelled(ev, entry):
            bucket_counts["cancelled"] += 1
            cancelled_groups[_work_key(ev, entry)].append((ev_dt, ev, entry))
        elif outcome == "unknown":
            bucket_counts["reporting_faults"] += 1
            unknown_items.append((ev_dt, ev, entry))
        else:
            rec = _recovery_after(ev, stage, ev_dt)
            bucket_counts["recovered" if rec is not None else "failed_work"] += 1
            work_groups[_work_key(ev, entry)].append((ev_dt, ev, entry))

    def _drill_target(ev: Mapping[str, Any], entry: Mapping[str, Any]) -> dict[str, Any]:
        task_id = ev.get("task_id") if isinstance(ev.get("task_id"), str) else None
        prs = sorted(_pr_keys(ev))
        repo = ev.get("repo") if isinstance(ev.get("repo"), str) else (prs[0][0] if len(prs) == 1 else None)
        pr = prs[0][1] if len(prs) == 1 else (ev.get("blamed_pr") if type(ev.get("blamed_pr")) is int else None)
        head = ev.get("pinned_head") or _ci_head(ev)
        exact_task_match = task_id
        if exact_task_match is None and repo is not None and pr is not None and isinstance(head, str):
            matched = tasks_by_pr_head.get((repo, pr, head))
            if matched and len(matched) == 1:
                exact_task_match = next(iter(matched))
        return {
            "task_id": exact_task_match,
            "requested_task_id": ev.get("requested_task_id"),
            "run_nonce": ev.get("run_nonce"),
            "repo": repo,
            "pr": pr,
            "head_sha": head if isinstance(head, str) else None,
            "run_id": ev.get("run_id"),
            "run_attempt": ev.get("run_attempt"),
            "event_type": entry["event_type"],
        }

    def _work_item_row(group: list[tuple[datetime, dict[str, Any], dict[str, Any]]],
                       recovery: tuple[str, datetime] | None = None) -> dict[str, Any]:
        group.sort(key=lambda item: item[0])
        latest_dt, latest_ev, latest_entry = group[-1]
        drill = _drill_target(latest_ev, latest_entry)
        row: dict[str, Any] = {
            "ts": latest_entry["ts"],
            "first_ts": group[0][2]["ts"],
            "attempts": len(group),
            "stage": latest_entry["stage"],
            "event_type": latest_entry["event_type"],
            "outcome": latest_entry["outcome"],
            "visibility": latest_entry["visibility"],
            "host_id": latest_entry["host_id"],
            "repo": drill["repo"],
            "pr": drill["pr"],
            "ticket": latest_ev.get("ticket"),
            "mode": latest_ev.get("mode"),
            "status": latest_ev.get("status"),
            "conclusion": latest_ev.get("conclusion"),
            "failure_code": latest_entry.get("failure_code"),
            "settle_cause": latest_ev.get("settle_cause"),
            "timeout_code": latest_ev.get("timeout_code"),
            "failed_jobs": latest_ev.get("failed_jobs"),
            "attribution": latest_ev.get("attribution"),
            "blamed_pr": latest_ev.get("blamed_pr"),
            "unknown_reason": latest_entry.get("unknown_reason"),
            "agent": latest_ev.get("agent"),
            "model": latest_ev.get("model"),
            "drill": drill,
            "_sort_ts": latest_dt.timestamp(),
        }
        if recovery is not None:
            row["recovered"] = True
            row["recovery_kind"] = recovery[0]
            row["recovered_at"] = _iso(recovery[1])
        else:
            row["recovered"] = False
        return row

    failed_work: list[dict[str, Any]] = []
    recovered_work: list[dict[str, Any]] = []
    for group in work_groups.values():
        group.sort(key=lambda item: item[0])
        latest_dt, latest_ev, latest_entry = group[-1]
        rec = _recovery_after(latest_ev, latest_entry["stage"], latest_dt)
        row = _work_item_row(group, rec)
        if rec is not None:
            recovered_work.append(row)
        else:
            failed_work.append(row)

    refused_starts: list[dict[str, Any]] = []
    for logical, group in refused_groups.items():
        group.sort(key=lambda item: item[0])
        latest_dt, latest_ev, latest_entry = group[-1]
        later_start = next((t for t in started_by_logical.get(logical, ()) if t > latest_dt), None)
        reasons = Counter(ev.get("never_started_reason") or "reason_unknown" for _, ev, _ in group)
        drill = _drill_target(latest_ev, latest_entry)
        refused_starts.append({
            "logical_task_id": logical,
            "ts": latest_entry["ts"],
            "first_ts": group[0][2]["ts"],
            "tries": len(group),
            "reasons": dict(sorted(reasons.items())),
            "latest_reason": latest_ev.get("never_started_reason") or "reason_unknown",
            "started_later": later_start is not None,
            "started_later_at": _iso(later_start) if later_start is not None else None,
            "visibility": latest_entry["visibility"],
            "host_id": latest_entry["host_id"],
            "repo": drill["repo"],
            "pr": drill["pr"],
            "ticket": latest_ev.get("ticket"),
            "mode": latest_ev.get("mode"),
            "agent": latest_ev.get("agent"),
            "model": latest_ev.get("model"),
            "drill": drill,
            "_sort_ts": latest_dt.timestamp(),
        })

    cancelled_work = [_work_item_row(group) for group in cancelled_groups.values()]
    unknown_outcomes = [_work_item_row([item]) for item in unknown_items]

    def _finalize(rows: list[dict[str, Any]], *, extra_sort: Callable[[dict[str, Any]], Any] | None = None) -> list[dict[str, Any]]:
        if extra_sort is not None:
            rows.sort(key=extra_sort)
        else:
            rows.sort(key=lambda item: -item["_sort_ts"])
        out = []
        for item in rows[: settings.max_items]:
            clean = dict(item)
            clean.pop("_sort_ts", None)
            out.append(clean)
        return out

    failed_total_items = len(failed_work)
    recovered_total_items = len(recovered_work)
    refused_total_tasks = len(refused_starts)
    refused_started_later = sum(1 for item in refused_starts if item["started_later"])
    cancelled_total_items = len(cancelled_work)
    unknown_total_items = len(unknown_outcomes)

    non_ok_total = sum(bucket_counts.values())
    accounting = {
        "events_total": len(window_events),
        "normal_or_delivered_events": normal_events,
        "non_ok_events_total": non_ok_total,
        "by_bucket": bucket_counts,
        "non_ok_accounted": non_ok_total,
        "unaccounted": len(window_events) - normal_events - non_ok_total,
    }
    work_health = {
        "failed_work_total": failed_total_items,
        "failed_work": _finalize(failed_work),
        "recovered_work_total": recovered_total_items,
        "recovered_work": _finalize(recovered_work),
        "refused_tasks_total": refused_total_tasks,
        "refused_tries_total": bucket_counts["refused"],
        "refused_started_later_total": refused_started_later,
        "refused_starts": _finalize(
            refused_starts,
            extra_sort=lambda item: (item["started_later"], -item["tries"], -item["_sort_ts"]),
        ),
        "cancelled_work_total": cancelled_total_items,
        "cancelled_work": _finalize(cancelled_work),
        "unknown_outcomes_total": unknown_total_items,
        "unknown_outcomes": _finalize(unknown_outcomes),
        "missing_traces": {
            "missing": missing_trace_runs,
            "total_started_runs": started_runs,
        },
    }
    return accounting, work_health


def errors(read: _Read, *, since: str | None = None, hours: int | None = None,
           stage: str | None = None, failure_code: str | None = None,
           settings: QuerySettings = DEFAULT_SETTINGS) -> dict[str, Any]:
    """Failures in a window by stage and typed code; newest failures first. Counts cover only readable scopes."""
    if stage is not None and (not isinstance(stage, str) or stage not in _PIPELINE):
        raise QueryError("stage is unknown")
    if failure_code is not None and (not isinstance(failure_code, str) or not _FAILURE_CODE_RE.match(failure_code)):
        raise QueryError("failure_code is malformed")
    window = _window(since, hours, settings)
    events = read.in_window(window)
    entries = [_entry(event) for event in events]
    accounting, work_health = _classify_window_errors(read, events, entries, settings)
    failures = [entry for entry in entries if entry["outcome"] == "failed"]
    failures.sort(key=_event_time)
    by_stage = Counter(entry["stage"] for entry in failures)
    codes = Counter(f"{entry['stage']}:{entry['failure_code']}" for entry in failures)
    unknown = Counter(entry["stage"] for entry in entries if entry["outcome"] == "unknown")
    unknown_reasons = Counter(entry["unknown_reason"] for entry in entries if entry.get("unknown_reason"))
    reviews = Counter(entry["outcome"] for entry in entries if entry["stage"] == "review")
    delegated = sum(entry["outcome"] == "delegated" for entry in entries)
    matched = failures
    if stage is not None:
        matched = [entry for entry in matched if entry["stage"] == stage]
    if failure_code is not None:
        matched = [
            entry for entry in matched
            if f"{entry['stage']}:{entry['failure_code']}" == failure_code or entry["failure_code"] == failure_code
        ]
    result = {"failures_by_stage": dict(sorted(by_stage.items())), "failures_by_code": dict(sorted(codes.items())),
              "unknown_by_stage": dict(sorted(unknown.items())),
              "unknown_by_reason": dict(sorted(unknown_reasons.items())),
              "review_outcomes": {key: reviews[key] for key in ("approved", "changes_requested", "unrecorded")},
              "delegated": delegated, "failures": matched[::-1][:settings.max_items],
              "failures_total": len(matched),
              "filter": {"stage": stage, "failure_code": failure_code},
              "events_by_host": event_counts_by_host(events),
              "accounting": accounting,
              "work_health": work_health}
    return read.envelope("errors", result, window=window, considered=len(entries), dataset_events=events)


def _repo(value: object) -> str:
    if not isinstance(value, str) or not _REPO_KEY.match(value):
        raise QueryError("repo is malformed")
    return value


def _pr(value: object) -> int:
    if type(value) is not int or not 1 <= value < 2**31:
        raise QueryError("pr is malformed")
    return value


def triggers(read: _Read, repo: str, pr: int, *, settings: QuerySettings = DEFAULT_SETTINGS) -> dict[str, Any]:
    """Per reviewed head of one PR: did an exact CI attempt observe a failure (``observed_trigger``), pass
    (``exact_pass``), or is there no exact evidence (``missing_coverage``)? Missing coverage is never a pass."""
    repo, pr = _repo(repo), _pr(pr)
    linked = [event for event in read.events if (repo, pr) in _pr_keys(event)]
    mine = [event for event in linked if event["event_type"] != emit.MERGE_GROUP_EVENT]
    groups = [event for event in linked if event["event_type"] == emit.MERGE_GROUP_EVENT]
    if not mine and not groups:
        raise NotFound(f"{repo}#{pr}")
    rounds = [event for event in mine if event["event_type"] == emit.REVIEW_EVENT]
    heads = list(dict.fromkeys([event["reviewed_sha"] for event in rounds]
                               + [head for event in mine if event["event_type"] == emit.CI_EVENT and (head := _ci_head(event)) is not None]))
    rows = []
    contributing: list[dict[str, Any]] = []
    shown_heads = heads[: settings.max_items]
    for head in shown_heads:
        head_rounds = [event for event in rounds if event["reviewed_sha"] == head]
        runs = [event for event in mine if event["event_type"] == emit.CI_EVENT and _ci_head(event) == head]
        runs += [event for event in groups if {"pr": pr, "head_sha": head} in (event.get("receipts") or ())]
        contributing.extend(head_rounds)
        contributing.extend(runs)
        exact = [event for event in runs if _exact_attempt(event)]
        failed = [event for event in exact if _outcome(event) == "failed"
                  and (event["event_type"] == emit.CI_EVENT or event.get("blamed_pr") == pr)]
        if failed:
            state = "observed_trigger"
        elif any(_outcome(event) == "ok" for event in exact):
            state = "exact_pass"
        else:
            state = "missing_coverage"
        bindings = Counter(_binding(event) for event in runs)
        rows.append({
            "head_sha": head,
            "evidence": state,
            "review_rounds": [{"review_round": event["review_round"], "verdict": event["verdict"]}
                              for event in head_rounds],
            "ci_runs": len(runs),
            "ci_bindings": dict(sorted((str(key), count) for key, count in bindings.items())),
            "triggering_runs": [{"run_id": event.get("run_id"), "run_attempt": event.get("run_attempt"),
                                 "event_type": event["event_type"], "conclusion": event.get("conclusion")}
                                for event in failed],
            "candidate_only_failures": sum(1 for event in groups if event in runs
                                           and event.get("attribution") == "candidate_only"
                                           and _outcome(event) == "failed"),
        })
    result = {"repo": repo, "pr": pr, "heads": rows}
    return read.envelope("triggers", result, considered=len(contributing), dataset_events=contributing)


def _test_id(node_id: str) -> str | None:
    """``file::[Class::]test_name`` with everything from the first ``[`` dropped (parameter values may hold brackets
    and ``::``, as in ``[::1]``), or None when the rest is not a bounded repository-relative test id."""
    path, *names = node_id.split("[", 1)[0].split("::")
    if not _TEST_FILE.fullmatch(path) or not all(_TEST_NAME.fullmatch(name) for name in names):  # no "/", "..", "["
        return None
    served = "::".join((path, *names))
    return served if len(served) <= _MAX_TEST_ID else None


def _attempt_directory(root: Path, parts: Sequence[str], *, create: bool = False) -> Path | None:
    """Resolve the evidence directory one plain directory at a time."""
    directory = root
    try:
        for part in ("", *parts):
            directory = directory / part if part else directory
            if create:
                with suppress(FileExistsError):
                    directory.mkdir(mode=0o700)
            try:
                info = directory.lstat()
            except FileNotFoundError:
                return None
            if not stat.S_ISDIR(info.st_mode):
                raise Unavailable("a JUnit evidence level is not a plain directory")
    except OSError as exc:
        raise Unavailable("the attempt's evidence directory is unavailable") from exc
    return directory


CI_FAILURE_FILE = "pr-ci-failure.json"


def _ci_failure_receipt(directory: Path) -> dict[str, Any] | None:
    """The keeper's bounded diagnosis beside the exact attempt's JUnit."""
    try:
        dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            with os.fdopen(safe_open_below(dir_fd, CI_FAILURE_FILE, os.O_RDONLY), "rb") as stream:
                raw = stream.read(65537)
        finally:
            os.close(dir_fd)
        if len(raw) > 65536:
            return None
        receipt = json_depth.loads(raw, max_depth=1)
    except (OSError, ValueError):
        return None
    if not isinstance(receipt, dict) or type(receipt.get("retry_pending")) is not bool:
        return None
    kind = receipt.get("kind")
    if not isinstance(kind, str) or not (kind in {"infrastructure", "unknown"} or kind.startswith("check: ")):
        return None
    return receipt


def _junit_files(root: Path, parts: Sequence[str], settings: QuerySettings) -> list[Path] | None:
    """Regular ``*.xml`` files directly in ``root/<parts>`` or None when it is absent."""
    directory = _attempt_directory(root, parts)
    if directory is None:
        return None
    try:
        files = []
        with os.scandir(directory) as entries:
            for entry in sorted(entries, key=lambda item: item.name):
                if entry.name.endswith(".xml") and entry.is_file(follow_symlinks=False):
                    if entry.stat(follow_symlinks=False).st_size > settings.junit_max_file_bytes:
                        raise Unavailable("a JUnit file exceeds its size bound")
                    files.append(Path(entry.path))
    except OSError as exc:
        raise Unavailable("the attempt's JUnit evidence is unreadable") from exc
    if len(files) > settings.junit_max_files:
        raise Unavailable("too many JUnit files for one attempt")
    return files or None


def junit_root(batch_state: Path) -> Path:
    """Where attempt JUnit evidence is staged: ``<batch_state>/telemetry/junit/<repo>/<run_id>/<run_attempt>/``."""
    return Path(batch_state) / "telemetry" / "junit"


def tests(read: _Read, repo: str, run_id: int, *, run_attempt: int | None = None, junit: Path,
          settings: QuerySettings = DEFAULT_SETTINGS) -> dict[str, Any]:
    """The exact failing tests of one CI run attempt the caller may see, from that attempt's own JUnit.

    The run must be a visible ``ci.result`` or ``merge_group.result`` event; the attempt defaults to the newest
    recorded one. Evidence counts only for an exact binding; an attempt without staged JUnit is listed in
    ``queue_missing_junit_run_ids`` instead of reading as zero failures.
    """
    from lu_machinery.ci.junit_results import parse_junit  # lazy-ok: XML parsing only for this query

    repo = _repo(repo)
    if type(run_id) is not int or not 1 <= run_id < 2**63:
        raise QueryError("run_id is malformed")
    if run_attempt is not None and (type(run_attempt) is not int or not 1 <= run_attempt <= emit.MAX_RUN_ATTEMPT):
        raise QueryError("run_attempt is malformed")
    runs = [event for event in read.events if event["event_type"] in {emit.CI_EVENT, emit.MERGE_GROUP_EVENT}
            and event["repo"] == repo and event.get("run_id") == run_id]
    attempts = sorted({event["run_attempt"] for event in runs if event.get("run_attempt")})
    chosen = run_attempt if run_attempt is not None else (attempts[-1] if attempts else None)
    selected = [event for event in runs if event.get("run_attempt") == chosen]
    if not selected:
        raise NotFound(f"{repo}:{run_id}")
    exact_events = [event for event in selected if _exact_attempt(event)]
    exact = bool(exact_events)
    shown = exact_events[-1] if exact_events else selected[-1]  # the attempt's own exact record, else the newest
    files = _junit_files(junit, (repo, str(run_id), str(chosen)), settings) if exact else None
    failing: list[str] = []
    unservable = 0
    counts: Counter[str] = Counter()
    if files is not None:
        try:
            results = parse_junit(files)
        # ParseError is a SyntaxError; an XML declaration naming an unknown encoding raises LookupError.
        except (ValueError, OSError, SyntaxError, LookupError) as exc:
            raise Unavailable("the attempt's JUnit evidence is unreadable") from exc
        for item in results:
            counts[item.outcome] += 1
            if item.outcome in {"failed", "error"}:
                served = _test_id(item.node_id)
                if served is None:
                    unservable += 1  # never served, always counted
                else:
                    failing.append(served)
    evidence = "exact_attempt_junit" if files is not None else ("missing_junit" if exact else "unbound_attempt")
    result = {
        "repo": repo, "run_id": run_id, "run_attempt": chosen, "recorded_attempts": attempts,
        "evidence": evidence,
        "conclusion": shown.get("conclusion"), "ci_binding": shown.get("ci_binding", _binding(shown)),
        "failed_jobs": shown.get("failed_jobs"),
        "failing_tests": sorted(set(failing))[: settings.max_items],
        "unrecognized_failing_ids": None if files is None else unservable,
        "test_counts": None if files is None else {name: counts.get(name, 0)
                                                   for name in ("passed", "failed", "error", "skipped")},
        "queue_missing_junit_run_ids": [run_id] if evidence == "missing_junit" else [],
    }
    return read.envelope("tests", result, considered=len(selected), dataset_events=selected)


def _rate(events: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    judged = [event for event in events if _outcome(event) in {"ok", "failed"}]
    failed = sum(1 for event in judged if _outcome(event) == "failed")
    return {"judged": len(judged), "failed": failed,
            "failure_rate": round(failed / len(judged), 4) if judged else None}


def deploy_check(read: _Read, *, deployed_at: str, live_revision: str | Callable[[], str | None] | None,
                 expected_sha: str | None = None, settings: QuerySettings = DEFAULT_SETTINGS) -> dict[str, Any]:
    """Whether the live service runs the expected commit, and whether failures rose after the deploy.

    The baseline is the window of equal length just before ``deployed_at``, over the same scopes and the same
    events (settlements and exactly bound CI and merge-group attempts). ``regression`` needs at least
    ``deploy_min_samples`` judged events in each window and a higher failure rate after; fewer is
    ``insufficient_data``. An unknown live revision makes the verdict ``unknown``: the change cannot be pinned.
    ``live_revision`` may be a callable, resolved only after the arguments are valid.
    """
    if expected_sha is not None and not emit._SHA.match(expected_sha):
        raise QueryError("expected_sha is malformed")
    start = _caller_time(deployed_at, "deployed_at")
    until = _now()
    if not until - timedelta(hours=settings.max_window_hours // 2) <= start <= until:
        raise QueryError(f"deployed_at must be within the last {settings.max_window_hours // 2} hours")
    after_window = (start, until)
    baseline_window = (start - (until - start), start)
    service = {emit.SETTLEMENT_EVENT, emit.CI_EVENT, emit.MERGE_GROUP_EVENT}  # review verdicts are not health
    after = [event for event in read.in_window(after_window)
             if event["event_type"] in service and _event_time(event) > start]
    before = [event for event in read.in_window(baseline_window)
              if event["event_type"] in service and _event_time(event) < start]
    after_rate, base_rate = _rate(after), _rate(before)
    live = live_revision() if callable(live_revision) else live_revision
    revision = live if isinstance(live, str) and emit._SHA.match(live) else None
    if revision is None:
        verdict = "unknown"
    elif min(after_rate["judged"], base_rate["judged"]) < settings.deploy_min_samples:
        verdict = "insufficient_data"
    elif after_rate["failure_rate"] > base_rate["failure_rate"]:
        verdict = "regression"
    else:
        verdict = "no_regression"
    result = {
        "live_revision": revision,
        "live_revision_state": "known" if revision else "unknown",
        "expected_sha": expected_sha,
        "live_matches_expected": None if revision is None or expected_sha is None else revision == expected_sha,
        "deployed_at": _iso(start),
        "after": {**after_rate, "since": _iso(start), "until": _iso(until)},
        "baseline": {**base_rate, "since": _iso(baseline_window[0]), "until": _iso(start),
                     "comparable": "same scopes, same event types, equal window length"},
        "min_samples": settings.deploy_min_samples,
        "verdict": verdict,
        "new_failure_codes": sorted({f"{_stage(event)}:{_failure_code(event)}"
                                     for event in after if _outcome(event) == "failed"}
                                    - {f"{_stage(event)}:{_failure_code(event)}"
                                       for event in before if _outcome(event) == "failed"}),
    }
    return read.envelope("deploy-check", result, window=(baseline_window[0], until), considered=len(after) + len(before),
                         dataset_events=after + before)


def _admission(event: Mapping[str, Any]) -> str:
    if event.get("never_started_reason"):
        return "constraint_recorded"
    if _reason_unknown(event):
        return "unknown"
    return "admitted"


def capacity(read: _Read, *, task_id: str | None = None, since: str | None = None, hours: int | None = None,
             settings: QuerySettings = DEFAULT_SETTINGS) -> dict[str, Any]:
    """Admission outcomes: a recorded constraint (typed ``never_started_reason``), ``admitted``, or ``unknown``
    (the reason was present but unreadable). With no settlement in the window the counts are null, never 0."""
    if task_id is not None:
        if since is not None or hours is not None:
            raise QueryError("give task_id or a window (since or hours), not both")
        task_id = _task_id(task_id)
        mine = [event for event in read.events
                if event["event_type"] == emit.SETTLEMENT_EVENT and _matches_task(event, task_id)]
        if not mine:
            raise NotFound(task_id)
        attempts = [{"run_nonce": event["run_nonce"], "ts": event["ts"], "status": event["status"],
                     "host_id": reader.event_host_id(event), "admission": _admission(event),
                     "constraint": event.get("never_started_reason")}
                    for event in mine]
        return read.envelope("capacity", {"task_id": task_id, "attempts": attempts[-settings.max_items:],
                                          "latest": attempts[-1]["admission"]}, considered=len(mine),
                             dataset_events=mine)
    window = _window(since, hours, settings)
    settled = [event for event in read.in_window(window) if event["event_type"] == emit.SETTLEMENT_EVENT]
    states = Counter(_admission(event) for event in settled)
    constraints = Counter(str(event["never_started_reason"]) for event in settled if event.get("never_started_reason"))
    result: dict[str, Any] = {
        "settlements": len(settled) if settled else None,
        "constraint_recorded": states["constraint_recorded"] if settled else None,
        "admitted": states["admitted"] if settled else None,
        "unknown": states["unknown"] if settled else None,
        "constraints": dict(sorted(constraints.items())) if settled else None,
        "settlements_by_host": event_counts_by_host(settled),
        "state": "observed" if settled else "unknown",
    }
    return read.envelope("capacity", result, window=window, considered=len(settled), dataset_events=settled)


def open_read(batch_state: Path, caller: Caller, *, repos: Mapping[str, Any] | None = None,
              limits: emit.EventLogLimits | None = None, today: datetime | None = None,
              host_id: str | None = None) -> _Read:
    """The caller's scopes, read once on first use. ``caller`` comes from trusted code, never from the request."""
    if caller is not PUBLIC_CALLER and caller is not TRUSTED_CALLER:
        raise QueryError("unknown caller scope")
    return _Read(Path(batch_state), caller, repos=repos, limits=limits, today=today, host_id=host_id)


# --- CLI -----------------------------------------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=".venv/bin/python -m lu_machinery.telemetry.query",
        description="Query the local telemetry-event.v2 log: trace, errors, review triggers, failing tests, "
                    "deploy regressions and admission constraints. Prints one JSON document.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  .venv/bin/python -m lu_machinery.telemetry.query trace cto-1234-fix-opus\n"
            "  .venv/bin/python -m lu_machinery.telemetry.query --scope all errors --hours 6\n"
            "  .venv/bin/python -m lu_machinery.telemetry.query triggers --repo machinery --pr 1650\n"
            "  .venv/bin/python -m lu_machinery.telemetry.query --scope all tests --repo machinery --run-id 123\n"
            "  .venv/bin/python -m lu_machinery.telemetry.query deploy-check --deployed-at 2026-11-28T20:00:00+00:00 "
            "--live-revision <40-hex sha>\n"
            "  .venv/bin/python -m lu_machinery.telemetry.query capacity --task-id cto-1234-fix-opus\n"
            "  .venv/bin/python -m lu_machinery.telemetry.query --scope all stage-aggregate --hours 168\n"
            "Global options (--scope, --batch-state, --junit-root) go before the subcommand.\n"
            "Scope: 'public' (default) reads only confirmed-public events; 'all' also reads the private scope and "
            "is for callers that already hold read access to the state root. Never paste private results into a "
            "public repository.\n"
            "Exit codes: 0 answered; 3 not found (unknown or not visible in this scope); 2 malformed arguments; "
            "4 telemetry unreadable.\n"
            "Related: docs/runbooks/agent-telemetry.md; Monitor GET /api/telemetry/v1/*."
        ),
    )
    parser.add_argument("--scope", choices=("public", "all"), default="public",
                        help="Scopes to read (default public); 'all' needs read access to the state root")
    parser.add_argument("--batch-state", type=Path, default=None,
                        help="Batch state directory (default: the configured task store's parent)")
    parser.add_argument("--junit-root", type=Path, default=None,
                        help="Staged attempt JUnit root (default <batch-state>/telemetry/junit)")
    sub = parser.add_subparsers(dest="query", required=True)
    one = sub.add_parser("trace", help="one task's ticket, timeline, failed stage and records of every kind")
    one.add_argument("task_id")
    one.add_argument("--offset", type=int, default=0, help="skip this many newest timeline events")
    work = sub.add_parser("work-item", help="the timeline for a ticket or a repository PR")
    work.add_argument("--ticket", help="qualified issue reference, e.g. owner/repository#123")
    work.add_argument("--repo", help="fleet repository key, e.g. machinery")
    work.add_argument("--pr", type=int)
    work.add_argument("--offset", type=int, default=0, help="skip this many newest timeline events")
    err = sub.add_parser("errors", help="failures in a window by stage and code")
    err.add_argument("--hours", type=int, default=None, help="window length in hours (default 24)")
    err.add_argument("--since", default=None, help="window start, ISO 8601 with offset")
    trig = sub.add_parser("triggers", help="per reviewed head: observed trigger, exact pass or missing coverage")
    trig.add_argument("--repo", required=True, help="fleet repository key, e.g. machinery")
    trig.add_argument("--pr", type=int, required=True)
    tst = sub.add_parser("tests", help="exact failing tests of one CI run attempt")
    tst.add_argument("--repo", required=True)
    tst.add_argument("--run-id", type=int, required=True)
    tst.add_argument("--run-attempt", type=int, default=None, help="default: newest recorded attempt")
    dep = sub.add_parser("deploy-check", help="live revision and failure rate against the pre-deploy baseline")
    dep.add_argument("--deployed-at", required=True, help="deploy time, ISO 8601 with offset")
    dep.add_argument("--live-revision", default=None, help="live service_code.commit_sha (GET /api/health)")
    dep.add_argument("--expected-sha", default=None, help="commit the deploy should be running")
    agg = sub.add_parser("stage-aggregate", help="per-stage split (queue, review, CI, authoring) of delivered tasks")
    agg.add_argument("--hours", type=int, default=None, help="window length in hours (default 168)")
    agg.add_argument("--since", default=None, help="window start, ISO 8601 with offset")
    cap = sub.add_parser("capacity", help="recorded admission constraints versus unknown")
    cap.add_argument("--task-id", default=None)
    cap.add_argument("--hours", type=int, default=None)
    cap.add_argument("--since", default=None)
    for command in (one, work, err, cap):
        command.add_argument("--host-id", help="Filter by opaque server ID or 'unknown' (default: all servers)")
    return parser


def _default_batch_state() -> Path:
    from lu_machinery.common.task_store_paths import tasks_dir  # lazy-ok: only the CLI resolves the store

    return tasks_dir().parent


def run(args: argparse.Namespace) -> dict[str, Any]:
    batch_state = args.batch_state or _default_batch_state()
    read = open_read(batch_state, TRUSTED_CALLER if args.scope == "all" else PUBLIC_CALLER,
                     host_id=getattr(args, "host_id", None))
    return _run(read, args, batch_state)


def _run(read: _Read, args: argparse.Namespace, batch_state: Path) -> dict[str, Any]:
    if args.query in {"trace", "work-item"}:
        state_root = None
        if args.batch_state is None and read.caller is TRUSTED_CALLER:
            from lu_machinery.common.repo_root import MachineryConfigError, configured_state_root

            # A standalone task-store override can still answer from its own files.
            with suppress(MachineryConfigError):
                state_root = configured_state_root()
        if args.query == "trace":
            return trace(read, args.task_id, state_root=state_root, offset=args.offset)
        return work_item(read, ticket=args.ticket, repo=args.repo, pr=args.pr, state_root=state_root, offset=args.offset)
    if args.query == "errors":
        return errors(read, since=args.since, hours=args.hours)
    if args.query == "triggers":
        return triggers(read, args.repo, args.pr)
    if args.query == "tests":
        return tests(read, args.repo, args.run_id, run_attempt=args.run_attempt,
                     junit=args.junit_root or junit_root(batch_state))
    if args.query == "stage-aggregate":
        return stage_aggregate(read, since=args.since, hours=args.hours)
    if args.query == "deploy-check":
        return deploy_check(read, deployed_at=args.deployed_at, live_revision=args.live_revision,
                            expected_sha=args.expected_sha)
    return capacity(read, task_id=args.task_id, since=args.since, hours=args.hours)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        document = run(args)
    except NotFound:
        print(json.dumps({"detail": "not_found"}))
        return 3
    except QueryError as exc:
        print(json.dumps({"detail": "invalid_query", "reason": str(exc)}))
        return 2
    except Unavailable as exc:
        print(json.dumps({"detail": "telemetry_unavailable", "reason": str(exc)}))
        return 4
    print(json.dumps(document, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())

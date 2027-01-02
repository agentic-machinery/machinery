"""Durable per-task summary rows behind the model statistics (#581), and their one-time backfill.

One JSON line per settled dispatch task in ``batch_state/model-stats/rows.jsonl``: the concrete model, the
effective effort, role, class, terminal status, timings, normalised tokens, allowance readings, the review
verdict and finding priorities, and the landing reference the task recorded. The file lives beside the task
store, not in it, so task-record archiving and retention never touch it, and the statistics can cover any
window back to the first record.

Writers: the dispatcher appends a row each time it writes a settled record (``record_settled``; the last row
of a task id wins, so the final update decides), and ``backfill`` adds a row for every settled record that has
none. Both hold ``rows.lock``; neither ever changes a task record. Rows carry labels, counts, timestamps, PR
numbers and commit SHAs only, plus, for a structured review, a 16-hex digest of each blocking finding's file path
(``blocking_paths``, never the path), and for an unparsed review reply, its typed ``unparsed_reason`` and up to 200
escaped characters of that reply: no prompt, parsed body, error text, account identity or host path.

Beside the rows, ``publications.jsonl`` is the published-verdict ledger (#902): one line per verdict the recorder
published on a PR (task id, repository, PR, head, verdict, GitHub's comment time). Its one writer is
``record_cf_verdict`` under the same ``rows.lock``; the statistics count a review's verdict only when the ledger
names it.

``finding-outcomes.jsonl`` is the finding-outcome ledger, under the same lock with the same one writer: one line per
author label of a blocking finding of a published review (``fixed``, ``wrong``, ``invented``, ``no_live_trigger``,
``out_of_scope``, ``duplicate``; the evidence line as its SHA-256 only) and one per later review that contested a
label. A verdict requirement lists the sealed blocking IDs, and a verdict label records the outcome when there
are no such IDs. Those two kinds never enter finding precision. A well-formed label line whose label this release
does not know (a newer release wrote it) still holds its
finding: no other label is written for that finding, and the statistics count it in ``unknown_labels``, attributed
to no reviewer. A label release 0.1.84 does not admit also stores a legacy occupying line that writer can see, so
a rollback cannot append a second label; this release does not count that line as an outcome.

``ruff-attempts.jsonl`` and ``ruff-collector.json`` are the report-only Ruff check-attempt ledger and its collector
state (#1615), written by the scheduled ``import-ruff-attempts`` subcommand only; see ``RUFF_SCHEMA``. Rows also carry
the settlement attribution the ledger is joined on: ``run_nonce``, ``resolved_model_known``, the runtime-observed
``resolved_model`` and the dispatcher-computed ``credited_commits`` (None when settlement computed none).
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import stat
import sys
import threading
import time
import unicodedata
from array import array
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache, partial
from itertools import islice
from pathlib import Path
from typing import Any, BinaryIO, cast

from lu_machinery.agent_runtime.attempt_boundary import CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS
from lu_machinery.api.opsec_scan import scan_text
from lu_machinery.common import github_client, json_depth
from lu_machinery.common.commit_id import COMMIT_ID, is_commit_id
from lu_machinery.common.git_credentials import _is_valid_slug as _is_selector_slug
from lu_machinery.common.task_store_paths import collector_task_batch, read_cached_task_record, tasks_dir
from lu_machinery.config_layer.loader import config_cache_key
from lu_machinery.dispatcher.admission import review_typed
from lu_machinery.dispatcher.types import NEVER_STARTED, StartRefusal
from lu_machinery.fleet_comms.review_publication import (
    BLOCKING_PRIORITIES,
    ReviewPublicationError,
    normalize_verdict,
)
from lu_machinery.github_check_rollup import check_run_attempts
from lu_machinery.model_families import Family, canonical_cursor_model
from lu_machinery.orchestration.fleet_repos import (
    FleetRepo,
    clear_repository_cache,
    load_fleet_repos,
    repository_identity,
)
from lu_machinery.orchestration.task_record_causes import counts_as_lost_work
from lu_machinery.orchestration.task_record_store import REVIEW_TASK_FLAG_FIELDS, display_status, iter_task_records
from lu_machinery.review.findings import (
    EVIDENCED_OUTCOME_LABELS,
    FINDING_OUTCOME_LABELS,
    PRIOR_RELEASE_OUTCOME_LABELS,
    RESOLUTION_OUTCOMES,
)
from lu_machinery.review.model_catalog import (
    VARIANT_SUFFIX,
    canonical_model_id,
)
from lu_machinery.review.model_catalog import (
    load_current_model_catalog as load_model_catalog,
)
from lu_machinery.review.review_contract import SCHEMA_VERSION, ContractError, parse_reviewer_json
from lu_machinery.review.verdict_parser import (
    checked_findings_payload,
    declares_incomplete_review,
    unsupported_verdict_tokens,
)
from lu_machinery.secret_redactor import redact_text
from lu_machinery.telemetry.emit import record_visibility

# Deepest JSON this module reads (json_depth): its own model-stats rows.
_JSON_MAX_DEPTH = 128

ROW_SCHEMA = "model-stats-row.v1"
ROWS_DIR = "model-stats"
ROWS_FILE = "rows.jsonl"
LOCK_FILE = "rows.lock"
MAX_RESULT_BYTES = 4 * 1024 * 1024
MAX_SAMPLE_CHARS = 200
# A reply is scanned whole before any of it is shown; a longer one gives no sample, so a scan stays short.
MAX_SAMPLE_SCAN_BYTES = 16 * 1024
ACTIVE = frozenset({"spawning", "running"})
VERDICTS = ("correct", "incorrect", "uncertain", "unparsed")
UNPARSED_REASONS = ("missing_result", "too_big", "bad_format", "bad_fields")
COMMIT_COUNT_CAUSES = ("no_commits_no_changes", "commit_count_unknown", "no_commits_or_unknown")
NO_DELIVERABLE_CAUSES = ("outside_owned_paths", "scope_breaker_stop", *COMMIT_COUNT_CAUSES, "deadline", "other")
_RECORDED_VERDICTS = {"APPROVED": "correct", "CHANGES_REQUESTED": "incorrect", "BLOCKED": "uncertain"}
PRIORITIES = ("P0", "P1", "P2", "P3")
_ESCAPE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
_NAMED_ESCAPES = {"\n": r"\n", "\r": r"\r", "\t": r"\t"}
_FIELD_CONTRACT_ERRORS = (
    "review_root_must_be_object",
    "schema_violation:",
    "duplicate_finding_ids",
    "invalid_line_range:",
    "review_envelope_verdict_mismatch",
    "review_envelope_invalid_verdict:",
)
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_PATH_DIGEST = re.compile(r"[0-9a-f]{16}\Z")
UNSET = "unset"
UNKNOWN_EFFORT = "unknown"
# Native Claude harness aliases that name a family but no version; stored as recorded, never given one here (the
# statistics map one to a catalog id only where the rows make it unambiguous).
NATIVE_ALIASES = ("opus", "sonnet", "haiku", "fable")
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:\-]{0,63}\Z")
# A catalog id may contain one slash (``kimi-code/k3-256k``). Two slashes, a leading slash or ``..`` still fail,
# so a path cannot pass as a model name.
_MODEL_LABEL = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._:\-]{0,63}(?:/[A-Za-z0-9][A-Za-z0-9._:\-]{0,63})?\Z")
_SHA = COMMIT_ID
_RUN_NONCE = re.compile(r"[0-9a-f]{32}\Z")
# The dispatcher's task-id grammar (dispatcher.store.record_path); a legacy record's id is not checked on read.
_TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_EFFORT_SUFFIX = re.compile(rf"-({VARIANT_SUFFIX.pattern})\Z")
_RETIRED_SUBSCRIPTION_MODEL = re.compile(r"(?<![a-z0-9])(?:glm|kimi)(?:cc)?(?![a-z])", re.I)
# Plan-metered pools only; an API-key account label names no allowance and is never stored.
POOLS = frozenset({*(f"claude:{label}" for label in CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS),
                   "codex:a", "codex:b", "agy_claude", "agy_claude:b", "gemini", "gemini:b", "cursor", "grok"})

# Closed public vocabulary for what work each task actually did (#2516).
WORK_CATEGORIES: tuple[str, ...] = (
    "code_writing",
    "infra_engineering",
    "content_writing",
    "code_review",
    "infra_review",
    "content_review",
    "documentation",
    "recon_and_triage",
    "design_and_advisory",
    "admission_refused",
    "other",
)
WORK_CATEGORY_GROUP: Mapping[str, str] = {
    "code_writing": "code",
    "infra_engineering": "code",
    "content_writing": "content",
    "code_review": "review",
    "infra_review": "review",
    "content_review": "content",
    "documentation": "code",
    "recon_and_triage": "support",
    "design_and_advisory": "support",
    "admission_refused": "refused",
    "other": "other",
}
WORK_CATEGORY_GROUPS: frozenset[str] = frozenset(WORK_CATEGORY_GROUP.values())
DELIVERABLE_WRITE_CATEGORIES: frozenset[str] = frozenset({
    "code_writing",
    "infra_engineering",
    "content_writing",
    "documentation",
})
REVIEW_WORK_CATEGORIES: frozenset[str] = frozenset({
    "code_review",
    "infra_review",
    "content_review",
})

_CONTENT_WRITING_CLASSES = frozenset({
    "curriculum", "content-upgrade", "word-cards", "ukrainian-authoring",
    "daily-dojo", "daily-dojo-pack", "killercoda-scenario", "kubedojo-daily",
    "curriculum-renewal", "curriculum-data", "lesson-split-contract", "split-pilot",
    "audio-qualification", "fresh-learner", "activity-contract",
})
_CONTENT_REVIEW_CLASSES = frozenset({
    "source-receipt", "source-verification", "source_verification",
    "curriculum-source-verification", "curriculum_source_verification",
    "ukrainian-review", "curriculum-editorial", "curriculum_editorial",
    "editorial", "editorial_review", "plan-review", "curriculum-plan-review",
    "fresh-plan-review", "content-acceptance", "source-verdict-adjudication",
    "source-adjudication", "source-census", "source-verifier",
    "source-completeness", "source-admission", "lesson-quality",
    "curriculum-review", "curriculum_review", "content_review",
    "pedagogy_review", "prose-editorial", "content-ledger",
    "excerpt-admission", "excerpt-budget", "provenance-audit",
    "kubedojo-acceptance", "research_verification", "content-verification",
})
_CODE_WRITING_CLASSES = frozenset({
    "code", "frontend", "site-frontend", "kubedojo-ux", "product-tooling",
    "stress-tooling", "certification-cli", "evaluation", "dataset-survey",
    "fresh-build-engine", "bounded", "bounded_implementation",
})
_INFRA_CLASSES = frozenset({
    "infra", "infra-backup", "infra-security", "infra-keeper", "infra-observability",
    "dispatcher", "monitor-api", "ci-test-selection", "ci-gate", "release",
    "release-pin", "release-rehearsal", "machinery-maintenance", "cto-helpers",
    "cto-skill", "tooling", "packaging", "storage-generations", "host-iac", "iac",
    "opsec", "secret-inventory", "observability", "routing", "review-routing",
    "review-budget", "review-tooling", "review-calibration", "issue-streams",
    "issue-cards", "github-rate", "context-exclusion", "constrained-resolution",
    "difficulty-gate", "routine_mechanical",
    "fleet-evaluation",
})
_DOCS_CLASSES = frozenset({"docs", "documentation", "docs-rules"})
_RECON_CLASSES = frozenset({
    "readonly_recon", "recon", "scouting", "audit", "triage", "mechanical_classification",
})
_ADVISORY_CLASSES = frozenset({"designated-approval", "advisory", "council", "design"})
_CODE_REVIEW_CLASSES = frozenset({"review", "code-review"})
_INFRA_REPOS = frozenset({"machinery", "infra-private"})
_CONTENT_REPOS = frozenset({"kube-dojo", "kubedojo-labs"})
_CODE_REPOS = frozenset({"public", "hramatka", "ukrainian-llm-eval", "mnq-orb"})
_LEGACY_RECON_RE = re.compile(
    r"(?:^|[-_])(recon|triage|probe|audit|census|digest|survey|check|inspect|scout|"
    r"keytest|bprobe|kkprobe|diag|hostverify|verify|ro)(?:\d|[-_]|$)",
    re.I,
)
_LEGACY_ADVISORY_RE = re.compile(
    r"(?:^|[-_])(council|design|plan|advice|advis|approve|scorecard|editorial|"
    r"confirmation|study|eval|critic)(?:\d|[-_]|$)",
    re.I,
)
_LEGACY_REVIEW_RE = re.compile(r"(?:^|[-_])(review|rev)(?:\d|[-_]|$)", re.I)
_LEGACY_LESSON_RE = re.compile(r"^(?:a1|a2|b1|b2|c1|c2)-", re.I)
_LEGACY_KD_REVIEW_RE = re.compile(r"census|editorial|audit|verify|check|gate", re.I)
_LEGACY_LESSON_REVIEW_RE = re.compile(r"critic|audit|verify|prepass|review", re.I)


def _domain_write_category(repo: str) -> str:
    if repo in _INFRA_REPOS:
        return "infra_engineering"
    if repo in _CONTENT_REPOS:
        return "content_writing"
    return "code_writing"


def work_category(raw: Mapping[str, Any]) -> str:
    """Classify a summary row by the work performed, into the closed ``WORK_CATEGORIES`` set.

    Precedence:
    1. Pre-start refusal (``status == NEVER_STARTED``) -> ``admission_refused`` (even when role is review).
    2. Executed review role (``role == "review"``) -> content / infra / code review.
    3. Explicit non-write classes, research roles, or ``mode == "read-only"`` -> review / advisory / recon
       (never misclassified into deliverable write categories).
    4. Explicit write classes, delivery/commit proof, and bounded legacy task-id conventions.
    Never returns a task id, repository name or free-text label.
    """
    if raw.get("status") == NEVER_STARTED:
        return "admission_refused"

    role = raw.get("role")
    raw_cls = str(raw.get("class") or "unclassified").strip().lower()
    if role == "review":
        if raw_cls.startswith("ukrainian/") or "ukrainian" in raw_cls:
            return "content_review"
        if raw_cls.startswith("infra/"):
            return "infra_review"
        return "code_review"

    research_role = str(raw.get("research_role") or "").strip().lower()
    mode = str(raw.get("mode") or "").strip().lower()

    if raw_cls in _CONTENT_REVIEW_CLASSES:
        return "content_review"
    if raw_cls in _CODE_REVIEW_CLASSES:
        return "code_review"
    if raw_cls in _ADVISORY_CLASSES:
        return "design_and_advisory"
    if raw_cls in _RECON_CLASSES:
        return "recon_and_triage"

    if research_role in {"recon", "scouting", "triage", "classification"}:
        return "recon_and_triage"
    if research_role in {"advisory", "council", "design"}:
        return "design_and_advisory"
    if research_role == "review":
        return "code_review"
    if mode == "read-only":
        return "recon_and_triage"

    if raw_cls in _CONTENT_WRITING_CLASSES:
        return "content_writing"
    if raw_cls in _CODE_WRITING_CLASSES:
        return "code_writing"
    if raw_cls in _INFRA_CLASSES:
        return "infra_engineering"
    if raw_cls in _DOCS_CLASSES:
        return "documentation"

    if raw_cls not in {"unclassified", "other", "unknown", ""}:
        return "other"

    repo = str(raw.get("repo") or "").strip().lower()
    has_delivery = (
        raw.get("implementation") is True
        or research_role == "implementation"
        or bool(raw.get("landing"))
        or bool(raw.get("credited_commits"))
    )
    if has_delivery:
        return _domain_write_category(repo)

    # Bounded legacy fallback for historical rows recorded before mode/research_role were stored.
    tid = str(raw.get("task_id") or "")
    if tid.startswith("turn-kd-"):
        return "content_review" if _LEGACY_KD_REVIEW_RE.search(tid) else "content_writing"
    if tid.lower().startswith("cka") and _LEGACY_KD_REVIEW_RE.search(tid):
        return "content_review"
    if _LEGACY_LESSON_RE.search(tid):
        return "content_review" if _LEGACY_LESSON_REVIEW_RE.search(tid) else "content_writing"
    if _LEGACY_RECON_RE.search(tid):
        return "recon_and_triage"
    if _LEGACY_ADVISORY_RE.search(tid):
        return "design_and_advisory"
    if _LEGACY_REVIEW_RE.search(tid):
        return "code_review"
    if (raw.get("status") in {"no_deliverable", "failed", "crashed", "timeout", "rate_limited", "cancelled"}
            and (repo in _INFRA_REPOS or repo in _CONTENT_REPOS or repo in _CODE_REPOS)):
        return _domain_write_category(repo)
    return "other"

_log = logging.getLogger(__name__)

_REFUSAL_CODES = frozenset(StartRefusal)
_PRE_START_ERRORS = {
    "CLAUDE_ACCOUNT_REFUSED": StartRefusal.ACCOUNT,
    "fallback_adoption_unavailable": StartRefusal.PLACEMENT,
    "settlement_registry_unavailable": StartRefusal.SETUP,
    "task_scratch_unavailable": StartRefusal.SETUP,
    "read_only_scratch_unavailable": StartRefusal.SETUP,
    "output schema binding invalid": StartRefusal.SETUP,
    "read_only_unenforceable": StartRefusal.BOUNDARY,
    "write_boundary_refused": StartRefusal.BOUNDARY,  # no wrapper PID and no exit code: launcher construction
    "review_attempt_refused": StartRefusal.REVIEW_SETUP,
    "MODEL_PAUSED": StartRefusal.HEADROOM,
    "MODEL_HEADROOM": StartRefusal.HEADROOM,
    "MODEL_HEADROOM_USAGE_UNKNOWN": StartRefusal.HEADROOM,
    "MODEL_HEADROOM_MONITOR_UNAVAILABLE": StartRefusal.HEADROOM,
    "MODEL_ROLE_BANNED": StartRefusal.ELIGIBILITY,
    "MODEL_ROLE_REQUIRED": StartRefusal.ELIGIBILITY,
    "MODEL_ROLE_POLICY_INVALID": StartRefusal.ELIGIBILITY,
    "MODEL_ROLE_TRIAL_SHADOW_REQUIRED": StartRefusal.ELIGIBILITY,
}


def start_refusal(record: Mapping[str, Any], counts: tuple[int, int, int]) -> str | None:
    """Use the typed dispatcher reason, or require pre-start evidence from a legacy record."""
    status = record.get("status")
    if any(counts):
        return None
    if "never_started_reason" in record:
        # A modern settlement can rule out a refusal even when its last launch exited 125.
        return record["never_started_reason"] if display_status(record) == NEVER_STARTED else None
    if status != "failed" or record.get("result_sha256") or record.get("resolved_model_known") is True:
        return None

    error = record.get("error")
    code = error.partition(":")[0] if isinstance(error, str) else None
    exit_code = record.get("returncode")
    if exit_code == 125:
        # 125 can also be the provider's exit or a boundary interrupted after launch.
        boundary = record.get("write_boundary" if code == "write_boundary_refused" else "read_only_boundary")
        if (code in ("write_boundary_refused", "agy_read_only_boundary")
                and isinstance(boundary, Mapping) and boundary.get("status") == "refused"):
            return StartRefusal.BOUNDARY
    if code == "agy_model_unavailable":
        return StartRefusal.MODEL_UNAVAILABLE  # the AGY parser proved a clean, zero-turn model selection error
    if exit_code is not None or record.get("provider_pgid") is not None:
        return None
    launch_code = record.get("returncode_reason")
    if launch_code in ("dispatch_fallback_refused", "dispatch_isolation_failed", "worker_spawn_failed"):
        return StartRefusal.PLACEMENT
    if launch_code == "spawn_setup_failed":
        return StartRefusal.SETUP
    if isinstance(error, str) and error.startswith("formal attempt filesystem boundary refused: prepare:"):
        return StartRefusal.BOUNDARY
    return _PRE_START_ERRORS.get(code) if code is not None else None


def label(value: object, default: str = "unknown") -> str:
    if isinstance(value, str) and _LABEL.fullmatch(value) and ".." not in value:
        return value
    return default


def model_label(value: object, default: str = "unknown") -> str:
    """A model id, including a catalog id that contains one slash."""
    if isinstance(value, str) and _MODEL_LABEL.fullmatch(value) and ".." not in value:
        return value
    return default


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value < 0:
        return None
    return float(value)


def timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).astimezone(UTC)
    except (ValueError, OverflowError):  # unparseable, or outside the datetime range once moved to UTC
        return None


def tokens(usage: object) -> tuple[tuple[int, int, int], bool]:
    """Normalize fresh input, cache reads and output, and say whether all three are known."""
    if not isinstance(usage, Mapping):
        return (0, 0, 0), False

    valid = True

    def n(mapping: Mapping[str, Any], key: str, *, optional: bool = False) -> int:
        nonlocal valid
        value = mapping.get(key, 0 if optional else None)
        if _count_value(value):
            return cast(int, value)
        valid = False
        return 0

    u = usage
    if "cache_read_input_tokens" in u:  # Claude
        counts = (n(u, "input_tokens") + n(u, "cache_creation_input_tokens", optional=True),
                  n(u, "cache_read_input_tokens"), n(u, "output_tokens"))
    elif "cached_input_tokens" in u:  # Codex: input includes cache reads, output includes reasoning
        fresh, cached = n(u, "input_tokens"), n(u, "cached_input_tokens")
        counts = (max(0, fresh - cached), cached, n(u, "output_tokens"))
        valid = valid and fresh >= cached
    elif "inputTokens" in u:  # Cursor
        counts = (n(u, "inputTokens") + n(u, "cacheWriteTokens"), n(u, "cacheReadTokens"),
                  n(u, "outputTokens") + n(u, "reasoningTokens", optional=True))
    elif "cache_read_tokens" in u:  # AGY
        counts = (n(u, "input_tokens"), n(u, "cache_read_tokens"),
                  n(u, "output_tokens") + n(u, "thinking_tokens", optional=True))
    elif isinstance(cache := u.get("cache"), Mapping):  # OpenCode
        counts = (n(u, "input") + n(cache, "write", optional=True), n(cache, "read"),
                  n(u, "output") + n(u, "reasoning", optional=True))
    elif u and all(isinstance(m, Mapping) and "cacheReadInputTokens" in m for m in u.values()):  # Grok: one entry per model
        counts = (sum(n(m, "inputTokens") + n(m, "cacheCreationInputTokens", optional=True) for m in u.values()),
                  sum(n(m, "cacheReadInputTokens") for m in u.values()), sum(n(m, "outputTokens") for m in u.values()))
    else:
        return (0, 0, 0), False
    if not all(_count_value(value) for value in counts):
        return (0, 0, 0), False
    return counts, valid


def _model_catalog_stat_key() -> tuple[Any, ...] | None:
    try:
        return config_cache_key("model_catalog.yaml")
    except Exception:
        return None


class _StatValidatedCatalogReading:
    """Stat-validated cached reading of ``model_catalog.yaml`` with ``cache_clear()`` support.

    Within one collection on unchanged files every statistics consumer shares one reading (or
    ``None`` if unreadable). As soon as ``model_catalog.yaml`` or its runtime override changes
    or is removed on disk, the stat key changes and the cache invalidates automatically without
    restarting the Monitor API process.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._local = threading.local()
        self._has_value = False
        self._stat_key: tuple[Any, ...] | None = None
        self._value: dict[str, Any] | None = None
        self._epoch = 0
        # Negative epochs are disjoint from shared stat-validated epochs (>= 0), so a pinned
        # fresh collection never collides with unpinned live-reload callers or concurrent collects.
        self._pin_epoch = 0

    def _pinned(self) -> tuple[int | None, dict[str, Any] | None] | None:
        if getattr(self._local, "depth", 0) <= 0:
            return None
        if not getattr(self._local, "resolved", False):
            epoch, reading = self._resolve_for_pin(fresh=bool(getattr(self._local, "fresh", False)))
            self._local.epoch = epoch
            self._local.reading = reading
            self._local.resolved = True
        return cast(tuple[int | None, dict[str, Any] | None], (self._local.epoch, self._local.reading))

    def _resolve_for_pin(self, *, fresh: bool) -> tuple[int | None, dict[str, Any] | None]:
        if fresh:
            # load_model_catalog() stat-validates via config_cache_key and never caches errors,
            # so a collection revalidates on disk edits without clearing the process-wide cache.
            try:
                reading: dict[str, Any] | None = load_model_catalog()
            except Exception:  # no catalog: models are stored as recorded
                reading = None
            with self._lock:
                self._pin_epoch -= 1
                return self._pin_epoch, reading
        stat_key = _model_catalog_stat_key()
        with self._lock:
            if self._has_value and stat_key is not None and stat_key == self._stat_key:
                return self._epoch, self._value
        try:
            reading = load_model_catalog()
        except Exception:  # no catalog: models are stored as recorded
            reading = None
        with self._lock:
            if self._stat_key is not None and stat_key != self._stat_key:
                self._epoch += 1
            if stat_key is not None:
                self._has_value = True
                self._stat_key = stat_key
                self._value = reading
                return self._epoch, reading
            self._has_value = False
            self._stat_key = None
            self._value = None
            self._epoch += 1
            return None, reading

    @contextmanager
    def pin(self, *, fresh: bool = False) -> Iterator[None]:
        """Pin one catalog reading and epoch in thread-local storage for a batch operation.

        Re-entrant on the same thread so inner readers share the outer collection's pin without
        repeating ``config_cache_key`` stat checks or racing with concurrent collections. With
        ``fresh=False`` the pin resolves lazily on first catalog lookup so missing or empty
        ledgers never pay a cold YAML parse; with ``fresh=True`` it resolves eagerly at entry.
        """
        if model_catalog_reading is not self:
            yield
            return
        depth = getattr(self._local, "depth", 0)
        if depth > 0:
            self._local.depth = depth + 1
            try:
                yield
            finally:
                self._local.depth = depth
            return
        if fresh:
            epoch, reading = self._resolve_for_pin(fresh=True)
            self._local.epoch = epoch
            self._local.reading = reading
            self._local.resolved = True
        else:
            self._local.epoch = None
            self._local.reading = None
            self._local.resolved = False
        self._local.fresh = fresh
        self._local.depth = 1
        try:
            yield
        finally:
            self._local.depth = 0
            self._local.fresh = False
            self._local.resolved = False
            self._local.epoch = None
            self._local.reading = None

    def current_epoch(self) -> int | None:
        """Return the current reading epoch, bumping it if the catalog files changed on disk."""
        if model_catalog_reading is not self:
            return None
        pinned = self._pinned()
        if pinned is not None:
            return pinned[0]
        stat_key = _model_catalog_stat_key()
        with self._lock:
            if stat_key is None:
                if self._has_value:
                    self._has_value = False
                    self._stat_key = None
                    self._value = None
                    self._epoch += 1
                return None
            if self._has_value and stat_key != self._stat_key:
                self._has_value = False
                self._stat_key = None
                self._value = None
                self._epoch += 1
            return self._epoch

    def __call__(self) -> dict[str, Any] | None:
        pinned = self._pinned()
        if pinned is not None:
            return pinned[1]
        stat_key = _model_catalog_stat_key()
        with self._lock:
            if self._has_value and stat_key is not None and stat_key == self._stat_key:
                return self._value
        try:
            reading: dict[str, Any] | None = load_model_catalog()
        except Exception:  # no catalog: models are stored as recorded
            reading = None
        with self._lock:
            if self._stat_key is not None and stat_key != self._stat_key:
                self._epoch += 1
            if stat_key is not None:
                self._has_value = True
                self._stat_key = stat_key
                self._value = reading
            else:
                self._has_value = False
                self._stat_key = None
                self._value = None
                self._epoch += 1
        return reading

    def reading_for_epoch(self, epoch: int) -> dict[str, Any] | None:
        """Return the catalog reading already validated for ``epoch``, loading once if unpopulated."""
        pinned = self._pinned()
        if pinned is not None:
            return pinned[1]
        with self._lock:
            if self._has_value and self._epoch == epoch:
                return self._value
        return self()

    def cache_clear(self) -> None:
        with self._lock:
            self._has_value = False
            self._stat_key = None
            self._value = None
            self._epoch += 1


model_catalog_reading = _StatValidatedCatalogReading()


def catalog_reading_epoch() -> int | None:
    """Return a cache epoch that advances on ``model_catalog.yaml`` edits, removals, or ``refresh_readings``."""
    return model_catalog_reading.current_epoch() if isinstance(model_catalog_reading, _StatValidatedCatalogReading) else None


@contextmanager
def pinned_catalog_reading(*, fresh: bool = False) -> Iterator[None]:
    """Pin one model-catalog reading for the current thread across a batch scan or collection.

    With ``fresh=True``, reads ``model_catalog.yaml`` afresh once and assigns a thread-isolated
    epoch so concurrent collections never clobber each other or issue per-row stat checks.
    """
    if isinstance(model_catalog_reading, _StatValidatedCatalogReading):
        with model_catalog_reading.pin(fresh=fresh):
            yield
        return
    yield


def current_catalog_model_ids(catalog: Mapping[str, Any] | None) -> frozenset[str] | None:
    """Non-retired catalog IDs for display, or None when the catalog is unavailable."""
    if catalog is None:
        return None
    return frozenset(model_id for model_id, info in catalog["models"].items()
                     if info.get("lifecycle") != "retired" and model_label(model_id, ""))


@lru_cache(maxsize=256)
def _retired_subscription_model_for(epoch: int, value: str) -> bool:
    if _RETIRED_SUBSCRIPTION_MODEL.search(value):
        return True
    catalog = (
        model_catalog_reading.reading_for_epoch(epoch)
        if isinstance(model_catalog_reading, _StatValidatedCatalogReading)
        else model_catalog_reading()
    )
    return bool(_RETIRED_SUBSCRIPTION_MODEL.search(_model_id_with_catalog(value, catalog)))


class _RetiredSubscriptionModelCache:
    """Epoch-validated cache for ``retired_subscription_model`` preserving ``cache_clear()``."""

    def __call__(self, value: str) -> bool:
        if _RETIRED_SUBSCRIPTION_MODEL.search(value):
            return True
        epoch = catalog_reading_epoch()
        if epoch is None:
            return bool(_RETIRED_SUBSCRIPTION_MODEL.search(model_id(value)))
        return _retired_subscription_model_for(epoch, value)

    def cache_clear(self) -> None:
        _retired_subscription_model_for.cache_clear()


retired_subscription_model = _RetiredSubscriptionModelCache()


def _spelling(raw: object) -> str:
    """A model spelling without its bracketed context suffix (``claude-opus-5-6[1m]``)."""
    return raw.split("[", 1)[0].strip() if isinstance(raw, str) else ""


def _model_id_with_catalog(raw: object, catalog: dict[str, Any] | None) -> str:
    spelling = _spelling(raw)
    if not spelling:
        return "unknown"
    displayed = canonical_cursor_model(spelling)
    if displayed:
        spelling = displayed
    if catalog is not None and (matched := canonical_model_id(spelling, catalog)):
        return model_label(matched)
    return model_label(spelling)


def model_id(raw: object) -> str:
    """The catalog id a spelling names, else the spelling itself; never a family or a guessed version.

    A bare harness alias (``opus``) names no version, so it stays ``opus``. A Cursor display name maps through
    ``canonical_cursor_model`` first, and only for the spellings that function admits. The catalog match runs on
    the raw spelling: a harness prefix (``deepseek-direct/deepseek-v4-flash``) or a catalog id that itself
    contains a slash (``kimi-code/k3-256k``) used to die in the label grammar and be stored as ``unknown``.
    """
    return _model_id_with_catalog(raw, model_catalog_reading())


def concrete_model(record: Mapping[str, Any]) -> str:
    """The provider-observed model when the runtime attested one, else the requested model's catalog id.

    The attested spelling goes through ``model_id`` directly. A display name the label grammar would reject
    (a space, or one slash) is still a catalog id when the map admits it, and stays ``unknown`` when it does not.
    The requested model is not a fallback for an attestation the catalog does not name.
    """
    if record.get("resolved_model_known") is True:
        return model_id(record.get("resolved_model"))
    return model_id(record.get("model"))


def _options(record: Mapping[str, Any]) -> Mapping[str, Any]:
    options = record.get("options")
    return options if isinstance(options, Mapping) else {}


def variant_effort(raw: object) -> str | None:
    """The suffix of a catalog model selector, such as ``gemini-4-neon-medium``."""
    spelling = _spelling(raw).lower()
    match = _EFFORT_SUFFIX.search(spelling)
    if match and model_id(spelling) not in {spelling, "unknown"}:
        return match.group(1)
    return None


# Harnesses that pass an explicit effort flag separately from the model selector.
# For OpenCode, Model Stats uses the requested flag effort only for a matching SubQ Savant attestation.
# DeepSeek routes pass the requested effort via --variant, or use the endpoint default when omitted.
_EFFORT_FLAG_AGENTS = frozenset({"claude", "codex", "grok", "muse"})


def _newest_claude_id(family: str) -> str | None:
    """The concrete model a native Claude alias names in the current catalog reading."""
    catalog = model_catalog_reading()
    models = catalog.get("models") if isinstance(catalog, Mapping) else None
    if not isinstance(models, Mapping):
        return None
    prefix = f"claude-{family}-"

    def version(mid: str) -> tuple[int, ...]:
        return tuple(int(part) for part in mid[len(prefix):].split("-") if part.isdigit())

    ids = [
        mid
        for mid, info in models.items()
        if isinstance(mid, str)
        and mid.startswith(prefix)
        and isinstance(info, Mapping)
        and info.get("family") == "anthropic"
    ]
    return max(ids, key=version) if ids else None


def _uses_effort_flag(record: Mapping[str, Any]) -> bool:
    raw_agent = record.get("agent")
    if not isinstance(raw_agent, str):
        return False
    agent = raw_agent.strip().lower()
    if agent in _EFFORT_FLAG_AGENTS:
        return True
    if agent == "opencode":
        provider = record.get("provider") if record.get("provider") is not None else _options(record).get("provider")
        return isinstance(provider, str) and provider.strip().lower() == "subq"
    return False


def _observed_matches_request(record: Mapping[str, Any], observed_id: str, requested_id: str) -> bool:
    if requested_id == "unknown" or observed_id.casefold() in NATIVE_ALIASES:
        return False
    if observed_id == requested_id:
        return True
    raw_agent = record.get("agent")
    if isinstance(raw_agent, str) and raw_agent.strip().lower() == "claude":
        alias = requested_id.casefold()
        if alias in NATIVE_ALIASES:
            target = _newest_claude_id(alias)
            return target is not None and observed_id == target
    return False


def effective_effort(record: Mapping[str, Any]) -> str:
    """Use the runtime selector when observed, then a matching selector or verified flag effort."""
    observed_known = record.get("resolved_model_known") is True
    observed = _spelling(record.get("resolved_model")) if observed_known else ""
    requested = record.get("model")
    if level := variant_effort(observed):
        return level
    if observed_known:
        observed_id = model_id(observed)
        if observed_id.casefold() in {"unknown", "unrecognized"}:
            return UNSET
        requested_id = model_id(requested)
        req_level = variant_effort(requested)
        if req_level is not None:
            # A mapped Cursor display name (such as "Grok 4.7 256K High") carries the variant as a
            # trailing space-separated word rather than a hyphen suffix; any other bare attestation
            # or a different attested model never inherits the requested selector's effort.
            if (canonical_cursor_model(observed) != observed and observed_id == requested_id
                    and re.search(rf"[ \t]{re.escape(req_level)}\Z", observed, re.ASCII | re.IGNORECASE)):
                return req_level
            return UNSET
        # Require positive evidence before inheriting a request effort flag on an attested run:
        # the harness must pass a separate effort flag and the attested model must match the request.
        if not (_uses_effort_flag(record) and _observed_matches_request(record, observed_id, requested_id)):
            return UNSET
    elif level := variant_effort(requested):
        return level
    options = _options(record)
    for value in (record.get("effort"), options.get("effort")):
        if isinstance(value, str) and value.strip():
            return label(value.strip().lower())
    return UNSET


def comparison_effort(value: object) -> str:
    """A recorded effort level, or the common bucket for unreported and invalid levels."""
    effort = value.strip().lower() if isinstance(value, str) else ""
    return effort if VARIANT_SUFFIX.fullmatch(effort) else UNKNOWN_EFFORT


def _review_flags(record: Mapping[str, Any]) -> dict[str, Any]:
    """Copy of ``record`` whose empty review flags are filled from its options.

    Precedence for each :data:`REVIEW_TASK_FLAG_FIELDS` name is a non-empty top-level value,
    then the same key on options. ``review_risk`` also accepts ``options.risk`` when
    ``options.review_risk`` is empty. A present null is empty: ``dict.get``'s default is not.
    """
    subject = dict(record)
    options = _options(record)
    for name in REVIEW_TASK_FLAG_FIELDS:
        if subject.get(name) in (None, False, "", []):
            value = options.get(name)
            if value in (None, False, "", []) and name == "review_risk":
                value = options.get("risk")
            if value not in (None, False, "", []):
                subject[name] = value
    return subject


def _typed_review(record: Mapping[str, Any]) -> bool:
    """Whether ``review_typed`` types this task, including a flag stored only on its options."""
    return review_typed(_review_flags(record))


def _validated_review(review: Mapping[str, Any] | None) -> bool:
    """A parsed verdict is review evidence. An unparsed or missing reply is not."""
    if not isinstance(review, Mapping):
        return False
    verdict = review.get("verdict")
    return isinstance(verdict, str) and verdict in VERDICTS[:3]


def role_of(record: Mapping[str, Any], review: Mapping[str, Any] | None = None) -> str:
    """Review only when the dispatch classifier types the task, or its reply is a validated review.

    Read-only mode and a task id that contains ``review`` are not a review. A validated reply
    is review evidence on its own, whichever mode the record has. ``review`` is the parsed
    reply from :func:`_review`, when the caller has one.
    """
    if _typed_review(record) or _validated_review(review):
        return "review"
    return "write"


@lru_cache(maxsize=1)
def _fleet_repo_visibility() -> tuple[frozenset[str], dict[str, str], str | None]:
    """(public_keys, github_slug_to_key, default_key); fail closed to empty when unreadable."""
    try:
        repos = load_fleet_repos()
    except Exception:  # fail closed: an unreadable repo catalog admits no reply samples
        return frozenset(), {}, None
    public_keys = frozenset(key for key, repo in repos.items() if repo.role.startswith("public-"))
    by_github = repository_keys(repos)
    default_key = next((key for key, repo in repos.items() if repo.default), None)
    return public_keys, by_github, default_key


@lru_cache(maxsize=1)
def _visibility_registry() -> Mapping[str, FleetRepo] | None:
    """The fleet registry for row visibility; None when unreadable, so every row is private (fail closed)."""
    try:
        return load_fleet_repos()
    except Exception:
        return None


def _public_data_classes_from(catalog: Mapping[str, Any] | None) -> frozenset[str]:
    models = catalog.get("models") if isinstance(catalog, Mapping) else None
    if not isinstance(models, Mapping):
        return frozenset()
    admitted: set[str] = set()
    for info in models.values():
        classes = info.get("data_classes") if isinstance(info, Mapping) else None
        if isinstance(classes, Mapping):
            admitted.update(
                name for name, allowed in classes.items()
                if isinstance(name, str) and allowed is True
            )
    return frozenset(admitted)


def _compute_public_data_classes() -> frozenset[str]:
    return _public_data_classes_from(model_catalog_reading())


@lru_cache(maxsize=8)
def _public_data_classes_for(epoch: int) -> frozenset[str]:
    catalog = (
        model_catalog_reading.reading_for_epoch(epoch)
        if isinstance(model_catalog_reading, _StatValidatedCatalogReading)
        else model_catalog_reading()
    )
    return _public_data_classes_from(catalog)


class _PublicDataClassesCache:
    """Exact catalogued public data classes (``store: true``), stat-validated against ``model_catalog.yaml``."""

    def __call__(self) -> frozenset[str]:
        epoch = catalog_reading_epoch()
        if epoch is None:
            return _compute_public_data_classes()
        return _public_data_classes_for(epoch)

    def cache_clear(self) -> None:
        _public_data_classes_for.cache_clear()


_public_data_classes = _PublicDataClassesCache()


def _repo_is_public(repo: object) -> bool:
    public_keys, _, _ = _fleet_repo_visibility()
    return isinstance(repo, str) and repo in public_keys


def _record_allows_sample(record: Mapping[str, Any]) -> bool:
    """Whether a failing reply from ``record`` may give a bounded stats sample (exact allowlists, fail closed)."""
    public_keys, by_github, default_key = _fleet_repo_visibility()
    if not public_keys:
        return False
    options = _options(record)
    declared_repos = [value for value in (record.get("repo"), options.get("repo")) if value is not None]
    resolved_repo: str | None = None
    for value in declared_repos:
        if not isinstance(value, str) or value not in public_keys:
            return False
        if resolved_repo is not None and value != resolved_repo:
            return False
        resolved_repo = value
    slugs = [
        value for value in (
            record.get("repository"), record.get("repository_id"),
            options.get("repository"), options.get("repository_id"),
        )
        if value is not None
    ]
    for slug in slugs:
        if not isinstance(slug, str) or not slug.isascii():
            return False
        slug_key = by_github.get(slug.strip().lower())
        if slug_key is None or slug_key not in public_keys:
            return False
        if resolved_repo is not None and slug_key != resolved_repo:
            return False
        resolved_repo = slug_key
    if resolved_repo is None and default_key not in public_keys:
        return False
    declared_classes = [value for value in (record.get("data_class"), options.get("data_class")) if value is not None]
    if declared_classes:
        public_classes = _public_data_classes()
        if not public_classes:
            return False
        first_class: str | None = None
        for value in declared_classes:
            if not isinstance(value, str) or value not in public_classes:
                return False
            if first_class is not None and value != first_class:
                return False
            first_class = value
    return True


def _needs_escape(ch: str) -> bool:
    return ch in _NAMED_ESCAPES or unicodedata.category(ch) in _ESCAPE_CATEGORIES


def _escape_char(ch: str) -> str:
    if ch in _NAMED_ESCAPES:
        return _NAMED_ESCAPES[ch]
    code = ord(ch)
    if code < 0x100:
        return f"\\x{code:02x}"
    if code < 0x10000:
        return f"\\u{code:04x}"
    return f"\\U{code:08x}"


def _escape_sample(prefix: str) -> str:
    parts: list[str] = []
    used = 0
    for ch in prefix:
        piece = _escape_char(ch) if _needs_escape(ch) else ch
        if used + len(piece) > MAX_SAMPLE_CHARS:
            break
        parts.append(piece)
        used += len(piece)
    return "".join(parts)


def _sample_text_cleared(text: str) -> bool:
    """Reject samples carrying OPSEC tokens (paths, IPs, emails, SSH) or secret/credential patterns."""
    return not scan_text(text) and redact_text(text) == text


def _sample(raw: bytes) -> str | None:
    """First ``MAX_SAMPLE_CHARS`` escaped characters of a failing reply when cleared for stats, else None.

    The scans run over the whole reply as read, never the cut prefix alone: a credential or host detail that starts
    in the prefix and ends past the cut is found in full, and any match that starts in the prefix withholds it.
    """
    if len(raw) > MAX_SAMPLE_SCAN_BYTES:
        return None
    text = raw.decode("utf-8", errors="replace")
    prefix = text[:MAX_SAMPLE_CHARS]
    redacted = redact_text(text) or ""
    if any(finding.start < len(prefix) for finding in scan_text(text)) or redacted[:len(prefix)] != prefix:
        return None
    escaped = _escape_sample(prefix)
    return escaped if _sample_text_cleared(prefix) and _sample_text_cleared(escaped) else None


def _unparsed(reason: str, sample: str | None = None) -> dict[str, Any]:
    return {"verdict": "unparsed", "priorities": None, "unparsed_reason": reason, "unparsed_sample": sample}


def _sidecar_path(path: Path, record: Mapping[str, Any]) -> Path | None:
    """Derive the owning ``.result`` sidecar from ``path.stem`` and reject conflicting/malformed declarations."""
    expected_name = f"{path.stem}.result"
    declared = record.get("result_file")
    if declared is not None:
        if not isinstance(declared, str) or not declared.endswith(".result"):
            return None
        declared_name = Path(declared).name
        if declared_name != expected_name:
            task_id = record.get("task_id")
            stamped_archive = (
                isinstance(task_id, str)
                and path.stem.startswith(f"{task_id}.")
                and path.stem.endswith(".archived")
                and declared_name == f"{task_id}.result"
            )
            if not stamped_archive:
                return None
    return path.with_name(expected_name)


def _result(path: Path, record: Mapping[str, Any]) -> dict[str, Any]:
    """Verdict and finding priorities from the record's bound ``.result`` sidecar, or a typed unparsed cause.

    Only a regular file, opened without following a link, whose bytes match the record's ``result_sha256`` (when
    declared) is a result. Anything else (absent, a symlink, directory, socket or FIFO, unreadable, replaced bytes)
    is ``missing_result`` with no sample. A file past ``MAX_RESULT_BYTES`` is not read whole: ``too_big``, no sample.
    """
    sidecar = _sidecar_path(path, record)
    expected = record.get("result_sha256")
    if sidecar is None or (expected is not None and not (isinstance(expected, str) and _SHA256.fullmatch(expected))):
        return _unparsed("missing_result")
    try:
        fd = os.open(sidecar, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError:
        return _unparsed("missing_result")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return _unparsed("missing_result")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(MAX_RESULT_BYTES + 1)
    except OSError:
        return _unparsed("missing_result")
    finally:
        os.close(fd)
    if len(raw) > MAX_RESULT_BYTES:
        return _unparsed("too_big")
    if expected is not None and hashlib.sha256(raw).hexdigest() != expected:
        return _unparsed("missing_result")
    return review_summary(raw, allow_sample=_record_allows_sample(record),
                          allow_markdown=record.get("require_review_verdict") is not True)


def _recorded_review(verdict: object) -> dict[str, Any] | None:
    """A structured verdict record does not attest a findings count."""
    try:
        return {"verdict": _RECORDED_VERDICTS[normalize_verdict(verdict)], "priorities": None}
    except ReviewPublicationError:
        return None


def path_digest(path: str) -> str:
    """The stored form of a finding's repository-relative path: equal paths compare equal, the path never shows."""
    return hashlib.sha256(path.encode("utf-8", "surrogateescape")).hexdigest()[:16]


def review_summary(raw: bytes, *, allow_sample: bool = False, allow_markdown: bool = False) -> dict[str, Any]:
    """Read structured review output through the review contract, retaining only counts, verdict, or parse cause.

    A ``code-review-findings.v1`` reply also keeps the path digest of each blocking (P0-P1) finding's location, so
    the statistics can tell whether the author's next commits touched that file.
    """
    def fail(reason: str) -> dict[str, Any]:
        return _unparsed(reason, _sample(raw) if allow_sample else None)

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return fail("bad_format")
    try:
        payload = parse_reviewer_json(text)
    except ContractError as exc:
        if allow_markdown and str(exc).startswith((
            "non_json_or_chatter:", "review_envelope_invalid_headers", "review_envelope_requires_one_json_block",
            "review_envelope_invalid_json_fence",
        )):
            # The existing recorder checks visibility and refuses conflicting
            # tokens or malformed findings blocks in historical text replies.
            from lu_machinery.review import record_cf_verdict  # noqa: PLC0415  The recorder also loads these rows.

            try:
                if not unsupported_verdict_tokens(text):
                    recorded_verdict = record_cf_verdict.normalize_verdict(text)
                    return {"verdict": _RECORDED_VERDICTS[recorded_verdict], "priorities": None}
            except (record_cf_verdict.RecordError, ValueError, RecursionError):
                pass
        reason = "bad_fields" if str(exc).startswith(_FIELD_CONTRACT_ERRORS) else "bad_format"
        return fail(reason)
    except (ValueError, RecursionError, TypeError):
        return fail("bad_format")
    try:
        envelope = text.lstrip(" \t\r\n").startswith("VERDICT:")
        if declares_incomplete_review(text if envelope else "", findings_payloads=(payload,)):
            return fail("bad_fields")
        if payload.get("schema_version") == SCHEMA_VERSION:
            decision, evidence = checked_findings_payload(payload)
            counts = Counter(finding.priority for finding in evidence.findings)
            # From the same findings as the counts, so the reader's check (one path per P0-P1 finding) always holds.
            paths = sorted(path_digest(finding.path) for finding in evidence.findings
                           if finding.priority in BLOCKING_PRIORITIES)
            raw_findings_val = payload.get("findings")
            raw_findings: list[Any] = raw_findings_val if isinstance(raw_findings_val, list) else []
            blocking_raw = [
                f for f in raw_findings
                if isinstance(f, Mapping) and f.get("priority") in BLOCKING_PRIORITIES
            ]
            blocking_with_fix = sum(
                1 for f in blocking_raw
                if isinstance((fix := f.get("smallest_fix")), str) and bool(fix.strip())
            )
            result: dict[str, Any] = {
                "verdict": _RECORDED_VERDICTS[decision],
                "priorities": dict(counts),
                "blocking_paths": paths,
            }
            if blocking_raw:
                result["blocking_total"] = len(blocking_raw)
                result["blocking_with_fix"] = blocking_with_fix
            return result
        if "verdict" in payload and "overall" not in payload and "schema_version" not in payload:
            recorded = _recorded_review(payload["verdict"])
            return recorded if recorded is not None else fail("bad_fields")
    except (ContractError, ReviewPublicationError, ValueError, RecursionError, TypeError, KeyError):
        return fail("bad_fields")
    # Older dispatches also recorded the unversioned correctness and priority fields.
    if "schema_version" in payload:
        return fail("bad_fields")
    overall = payload.get("overall")
    verdict = overall.get("correctness") if isinstance(overall, dict) else None
    findings = payload.get("findings", [])
    if verdict not in VERDICTS[:3] or not isinstance(findings, list) or not all(
            isinstance(finding, dict) and finding.get("priority") in PRIORITIES for finding in findings):
        return fail("bad_fields")
    priorities = Counter(finding["priority"] for finding in findings)
    return {"verdict": verdict, "priorities": dict(sorted(priorities.items()))}


def _review(path: Path, record: Mapping[str, Any]) -> dict[str, Any]:
    reply = _result(path, record)
    if reply["verdict"] != "unparsed":
        return reply
    return _recorded_review(record.get("verdict")) or reply


def _reading(value: object) -> dict[str, float] | str:
    pct = _number(value.get("remaining_pct")) if isinstance(value, Mapping) else None
    return {"remaining_pct": pct} if pct is not None and pct <= 100 else "unknown"


def _allowance(record: Mapping[str, Any]) -> dict[str, Any] | None:
    block = record.get("allowance")
    if not isinstance(block, Mapping):
        return None
    pool = block.get("pool")
    return {"pool": pool if pool in POOLS else None, "start": _reading(block.get("start")),
            "finish": _reading(block.get("finish"))}


def _landing(record: Mapping[str, Any]) -> dict[str, Any] | None:
    """The merged delivery the dispatcher observed for this task (``delivery_pr``), PR number and SHA only."""
    sha = record.get("delivery_merge_sha")
    pr = str(record.get("delivery_pr") or "").rpartition("#")[2]
    # merged_delivery proves a merge into the task's base; only a main-based task's merge is a landing.
    if record.get("worktree_base_ref", "origin/main") not in ("origin/main", "main"):
        return None
    if not isinstance(sha, str) or not _SHA.fullmatch(sha) or not pr.isdigit():
        return None
    return {"pr": int(pr), "merge_sha": sha}


def valid_task_id(value: object) -> bool:
    """Whether ``value`` is a dispatcher task id; any other value is never stored, so no free text enters a row."""
    return isinstance(value, str) and _TASK_ID.match(value) is not None and ".." not in value


def _iso(value: object) -> str | None:
    moment = timestamp(value)
    return moment.isoformat() if moment else None


def _no_deliverable_cause(record: Mapping[str, Any]) -> str | None:
    """Retain the stated cause category, dropping free text such as a list of paths."""
    reason = record.get("no_deliverable_reason") or record.get("error")
    if not isinstance(reason, str) or not reason.strip():
        return None
    code = re.sub(r"[-\s]+", "_", reason.partition(":")[0].strip().casefold())
    if code in {"scope_breaker", "scope_breaker_stop"}:
        return "scope_breaker_stop"
    if code in {"deadline", "hard_deadline", "deadline_exceeded", "process_deadline_exceeded"}:
        return "deadline"
    if code in NO_DELIVERABLE_CAUSES:
        return code
    return "other"


def summary_row(path: Path, record: Mapping[str, Any], source_mtime_ns: int | None = None) -> dict[str, Any] | None:
    """The summary row of a settled task record, or None for an active or foreign record or an invalid task id.

    ``source_mtime_ns`` is the record file's modification time when it was read: of two rows for one task id, the
    one from the later record version is the current one.
    """
    task_id = record.get("task_id")
    status = record.get("status")
    if not valid_task_id(task_id) or not isinstance(status, str) or status in ACTIVE:
        return None
    counts, usage_known = tokens(record.get("usage"))
    refusal = start_refusal(record, counts)
    options = _options(record)
    # One resolved copy drives typing, class, PR association and reply parsing. A typed review
    # that did not finish has no reply to read. Any other settled task is read once, so a legacy
    # record keeps review attribution only when the reply validates, in either mode.
    resolved = _review_flags(record)
    typed = review_typed(resolved)
    reading = None if refusal or (typed and status != "done") else _review(path, resolved)
    role = role_of(resolved, reading)
    if role == "review":
        task_class = (f"{label(resolved.get('review_profile'), 'code')}/"
                      f"{label(resolved.get('review_risk'))}")
    else:
        task_class = label(record.get("research_task_family"), "unclassified")
    pr = resolved.get("pr")
    head = record.get("pinned_head") or options.get("pinned_head") or record.get("worktree_base_ref")
    author = resolved.get("review_author_model")
    raw_repo = record.get("repo") if record.get("repo") is not None else options.get("repo")
    repo = "public" if raw_repo is None else label(raw_repo, "unknown")
    raw_class = record.get("data_class") if record.get("data_class") is not None else options.get("data_class")
    repository = record.get("repository")
    fresh, cached, output = counts
    # Terminal status still decides whether a verdict is stored. A review that is typed, or
    # whose reply validated, is not reported as missing review evidence.
    review = reading if role == "review" and not refusal and status == "done" else None
    return {
        "schema": ROW_SCHEMA,
        "task_id": task_id,
        "harness": label(record.get("agent")),
        "model": concrete_model(record),
        "effort": effective_effort(record),
        "role": role,
        "class": task_class,
        "status": NEVER_STARTED if refusal else label(status, "other"),
        "counts_as_lost": counts_as_lost_work(record, record_path=path),
        "never_started_reason": refusal,
        "no_deliverable_cause": _no_deliverable_cause(record) if status == "no_deliverable" and not refusal else None,
        "started_at": _iso(record.get("started_at")),
        "finished_at": _iso(record.get("finished_at")),
        "duration_s": _number(record.get("duration_s")),
        "tokens": {"fresh_input": fresh, "cached_input": cached, "output": output},
        "usage_known": usage_known or refusal is not None,
        "mode": label(record.get("mode")),
        "research_role": label(record.get("research_role")) if record.get("research_role") is not None else None,
        "implementation": role == "write" and record.get("mode") == "workspace-write"
        and record.get("research_role") == "implementation",
        "allowance": None if refusal else _allowance(record),
        "review": review,
        "repo": repo,
        # Classified from the raw record before ``repo`` defaults to "public" or a conflicting declaration is
        # dropped (one classifier with the telemetry events): the shared /metrics reads only "public" rows.
        "visibility": record_visibility(record, _visibility_registry() or {}),
        # The GitHub owner/name the task ran on, so a reader can bind a publication without a fleet catalog.
        "repository": repository if isinstance(repository, str) and REPOSITORY_SLUG.fullmatch(repository) else None,
        "data_class": None if raw_class is None else label(raw_class),
        "pr": int(pr) if isinstance(pr, int | str) and not isinstance(pr, bool) and str(pr).isdigit() else None,
        "pinned_head": head if isinstance(head, str) and _SHA.fullmatch(head) else None,
        "author_model": model_id(author) if author else None,
        "landing": _landing(record),
        # Settlement attribution (#1615): the dispatcher-computed commits this run wrote, bound to the run and to
        # the model the runtime observed. A reader credits a commit only from a row that carries all of them.
        "run_nonce": run_nonce if isinstance(run_nonce := record.get("run_nonce"), str)
        and _RUN_NONCE.fullmatch(run_nonce) else None,
        "resolved_model_known": record.get("resolved_model_known") is True,
        "resolved_model": model_id(record.get("resolved_model")) if record.get("resolved_model_known") is True
        else None,
        "credited_commits": _credited(record.get("credited_commits")),
        "source_mtime_ns": source_mtime_ns,
    }


def _credited(value: object) -> list[str] | None:
    """A dispatcher-computed credited set, sorted; anything but a list of full SHAs is no set at all."""
    if not isinstance(value, list) or not all(isinstance(sha, str) and _SHA.fullmatch(sha) for sha in value):
        return None
    return sorted(set(value))


def rows_path(batch_state_dir: Path) -> Path:
    return batch_state_dir / ROWS_DIR / ROWS_FILE


# A settlement never waits longer than this for the rows lock; the backfill repairs a row it skipped.
SETTLEMENT_LOCK_WAIT_S = 5.0
_LOCK_POLL_S = 0.05
# Rows a backfill writes per hold of the lock: it re-reads each one's sidecar there, and other writers wait.
_BACKFILL_BATCH = 64  # not-a-parameter: bounds one hold of the lock, the same on every host
_NOFOLLOW = os.O_NOFOLLOW | os.O_CLOEXEC


def _open(path: Path, flags: int) -> int:
    """Open without following a symlink, so a planted link never redirects a write or a read."""
    return os.open(path, flags | _NOFOLLOW, 0o600)


@contextmanager
def _locked(batch_state_dir: Path, wait_s: float | None = None) -> Iterator[Path]:
    """Hold ``rows.lock``; ``wait_s`` bounds the wait (TimeoutError), None waits as long as it takes."""
    directory = batch_state_dir / ROWS_DIR
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not stat.S_ISDIR(os.lstat(directory).st_mode):
        raise NotADirectoryError("the model-stats directory is not a directory")
    fd = _open(directory / LOCK_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
    try:
        if wait_s is None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        else:
            deadline = time.monotonic() + wait_s
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("the model-stats rows lock is busy") from None
                    # flock has no timeout; this poll interval bounds a settlement's wait to wait_s.
                    time.sleep(_LOCK_POLL_S)  # nosemgrep: python.lang.best-practice.arbitrary-sleep
        yield directory / ROWS_FILE
    finally:
        os.close(fd)


class _LedgerLines:
    """The lines of one append-only file, read before the lock is taken and completed under it.

    Parsing a whole ledger takes longer than another writer waits, so a writer reads the file first and, once it
    holds ``rows.lock``, only the lines added since. The backfill of an older release replaces ``rows.jsonl`` with a
    copy that has more lines; such a file is read again from its start. The open file keeps its inode from being
    reused, so a replacement is always seen.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._stream: BinaryIO | None = None
        self._offset = 0

    def __enter__(self) -> _LedgerLines:
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._stream is not None:
            self._stream.close()

    def unread(self, *, locked: bool = False) -> Iterator[bytes]:
        """Each line not returned yet. Without the lock, a last line that is still being written is left for later."""
        try:
            stream = os.fdopen(_open(self._path, os.O_RDONLY), "rb")
        except FileNotFoundError:
            return
        if self._stream is not None and os.path.samestat(os.fstat(self._stream.fileno()), os.fstat(stream.fileno())):
            stream.close()
        else:
            if self._stream is not None:
                self._stream.close()
            self._stream, self._offset = stream, 0
        self._stream.seek(self._offset)
        for line in self._stream:
            if not locked and not line.endswith(b"\n"):
                return
            self._offset += len(line)
            yield line


def _entries(lines: Iterable[bytes], valid: Callable[[object], bool], counts: Counter[str]) -> list[dict[str, Any]]:
    """The entries of a ledger's lines; a line without the writer's shape is counted and skipped."""
    entries = []
    with pinned_catalog_reading():
        for line in lines:
            try:
                entry = _load_line(line)
            except (ValueError, RecursionError):
                entry = None
            if not valid(entry):
                counts["malformed_lines"] += 1
                continue
            entries.append(entry)
    return entries


def _line(row: Mapping[str, Any]) -> bytes:
    return (json.dumps(row, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def _append_line(path: Path, line: bytes) -> None:
    """Append one whole line; a fragment an earlier failed append left is closed first, so it stays one bad line."""
    fd = _open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT)
    try:
        size = os.fstat(fd).st_size
        open_fragment = size > 0 and os.pread(fd, 1, size - 1) != b"\n"
        _write_all(fd, (b"\n" if open_fragment else b"") + line)
    finally:
        os.close(fd)


def append_row(batch_state_dir: Path, row: Mapping[str, Any] | Callable[[], Mapping[str, Any] | None],
               wait_s: float | None = None) -> None:
    """Append one whole row line under ``rows.lock``.

    ``row`` may be a function, called under the lock: the sidecar it reads is then never older than a row another
    writer has already stored.
    """
    with _locked(batch_state_dir, wait_s) as path:
        line = row() if callable(row) else row
        if line is not None:
            _append_line(path, _line(line))


def record_settled(path: Path, record: Mapping[str, Any], batch_state_dir: Path, source_mtime_ns: int) -> None:
    """Append the row of a just-written settled record. Never raises: the record's status stays as written.

    ``source_mtime_ns`` is the modification time of the file the writer renamed into place (its content's version).
    """
    try:
        append_row(batch_state_dir, lambda: summary_row(path, record, source_mtime_ns), SETTLEMENT_LOCK_WAIT_S)
    except Exception as exc:
        _log.warning("model-stats summary row not written for a settled task: %s", type(exc).__name__)


# The published-verdict ledger (#902): one line per verdict the recorder published on a PR as the review of record,
# in ``<batch_state>/model-stats/publications.jsonl``. Its one writer is ``record_cf_verdict`` (each ``record`` and
# the one-shot ``import-publications``); the statistics read it and never reach GitHub. A review without a line is
# of unknown publication. A line of a dual-slug repository also carries ``fleet_repo_selector``, the selector receipt
# (value and sha256) the writer resolved the repository with (SELECTOR-DURABLE-RECEIPTS); lines without it (single-slug
# rows, lines written before it) read as having none. The receipt is provenance, never authority: no reader may use
# it to authorize a write, and it is no part of what makes two lines the same publication.
PUBLICATION_SCHEMA = "review-publication.v1"
PUBLICATIONS_FILE = "publications.jsonl"
PUBLISHED_VERDICTS = frozenset({"APPROVED", "CHANGES_REQUESTED", "BLOCKED"})
_PUBLICATION_KEYS = frozenset({"schema", "task_id", "repository", "pr", "head", "verdict", "published_at"})
_PUBLICATION_SELECTOR = "fleet_repo_selector"
_PUBLICATION_EFFORT = "effort"
_PUBLICATION_REVIEWER_MODEL = "reviewer_model"
_PUBLICATION_REVIEWER_FAMILY = "reviewer_family"
_PUBLICATION_AUTHOR_MODELS = "author_models"
_PUBLICATION_OPTIONAL_KEYS = frozenset({
    _PUBLICATION_SELECTOR,
    _PUBLICATION_EFFORT,
    _PUBLICATION_REVIEWER_MODEL,
    _PUBLICATION_REVIEWER_FAMILY,
    _PUBLICATION_AUTHOR_MODELS,
})
_PUBLICATION_MODEL_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}\Z")
_PUBLICATION_FAMILIES = frozenset(family.value for family in Family) - {Family.FIXTURE.value}
REPOSITORY_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}\Z")


def _unique_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """A JSON object whose member names repeat is refused (ValueError): the decoder would keep only the last value."""
    members = dict(pairs)
    if len(members) != len(pairs):
        raise ValueError("duplicate JSON object member")
    return members


def _load_line(line: bytes) -> Any:
    """One ledger or row line, refusing repeated member names (ValueError) and deep nesting (RecursionError)."""
    return json_depth.loads(line, max_depth=_JSON_MAX_DEPTH, object_pairs_hook=_unique_members)


def _selector_ok(receipt: object) -> bool:
    """The optional receipt uses the selector loader's slug grammar and a lowercase SHA-256."""
    if receipt is None:
        return True
    if not isinstance(receipt, dict) or receipt.keys() != {"selector_value", "selector_sha256"}:
        return False
    digest = receipt["selector_sha256"]
    return _is_selector_slug(receipt["selector_value"]) and isinstance(digest, str) and _SHA256.fullmatch(digest) is not None


def _publication_effort_ok(effort: object) -> bool:
    """The optional recorded reviewer effort uses the catalog effort vocabulary or ``unknown``."""
    if effort is None:
        return True
    return isinstance(effort, str) and (effort == UNKNOWN_EFFORT or VARIANT_SUFFIX.fullmatch(effort) is not None)


def _publication_model_ok(model: object) -> bool:
    return isinstance(model, str) and _PUBLICATION_MODEL_TOKEN.fullmatch(model) is not None


def _publication_family_ok(family: object) -> bool:
    return isinstance(family, str) and family in _PUBLICATION_FAMILIES


def _publication_author_models_ok(models: object) -> bool:
    if not isinstance(models, list) or len(models) > 64:
        return False
    return all(_publication_model_ok(item) for item in models) and len(set(models)) == len(models)


def _publication_ok(entry: object) -> bool:
    if not isinstance(entry, dict) or entry.keys() - _PUBLICATION_OPTIONAL_KEYS != _PUBLICATION_KEYS:
        return False
    if not _selector_ok(entry.get(_PUBLICATION_SELECTOR)):
        return False
    if _PUBLICATION_EFFORT in entry and (entry[_PUBLICATION_EFFORT] is None or not _publication_effort_ok(entry[_PUBLICATION_EFFORT])):
        return False
    if _PUBLICATION_REVIEWER_MODEL in entry and not _publication_model_ok(entry[_PUBLICATION_REVIEWER_MODEL]):
        return False
    if _PUBLICATION_REVIEWER_FAMILY in entry and not _publication_family_ok(entry[_PUBLICATION_REVIEWER_FAMILY]):
        return False
    if _PUBLICATION_AUTHOR_MODELS in entry and not _publication_author_models_ok(entry[_PUBLICATION_AUTHOR_MODELS]):
        return False
    pr, repository = entry["pr"], entry["repository"]
    return (entry["schema"] == PUBLICATION_SCHEMA and valid_task_id(entry["task_id"])
            and isinstance(repository, str) and REPOSITORY_SLUG.fullmatch(repository) is not None
            and _count_value(pr) and pr > 0 and _sha(entry["head"])
            and isinstance(entry["verdict"], str) and entry["verdict"] in PUBLISHED_VERDICTS
            and timestamp(entry["published_at"]) is not None)


def publication(*, task_id: str, repository: str, pr: int, head: str, verdict: str,
                published_at: object, fleet_repo_selector: Mapping[str, Any] | None = None,
                effort: str | None = None, reviewer_model: str | None = None,
                reviewer_family: str | None = None,
                author_models: Iterable[str] | None = None) -> dict[str, Any]:
    """One ledger line: which review task's verdict was published on which PR head, and when GitHub stored it.

    ``published_at`` is GitHub's comment time as read back (any value; only an ISO timestamp is accepted).
    ``fleet_repo_selector`` is the selector receipt the writer resolved a dual-slug repository with; the line carries
    it only when it is not None. ``effort``, ``reviewer_model``, ``reviewer_family`` and ``author_models`` are
    omitted when None so legacy entries stay unchanged. Raises ValueError when a field has the wrong shape, so a
    malformed line is never written.
    """
    entry: dict[str, Any] = {"schema": PUBLICATION_SCHEMA, "task_id": task_id, "repository": repository, "pr": pr,
                             "head": head, "verdict": verdict, "published_at": published_at}
    if effort is not None:
        if not isinstance(effort, str):
            raise ValueError("publication field has the wrong shape")
        entry[_PUBLICATION_EFFORT] = str.__str__(effort)
    if reviewer_model is not None:
        if not isinstance(reviewer_model, str):
            raise ValueError("publication field has the wrong shape")
        entry[_PUBLICATION_REVIEWER_MODEL] = str.__str__(reviewer_model)
    if reviewer_family is not None:
        if not isinstance(reviewer_family, str):
            raise ValueError("publication field has the wrong shape")
        entry[_PUBLICATION_REVIEWER_FAMILY] = str.__str__(reviewer_family)
    if author_models is not None:
        if isinstance(author_models, (str, bytes)):
            raise ValueError("publication field has the wrong shape")
        normalized_authors: list[str] = []
        for item in author_models:
            if not isinstance(item, str):
                raise ValueError("publication field has the wrong shape")
            normalized_authors.append(str.__str__(item))
        entry[_PUBLICATION_AUTHOR_MODELS] = normalized_authors
    if fleet_repo_selector is not None:
        if not isinstance(fleet_repo_selector, Mapping):
            raise ValueError("publication field has the wrong shape")
        receipt: dict[str, str] = {}
        for key, value in dict(fleet_repo_selector).items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ValueError("publication field has the wrong shape")
            # Match the JSON representation without invoking overridden methods on a string subclass.
            name = str.__str__(key)
            if name in receipt:
                raise ValueError("publication field has the wrong shape")
            receipt[name] = str.__str__(value)
        entry[_PUBLICATION_SELECTOR] = receipt
    if not _publication_ok(entry):
        raise ValueError("publication field has the wrong shape")
    return entry


def _publication_lines(path: Path, counts: Counter[str]) -> list[dict[str, Any]]:
    try:
        fd = _open(path, os.O_RDONLY)
    except FileNotFoundError:
        counts["missing"] += 1
        return []
    with os.fdopen(fd, "rb") as stream:
        entries = _entries(stream, _publication_ok, counts)
    counts["lines"] = len(entries)
    return entries


def publication_key(entry: Mapping[str, Any], *,
                    identity: Callable[[str], int | str] = repository_identity) -> tuple[str, int | str, int, str, str]:
    """Identify one task's verdict for one PR head, including across a repository rename."""
    return (entry["task_id"], identity(entry["repository"]), entry["pr"], entry["head"], entry["verdict"])


def publication_keys(batch_state_dir: Path) -> set[tuple[str, int | str, int, str, str]]:
    """The keys of every well-formed ledger line."""
    identity = _identity_per_read()
    return {publication_key(e, identity=identity)
            for e in _publication_lines(batch_state_dir / ROWS_DIR / PUBLICATIONS_FILE, Counter())}


def record_publications(batch_state_dir: Path, entries: Iterable[Mapping[str, Any]],
                        wait_s: float | None = None) -> int:
    """Append, under ``rows.lock``, each entry the ledger does not hold yet (by ``publication_key``); the count added.

    Every entry is checked before anything is written: one malformed entry raises ValueError and writes nothing.
    Each entry is validated from the exact JSON bytes that will be written.
    TimeoutError when ``wait_s`` passes before the lock is free; OSError when the ledger cannot be written.
    """
    checked = []
    identity = _identity_per_read()
    for entry in entries:
        try:
            row = dict(entry)
            # JSON encodes integer subclasses as plain integers. The ledger requires a built-in int for PRs.
            if not _count_value(row.get("pr")):
                raise ValueError("publication PR must be an integer in range")
            line = _line(row)
            snapshot = _load_line(line)
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError("publication field has the wrong shape") from exc
        if not _publication_ok(snapshot):
            raise ValueError("publication field has the wrong shape")
        checked.append((publication_key(snapshot, identity=identity), line))
    return _append_absent(batch_state_dir, PUBLICATIONS_FILE, checked, _publication_ok,
                          lambda entry: publication_key(entry, identity=identity), wait_s)


def _append_absent(batch_state_dir: Path, name: str, checked: Iterable[tuple[object, bytes]],
                   valid: Callable[[object], bool], key: Callable[[Mapping[str, Any]], object],
                   wait_s: float | None) -> int:
    """Append, under ``rows.lock``, each ``(key, line)`` whose key the ledger ``name`` does not hold; the count added."""
    with _LedgerLines(batch_state_dir / ROWS_DIR / name) as ledger:
        present = {key(entry) for entry in _entries(ledger.unread(), valid, Counter())}
        with _locked(batch_state_dir, wait_s) as rows_file:
            present.update(key(entry) for entry in _entries(ledger.unread(locked=True), valid, Counter()))
            added = 0
            for new, line in checked:
                if new not in present:
                    _append_line(rows_file.with_name(name), line)
                    present.add(new)
                    added += 1
            return added


def read_publications(batch_state_dir: Path) -> tuple[dict[str, list[dict[str, Any]]], Counter[str]]:
    """Each review task's published verdicts, newest first by GitHub's comment time (of two at the same time, the
    later line first, so a history import appended after a newer publication never comes before it), and read
    counts. A reader takes the first entry that matches its row's repository, PR and head. A missing ledger gives
    no entries: every review is then of unknown publication."""
    counts: Counter[str] = Counter()
    by_task: dict[str, list[tuple[datetime, int, dict[str, Any]]]] = {}
    lines = _publication_lines(batch_state_dir / ROWS_DIR / PUBLICATIONS_FILE, counts)
    for index, entry in enumerate(lines):
        by_task.setdefault(entry["task_id"], []).append(
            (cast(datetime, timestamp(entry["published_at"])), index, entry))
    counts["tasks"] = len(by_task)
    return {task: [entry for *_, entry in sorted(found, key=lambda item: item[:2], reverse=True)]
            for task, found in by_task.items()}, counts


# Local readback receipts for recorded verdicts intentionally kept out of ``publications.jsonl`` (binding second
# reviews and voided chunks). First-pass statistics read ``publications.jsonl`` only and never include these.
VERDICT_RECEIPT_SCHEMA = "review-verdict-receipt.v1"
VERDICT_RECEIPTS_FILE = "verdict-receipts.jsonl"
_RECEIPT_KEYS = frozenset({"schema", "task_id", "repository", "pr", "head", "verdict", "published_at", "second_review"})
_RECEIPT_OPTIONAL_KEYS = frozenset({_PUBLICATION_SELECTOR, _PUBLICATION_EFFORT, "void"})
_RECEIPT_VOID = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")


def _verdict_receipt_ok(entry: object) -> bool:
    if not isinstance(entry, dict) or not (_RECEIPT_KEYS <= entry.keys() <= (_RECEIPT_KEYS | _RECEIPT_OPTIONAL_KEYS)):
        return False
    if not _selector_ok(entry.get(_PUBLICATION_SELECTOR)):
        return False
    if _PUBLICATION_EFFORT in entry and (
        entry[_PUBLICATION_EFFORT] is None or not _publication_effort_ok(entry[_PUBLICATION_EFFORT])
    ):
        return False
    if "void" in entry and (not isinstance(entry["void"], str) or _RECEIPT_VOID.fullmatch(entry["void"]) is None):
        return False
    pr, repository = entry["pr"], entry["repository"]
    return (
        entry["schema"] == VERDICT_RECEIPT_SCHEMA
        and valid_task_id(entry["task_id"])
        and isinstance(repository, str)
        and REPOSITORY_SLUG.fullmatch(repository) is not None
        and _count_value(pr)
        and pr > 0
        and _sha(entry["head"])
        and isinstance(entry["verdict"], str)
        and entry["verdict"] in PUBLISHED_VERDICTS
        and timestamp(entry["published_at"]) is not None
        and type(entry["second_review"]) is bool
    )


def verdict_receipt(
    *,
    task_id: str,
    repository: str,
    pr: int,
    head: str,
    verdict: str,
    published_at: object,
    second_review: bool = False,
    void: str | None = None,
    fleet_repo_selector: Mapping[str, Any] | None = None,
    effort: str | None = None,
) -> dict[str, Any]:
    """One local readback receipt for a recorded verdict excluded from ``publications.jsonl``."""
    entry: dict[str, Any] = {
        "schema": VERDICT_RECEIPT_SCHEMA,
        "task_id": task_id,
        "repository": repository,
        "pr": pr,
        "head": head,
        "verdict": verdict,
        "published_at": published_at,
        "second_review": second_review,
    }
    if void is not None:
        if not isinstance(void, str):
            raise ValueError("verdict receipt field has the wrong shape")
        entry["void"] = str.__str__(void)
    if effort is not None:
        if not isinstance(effort, str):
            raise ValueError("verdict receipt field has the wrong shape")
        entry[_PUBLICATION_EFFORT] = str.__str__(effort)
    if fleet_repo_selector is not None:
        if not isinstance(fleet_repo_selector, Mapping):
            raise ValueError("verdict receipt field has the wrong shape")
        receipt: dict[str, str] = {}
        for key, value in dict(fleet_repo_selector).items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ValueError("verdict receipt field has the wrong shape")
            name = str.__str__(key)
            if name in receipt:
                raise ValueError("verdict receipt field has the wrong shape")
            receipt[name] = str.__str__(value)
        entry[_PUBLICATION_SELECTOR] = receipt
    if not _verdict_receipt_ok(entry):
        raise ValueError("verdict receipt field has the wrong shape")
    return entry


def _verdict_receipt_lines(path: Path, counts: Counter[str]) -> list[dict[str, Any]]:
    try:
        fd = _open(path, os.O_RDONLY)
    except FileNotFoundError:
        counts["missing"] += 1
        return []
    with os.fdopen(fd, "rb") as stream:
        entries = _entries(stream, _verdict_receipt_ok, counts)
    counts["lines"] = len(entries)
    return entries


def _verdict_receipt_key(
    entry: Mapping[str, Any], identity: Callable[[str], int | str],
) -> tuple[str, int | str, int, str, str, bool, str | None]:
    return (
        entry["task_id"],
        identity(entry["repository"]),
        entry["pr"],
        entry["head"],
        entry["verdict"],
        bool(entry["second_review"]),
        entry.get("void"),
    )


def record_verdict_receipts(
    batch_state_dir: Path, entries: Iterable[Mapping[str, Any]], wait_s: float | None = None,
) -> int:
    """Append, under ``rows.lock``, each verdict receipt the local readback ledger does not hold yet."""
    checked = []
    identity = _identity_per_read()
    for entry in entries:
        try:
            row = dict(entry)
            if not _count_value(row.get("pr")):
                raise ValueError("verdict receipt PR must be an integer in range")
            line = _line(row)
            snapshot = _load_line(line)
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError("verdict receipt field has the wrong shape") from exc
        if not _verdict_receipt_ok(snapshot):
            raise ValueError("verdict receipt field has the wrong shape")
        checked.append((_verdict_receipt_key(snapshot, identity), line))
    return _append_absent(batch_state_dir, VERDICT_RECEIPTS_FILE, checked, _verdict_receipt_ok,
                          lambda entry: _verdict_receipt_key(entry, identity), wait_s)


def read_verdict_receipts(batch_state_dir: Path) -> tuple[dict[str, list[dict[str, Any]]], Counter[str]]:
    """Each review task's non-statistics verdict receipts (second reviews, voided chunks), newest first."""
    counts: Counter[str] = Counter()
    by_task: dict[str, list[tuple[datetime, int, dict[str, Any]]]] = {}
    lines = _verdict_receipt_lines(batch_state_dir / ROWS_DIR / VERDICT_RECEIPTS_FILE, counts)
    for index, entry in enumerate(lines):
        by_task.setdefault(entry["task_id"], []).append(
            (cast(datetime, timestamp(entry["published_at"])), index, entry)
        )
    counts["tasks"] = len(by_task)
    return {
        task: [entry for *_, entry in sorted(found, key=lambda item: item[:2], reverse=True)]
        for task, found in by_task.items()
    }, counts


OUTCOME_SCHEMA = "review-finding-outcome.v1"
OUTCOMES_FILE = "finding-outcomes.jsonl"
_FINDING_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z")
# The shape of any outcome label, including one a newer release adds to FINDING_OUTCOME_LABELS.
_OUTCOME_LABEL = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_GIT_HEAD_SHA = re.compile(r"[0-9a-f]{40}\Z")
_OUTCOME_REVIEWER_MODEL = "reviewer_model"
_OUTCOME_FINDING_CLASS = "finding_class"
# Canonical slug for optional review-to-lint defect-class tags on finding-outcome label rows.
_FINDING_CLASS_RE = re.compile(r"[a-z0-9][a-z0-9_-]{1,63}\Z")
_OUTCOME_RUN_KEYS = frozenset({"head", "started_at"})


def valid_finding_class(value: object) -> bool:
    """Whether ``value`` is a valid ``finding_class`` slug (``^[a-z0-9][a-z0-9_-]{1,63}$``)."""
    return isinstance(value, str) and _FINDING_CLASS_RE.fullmatch(value) is not None


class FindingOutcomeLabel(tuple[str, str, datetime]):
    """3-tuple ``(reviewer_model, label, recorded_at)`` preserving optional ``finding_class`` metadata."""

    finding_class: str | None

    def __new__(
        cls,
        reviewer_model: str,
        label: str,
        recorded_at: datetime,
        finding_class: str | None = None,
    ) -> FindingOutcomeLabel:
        self = super().__new__(cls, (reviewer_model, label, recorded_at))
        self.finding_class = finding_class
        return self

    def __getnewargs__(self) -> tuple[str, str, datetime, str | None]:
        return (self[0], self[1], self[2], self.finding_class)
_VERDICT_OUTCOME_FIELDS = frozenset({"schema", "kind", "task_id", "repository", "pr", "head", "started_at",
                                     "recorded_at"})
_OUTCOME_KEYS = {
    "label": frozenset({"schema", "kind", "task_id", "repository", "pr", "finding_id", "label", "evidence_sha256",
                        "recorded_by", "recorded_at"}),
    "contest": frozenset({"schema", "kind", "task_id", "repository", "pr", "finding_id", "contested_by",
                          "recorded_at"}),
    "resolution": frozenset({"schema", "kind", "task_id", "repository", "pr", "finding_id", "head", "started_at",
                             "reviewer_model", "outcome", "resolved_by", "resolved_head", "recorded_at"}),
    "verdict_requirement": _VERDICT_OUTCOME_FIELDS | {"finding_ids"},
    "verdict_label": _VERDICT_OUTCOME_FIELDS | {"label", "evidence_sha256", "recorded_by"},
}


def _outcome_ok(entry: object, *, require_run_binding: bool = False, any_label: bool = False) -> bool:
    """Whether ``entry`` has the writer's shape. A label must be one of FINDING_OUTCOME_LABELS, with the evidence
    that label needs; ``any_label`` (reading the ledger) also admits a well-formed label this release does not know,
    so a line a newer release wrote keeps holding its finding instead of reading as damaged."""
    # Every membership test below reads a string first: a list or object in a damaged line is unhashable.
    if not isinstance(entry, dict):
        return False
    kind = entry.get("kind")
    if not isinstance(kind, str) or kind not in _OUTCOME_KEYS:
        return False
    expected = _OUTCOME_KEYS[kind]
    verdict_level = kind in {"verdict_requirement", "verdict_label"}
    if kind in {"resolution", "verdict_label"}:
        if entry.keys() != expected:
            return False
    elif kind == "verdict_requirement":
        if not (expected <= entry.keys() <= (expected | {_OUTCOME_REVIEWER_MODEL})):
            return False
    else:
        optional = _OUTCOME_RUN_KEYS | (
            {_OUTCOME_REVIEWER_MODEL, _OUTCOME_FINDING_CLASS} if kind == "label" else frozenset()
        )
        if not (expected <= entry.keys() <= (expected | optional)):
            return False
    has_head, has_started = "head" in entry, "started_at" in entry
    if has_head != has_started:
        return False
    if require_run_binding and (not has_head or (kind == "label" and _OUTCOME_REVIEWER_MODEL not in entry)):
        return False
    if has_head and not (
        is_commit_id(entry["head"])
        and timestamp(entry["started_at"]) is not None
    ):
        return False
    if _OUTCOME_REVIEWER_MODEL in entry:
        reviewer = entry[_OUTCOME_REVIEWER_MODEL]
        if not isinstance(reviewer, str) or not reviewer or model_label(reviewer, "") != reviewer or reviewer == "unknown":
            return False
    if _OUTCOME_FINDING_CLASS in entry and not valid_finding_class(entry[_OUTCOME_FINDING_CLASS]):
        return False
    pr, repository = entry["pr"], entry["repository"]
    if not (entry["schema"] == OUTCOME_SCHEMA and valid_task_id(entry["task_id"])
            and isinstance(repository, str) and REPOSITORY_SLUG.fullmatch(repository) is not None
            and _count_value(pr) and pr > 0
            and timestamp(entry["recorded_at"]) is not None):
        return False
    if kind == "verdict_requirement":
        ids = entry["finding_ids"]
        return (isinstance(ids, list)
                and all(isinstance(item, str) and _FINDING_ID.fullmatch(item) is not None for item in ids)
                and ids == sorted(set(ids)))
    if not verdict_level:
        finding_id = entry["finding_id"]
        if not isinstance(finding_id, str) or _FINDING_ID.fullmatch(finding_id) is None:
            return False
    if kind == "contest":
        return valid_task_id(entry["contested_by"]) and entry["contested_by"] != entry["task_id"]
    if kind == "resolution":
        return (
            isinstance(entry["outcome"], str) and entry["outcome"] in RESOLUTION_OUTCOMES
            and valid_task_id(entry["resolved_by"]) and entry["resolved_by"] != entry["task_id"]
            and is_commit_id(entry["resolved_head"])
            and entry["resolved_head"] != entry["head"]
        )
    evidence, label = entry["evidence_sha256"], entry["label"]
    known = isinstance(label, str) and label in FINDING_OUTCOME_LABELS
    return ((known or (any_label and isinstance(label, str) and _OUTCOME_LABEL.fullmatch(label) is not None))
            and (evidence is None or (isinstance(evidence, str) and _SHA256.fullmatch(evidence) is not None))
            and (evidence is not None or (not verdict_level and label not in EVIDENCED_OUTCOME_LABELS))
            and (entry["recorded_by"] is None or valid_task_id(entry["recorded_by"])))


def finding_outcome(*, kind: str, task_id: str, repository: str, pr: int, finding_id: str, recorded_at: str,
                    head: str | None = None, started_at: str | None = None, reviewer_model: str | None = None,
                    label: str | None = None, evidence: str | None = None, recorded_by: str | None = None,
                    contested_by: str | None = None, outcome: str | None = None,
                    resolved_by: str | None = None, resolved_head: str | None = None,
                    finding_class: str | None = None) -> dict[str, Any]:
    """One outcome-ledger line: the author's ``label`` for one blocking finding of the published review ``task_id``
    (carrying ``head``, ``started_at``, and ``reviewer_model`` at write time, plus optional ``finding_class``), a
    later review's ``contest`` of that label (carrying the target run's ``head`` and ``started_at``), or a later
    approving verdict's diff-based ``resolution`` (``confirmed`` or ``refuted``). The evidence line is kept only as
    its SHA-256: the text stays in the PR and the delta brief. Raises ValueError when a field has the wrong shape,
    so a malformed line is never written."""
    entry: dict[str, Any] = {"schema": OUTCOME_SCHEMA, "kind": kind, "task_id": task_id, "repository": repository,
                             "pr": pr, "finding_id": finding_id, "head": head, "started_at": started_at,
                             "recorded_at": recorded_at}
    if kind == "label":
        if any(value is not None for value in (contested_by, outcome, resolved_by, resolved_head)):
            raise ValueError("finding outcome field has the wrong shape")
        entry.update(reviewer_model=reviewer_model, label=label, recorded_by=recorded_by,
                     evidence_sha256=None if evidence is None else hashlib.sha256(evidence.encode()).hexdigest())
        if finding_class is not None:
            if not valid_finding_class(finding_class):
                raise ValueError(
                    f"finding outcome field has the wrong shape: finding_class must match {_FINDING_CLASS_RE.pattern}"
                )
            entry[_OUTCOME_FINDING_CLASS] = finding_class
    elif kind == "resolution":
        if any(value is not None for value in (label, evidence, recorded_by, contested_by, finding_class)):
            raise ValueError("finding outcome field has the wrong shape")
        entry.update(reviewer_model=reviewer_model, outcome=outcome, resolved_by=resolved_by,
                     resolved_head=resolved_head)
    else:
        if any(value is not None for value in (reviewer_model, label, evidence, recorded_by, outcome,
                                               resolved_by, resolved_head, finding_class)):
            raise ValueError("finding outcome field has the wrong shape")
        entry["contested_by"] = contested_by
    if not _outcome_ok(entry, require_run_binding=True):
        raise ValueError("finding outcome field has the wrong shape")
    return entry


def verdict_outcome(*, task_id: str, repository: str, pr: int, head: str, started_at: str, recorded_at: str,
                    finding_ids: list[str] | None = None, reviewer_model: str | None = None,
                    label: str | None = None, evidence: str | None = None,
                    recorded_by: str | None = None) -> dict[str, Any]:
    """Make a requirement row, or an author label for a verdict with no blocking findings."""
    entry: dict[str, Any] = dict(schema=OUTCOME_SCHEMA, task_id=task_id, repository=repository, pr=pr, head=head,
                                 started_at=started_at, recorded_at=recorded_at)
    if finding_ids is not None and label is None and evidence is None and recorded_by is None:
        entry.update(kind="verdict_requirement", finding_ids=finding_ids)
        if reviewer_model is not None:
            entry[_OUTCOME_REVIEWER_MODEL] = reviewer_model
    elif finding_ids is None and reviewer_model is None and evidence:
        entry.update(kind="verdict_label", label=label, evidence_sha256=hashlib.sha256(evidence.encode()).hexdigest(),
                     recorded_by=recorded_by)
    if not _outcome_ok(entry, require_run_binding=True):
        raise ValueError("verdict outcome field has the wrong shape")
    return entry


_PRIOR_HOLD_LABEL = "duplicate"
_PRIOR_HOLD_EVIDENCE = hashlib.sha256(b"prior-release finding-outcome hold").hexdigest()


def _is_prior_hold(entry: Mapping[str, Any]) -> bool:
    """A line this writer stores so release 0.1.84's conflict check can see a newer label.

    It is not an outcome. 0.1.84 admits ``duplicate`` and attributes nothing without a reviewer, so a line bound
    to the run's head and start refuses a different label for that run and is shown to nobody. This release
    skips the line, including one written without that binding.
    """
    return (entry.get("kind") == "label" and entry.get("label") == _PRIOR_HOLD_LABEL
            and entry.get("evidence_sha256") == _PRIOR_HOLD_EVIDENCE
            and _OUTCOME_REVIEWER_MODEL not in entry)


def _prior_hold(snapshot: Mapping[str, Any]) -> dict[str, Any] | None:
    """The occupying line for a label 0.1.84 cannot see, or None when that writer already admits the label."""
    if snapshot["kind"] != "label" or snapshot["label"] in PRIOR_RELEASE_OUTCOME_LABELS:
        return None
    recorded = cast(datetime, timestamp(snapshot["recorded_at"]))
    started = cast(datetime, timestamp(snapshot["started_at"]))
    hold: dict[str, Any] = {
        "schema": OUTCOME_SCHEMA, "kind": "label", "task_id": snapshot["task_id"],
        "repository": snapshot["repository"], "pr": snapshot["pr"], "finding_id": snapshot["finding_id"],
        "head": snapshot["head"], "started_at": snapshot["started_at"],
        "label": _PRIOR_HOLD_LABEL, "evidence_sha256": _PRIOR_HOLD_EVIDENCE,
        "recorded_by": snapshot["recorded_by"],
        "recorded_at": snapshot["recorded_at"] if recorded >= started else snapshot["started_at"],
    }
    if not _outcome_ok(hold):
        raise ValueError("finding outcome field has the wrong shape")
    return hold


def _outcome_lines(path: Path, counts: Counter[str]) -> list[dict[str, Any]]:
    try:
        fd = _open(path, os.O_RDONLY)
    except FileNotFoundError:
        counts["missing"] += 1
        return []
    with os.fdopen(fd, "rb") as stream:
        entries = _outcome_entries(stream, counts)
    counts["lines"] = len(entries)
    return entries


def _outcome_entries(lines: Iterable[bytes], counts: Counter[str]) -> list[dict[str, Any]]:
    entries = _entries(lines, lambda entry: _outcome_ok(entry, any_label=True), counts)
    return [entry for entry in entries if not _is_prior_hold(entry)]


class OutcomeConflict(ValueError):
    """The finding already has another label, or a different or absent ``finding_class`` than requested."""


def record_finding_outcomes(batch_state_dir: Path, entries: Iterable[Mapping[str, Any]],
                            wait_s: float | None = None) -> int:
    """Append, under ``rows.lock``, each entry the outcome ledger does not hold yet; the count added.

    A label line is one per (review task, repository, PR, finding, head, started_at), the repository by its identity
    across a transfer: the same label again adds nothing and keeps the first line and its evidence (omitting
    ``finding_class`` on a retry is a no-op), while another label — or the same label with an added or different
    ``finding_class`` — raises OutcomeConflict before anything is written. A label that release 0.1.84 does not admit also appends an
    occupying line bound to that same head and start, with no reviewer. That writer then refuses a different label
    for the run and attributes none; the line is not an outcome. An unbound line would share one legacy key across
    runs, so a later run of the same finding would not be protected.
    Every newly written outcome carries ``head`` and ``started_at`` (and ``reviewer_model`` on labels). The occupying
    line carries the same run binding and no reviewer. Existing legacy lines without them are still read so legacy
    labels remain conflict-protected. A contest line is one per (review task, repository, PR, finding, contesting
    task, head, started_at). Every entry is checked from the exact JSON bytes that will be written: one malformed
    entry raises ValueError and writes nothing. TimeoutError when ``wait_s`` passes first; OSError when the ledger
    cannot be written.
    """
    checked = []
    for entry in entries:
        try:
            row = dict(entry)
            if not _count_value(row.get("pr")):
                raise ValueError("finding outcome PR must be an integer in range")
            line = _line(row)
            snapshot = _load_line(line)
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError("finding outcome field has the wrong shape") from exc
        if not _outcome_ok(snapshot, require_run_binding=True):
            raise ValueError("finding outcome field has the wrong shape")
        checked.append((snapshot, line))

    identity = _identity_per_read()

    def base_key(entry: Mapping[str, Any]) -> tuple[str, str, int | str, int, str, str]:
        return (entry["kind"], entry["task_id"], identity(entry["repository"]), entry["pr"],
                entry.get("finding_id", ""), entry.get("contested_by") or "")

    def run_key(entry: Mapping[str, Any]) -> tuple[str, datetime] | None:
        return (entry["head"], cast(datetime, timestamp(entry["started_at"]))) if "head" in entry else None

    def key(entry: Mapping[str, Any]) -> tuple[str, str, int | str, int, str, str, tuple[str, datetime] | None]:
        return (*base_key(entry), run_key(entry))

    present: dict[tuple[str, str, int | str, int, str, str, tuple[str, datetime] | None], dict[str, Any]] = {}
    with _LedgerLines(batch_state_dir / ROWS_DIR / OUTCOMES_FILE) as ledger, ExitStack() as stack:
        for existing in _outcome_entries(ledger.unread(), Counter()):
            present.setdefault(key(existing), existing)
        path = stack.enter_context(_locked(batch_state_dir, wait_s)).with_name(OUTCOMES_FILE)
        for existing in _outcome_entries(ledger.unread(locked=True), Counter()):
            present.setdefault(key(existing), existing)

        def legacy_match(snapshot: Mapping[str, Any]) -> Mapping[str, Any] | None:
            if snapshot["kind"] != "label":
                return None
            legacy = present.get((*base_key(snapshot), None))
            if legacy is None:
                return None
            # A legacy label recorded before this candidate run started belongs to an earlier run, not this one.
            legacy_recorded = cast(datetime, timestamp(legacy["recorded_at"]))
            candidate_started = cast(datetime, timestamp(snapshot["started_at"]))
            return None if legacy_recorded < candidate_started else legacy

        planned: dict[tuple[str, str, int | str, int, str, str, tuple[str, datetime] | None], Mapping[str, Any]] = {}
        for snapshot, _ in checked:
            exact = key(snapshot)
            held = present.get(exact) or planned.get(exact) or legacy_match(snapshot)
            if held is not None and snapshot["kind"] == "label" and held["label"] != snapshot["label"]:
                raise OutcomeConflict(
                    f"finding {snapshot['finding_id']} of {snapshot['task_id']} is already labelled {held['label']}")
            if (
                held is not None
                and snapshot["kind"] == "label"
                and held["label"] == snapshot["label"]
                and _OUTCOME_FINDING_CLASS in snapshot
                and held.get(_OUTCOME_FINDING_CLASS) != snapshot[_OUTCOME_FINDING_CLASS]
            ):
                stored = held.get(_OUTCOME_FINDING_CLASS)
                raise OutcomeConflict(
                    f"finding {snapshot['finding_id']} of {snapshot['task_id']} is already labelled {held['label']} "
                    + (f"with finding_class {stored}" if stored else "without a finding_class")
                )
            if held is not None and snapshot["kind"] == "verdict_label" and held["label"] != snapshot["label"]:
                raise OutcomeConflict(f"verdict of {snapshot['task_id']} is already labelled {held['label']}")
            if (held is not None and snapshot["kind"] == "verdict_requirement"
                    and held["finding_ids"] != snapshot["finding_ids"]):
                raise OutcomeConflict(f"blocking findings of {snapshot['task_id']} changed before publication")
            planned.setdefault(exact, snapshot)
        added = 0
        for snapshot, line in checked:
            exact = key(snapshot)
            if exact not in present and legacy_match(snapshot) is None:
                hold = _prior_hold(snapshot)
                if hold is not None:
                    _append_line(path, _line(hold))
                _append_line(path, line)
                present[exact] = snapshot
                added += 1
        return added


OutcomeFindingKey = tuple[str, int | str, int, str, str, datetime]
OutcomeVerdictKey = tuple[str, int | str, int, str, datetime]


def _identity_per_read() -> Callable[[str], int | str]:
    """``repository_identity`` resolved once per spelling for one ledger read.

    Each lookup re-reads the host binding to find the registry, which costs a whole-ledger read seconds per Monitor
    collection; within one read the registry is the same, and a spelling that fails is never stored, so it fails
    again on its next line."""
    known: dict[str, int | str] = {}

    def identity(value: str) -> int | str:
        if not isinstance(value, str):
            return repository_identity(value)
        if value not in known:
            known[value] = repository_identity(value)
        return known[value]

    return identity


def verdict_outcome_key(entry: Mapping[str, Any], started_at: str, *,
                        identity: Callable[[str], int | str] = repository_identity) -> OutcomeVerdictKey:
    """Join a verified verdict or verdict-outcome row to its run."""
    return (entry["task_id"], identity(entry["repository"]), entry["pr"], entry["head"],
            cast(datetime, timestamp(started_at)))


def read_verdict_outcomes(batch_state_dir: Path) -> tuple[
    dict[OutcomeVerdictKey, tuple[str, ...]], dict[OutcomeVerdictKey, tuple[str, datetime]],
]:
    requirements: dict[OutcomeVerdictKey, tuple[str, ...]] = {}
    labels: dict[OutcomeVerdictKey, tuple[str, datetime]] = {}
    identity = _identity_per_read()
    for entry in _outcome_lines(batch_state_dir / ROWS_DIR / OUTCOMES_FILE, Counter()):
        if entry["kind"] == "verdict_requirement":
            key = verdict_outcome_key(entry, entry["started_at"], identity=identity)
            requirements.setdefault(key, tuple(entry["finding_ids"]))
        elif entry["kind"] == "verdict_label" and entry["label"] in FINDING_OUTCOME_LABELS:
            key = verdict_outcome_key(entry, entry["started_at"], identity=identity)
            labels.setdefault(key, (entry["label"], cast(datetime, timestamp(entry["recorded_at"]))))
    return requirements, labels


_REJECTED_PUBLISHED_VERDICTS = PUBLISHED_VERDICTS - {"APPROVED"}


def read_published_requirements(
    batch_state_dir: Path,
    *,
    publications: Mapping[str, Sequence[Mapping[str, Any]]],
) -> tuple[
    dict[OutcomeVerdictKey, tuple[str, tuple[str, ...], datetime]], Counter[str],
]:
    """Attributed blocking-finding requirements confirmed in ``publications.jsonl``, keyed by
    ``OutcomeVerdictKey`` to ``(reviewer model, finding ids, published time)``, plus read counts.

    A ``verdict_requirement`` line is written before GitHub accepts the verdict comment so a crash
    cannot lose the outcome gate; if posting failed (or the verdict was excluded from
    ``publications.jsonl`` as a second review or voided chunk), no matching rejected publication
    exists and the requirement counts in ``unpublished_requirements`` rather than ``unlabelled``.
    Published requirement lines written before ``reviewer_model`` was recorded count in
    ``unattributed_requirements``. A missing ledger gives none. FleetRepoError when the fleet
    registry cannot be read."""
    counts: Counter[str] = Counter()
    requirements: dict[OutcomeVerdictKey, tuple[str, tuple[str, ...], datetime]] = {}
    seen: set[OutcomeVerdictKey] = set()
    identity = _identity_per_read()
    with pinned_catalog_reading():
        for entry in _outcome_lines(batch_state_dir / ROWS_DIR / OUTCOMES_FILE, Counter()):
            if entry["kind"] != "verdict_requirement":
                continue
            key = verdict_outcome_key(entry, entry["started_at"], identity=identity)
            if key in seen:
                continue
            seen.add(key)
            task_id, repo_id, pr, head, started_at = key
            started_floor = started_at.replace(microsecond=0)
            pub_times = [
                pub_at
                for pub in publications.get(task_id, ())
                if pub["pr"] == pr
                and pub["head"] == head
                and pub["verdict"] in _REJECTED_PUBLISHED_VERDICTS
                and identity(pub["repository"]) == repo_id
                and (pub_at := timestamp(pub["published_at"])) is not None
                and pub_at >= started_floor
            ]
            if not pub_times:
                counts["unpublished_requirements"] += 1
                continue
            reviewer = entry.get(_OUTCOME_REVIEWER_MODEL)
            if reviewer is None:
                counts["unattributed_requirements"] += 1
                continue
            requirements[key] = (
                model_id(reviewer),
                tuple(entry["finding_ids"]),
                min(pub_times),
            )
    return requirements, counts


def read_finding_outcomes(batch_state_dir: Path) -> tuple[
        dict[OutcomeFindingKey, tuple[str, str, datetime]], dict[OutcomeFindingKey, datetime], Counter[str]]:
    """The attributed run-bound labels (each keyed by (review task, repository identity, PR, finding id, head,
    started_at) to (reviewer model, label, recorded time)), the earliest contest time of each run-bound contested
    finding, and read counts. A missing ledger gives none. Legacy lines written without ``reviewer_model`` or run
    binding (``head`` and ``started_at``) are not malformed and count in ``unattributed_labels`` or
    ``unbound_contests`` without joining another ledger or suppressing another run. A run-bound label this release
    does not know counts in ``unknown_labels``, is attributed to no reviewer, and holds its finding like any first
    label. FleetRepoError when the fleet registry cannot be read. A second, different run-bound label for a finding
    that already has one does not replace it; it counts in ``conflicting_labels``."""
    counts: Counter[str] = Counter()
    labels: dict[OutcomeFindingKey, tuple[str, str, datetime]] = {}
    unknown: set[OutcomeFindingKey] = set()
    contests: dict[OutcomeFindingKey, datetime] = {}
    identity = _identity_per_read()
    with pinned_catalog_reading():
        for entry in _outcome_lines(batch_state_dir / ROWS_DIR / OUTCOMES_FILE, counts):
            if entry["kind"] in {"verdict_requirement", "verdict_label"}:
                continue
            repo_id = identity(entry["repository"])
            moment = cast(datetime, timestamp(entry["recorded_at"]))
            if entry["kind"] == "label":
                reviewer = entry.get(_OUTCOME_REVIEWER_MODEL)
                if reviewer is None or "head" not in entry:
                    counts["unattributed_labels"] += 1
                    continue
                finding_key: OutcomeFindingKey = (
                    entry["task_id"], repo_id, entry["pr"], entry["finding_id"],
                    entry["head"], cast(datetime, timestamp(entry["started_at"])),
                )
                if entry["label"] not in FINDING_OUTCOME_LABELS:
                    counts["unknown_labels"] += 1
                    if finding_key not in labels:
                        unknown.add(finding_key)
                elif finding_key in unknown:
                    counts["conflicting_labels"] += 1
                else:
                    held = labels.get(finding_key)
                    if held is None:
                        labels[finding_key] = FindingOutcomeLabel(
                            model_id(reviewer), entry["label"], moment, entry.get(_OUTCOME_FINDING_CLASS),
                        )
                    elif held[1] != entry["label"]:
                        counts["conflicting_labels"] += 1
            elif entry["kind"] == "resolution":
                counts["resolutions"] += 1
                continue
            else:
                if "head" not in entry:
                    counts["unbound_contests"] += 1
                    continue
                finding_key = (
                    entry["task_id"], repo_id, entry["pr"], entry["finding_id"],
                    entry["head"], cast(datetime, timestamp(entry["started_at"])),
                )
                previous = contests.get(finding_key)
                if previous is None or moment < previous:
                    contests[finding_key] = moment
    return labels, contests, counts


def read_finding_class_entries(batch_state_dir: Path) -> tuple[list[dict[str, Any]], Counter[str]]:
    """Read attributed, run-bound ``kind == 'label'`` rows carrying ``finding_class``.

    Deduplicates by finding key ``(task_id, repository_identity, pr, finding_id, head, started_at)`` so
    the first recorded label (including unknown-label holds) matches ``read_finding_outcomes``. Preserves
    the recorded ``repository`` slug for reporting. Never touches the model catalog. Raises
    ``FleetRepoError`` when the fleet repository registry cannot be read.
    """
    counts: Counter[str] = Counter()
    seen: set[OutcomeFindingKey] = set()
    entries: list[dict[str, Any]] = []
    identity = _identity_per_read()
    for entry in _outcome_lines(batch_state_dir / ROWS_DIR / OUTCOMES_FILE, counts):
        if entry["kind"] != "label":
            continue
        if entry.get(_OUTCOME_REVIEWER_MODEL) is None or "head" not in entry:
            counts["unattributed_labels"] += 1
            continue
        repo_id = identity(entry["repository"])
        finding_key: OutcomeFindingKey = (
            entry["task_id"], repo_id, entry["pr"], entry["finding_id"],
            entry["head"], cast(datetime, timestamp(entry["started_at"])),
        )
        if finding_key in seen:
            continue
        seen.add(finding_key)
        finding_class = entry.get(_OUTCOME_FINDING_CLASS)
        if finding_class is None or entry["label"] not in FINDING_OUTCOME_LABELS:
            continue
        entries.append({
            "repository": entry["repository"],
            "repo_id": repo_id,
            "pr": entry["pr"],
            "finding_id": entry["finding_id"],
            "label": entry["label"],
            "finding_class": finding_class,
            "recorded_at": cast(datetime, timestamp(entry["recorded_at"])),
        })
    return entries, counts


def read_finding_resolutions(batch_state_dir: Path) -> tuple[dict[OutcomeFindingKey, dict[str, Any]], Counter[str]]:
    """The first later-approval diff resolution (``kind == 'resolution'``) of each run-bound blocking finding, and
    read counts. A missing ledger gives none. FleetRepoError when the fleet registry cannot be read."""
    counts: Counter[str] = Counter()
    resolutions: dict[OutcomeFindingKey, dict[str, Any]] = {}
    identity = _identity_per_read()
    with pinned_catalog_reading():
        for entry in _outcome_lines(batch_state_dir / ROWS_DIR / OUTCOMES_FILE, counts):
            if entry["kind"] != "resolution":
                continue
            repo_id = identity(entry["repository"])
            finding_key: OutcomeFindingKey = (
                entry["task_id"], repo_id, entry["pr"], entry["finding_id"],
                entry["head"], cast(datetime, timestamp(entry["started_at"])),
            )
            if finding_key not in resolutions:
                resolutions[finding_key] = {
                    "reviewer_model": model_id(entry["reviewer_model"]),
                    "outcome": entry["outcome"],
                    "resolved_by": entry["resolved_by"],
                    "resolved_head": entry["resolved_head"],
                    "recorded_at": cast(datetime, timestamp(entry["recorded_at"])),
                }
    counts["resolutions"] = len(resolutions)
    return resolutions, counts


def refresh_fleet_readings() -> None:
    """Forget cached fleet-repository readings so the next lookup reads the registry afresh."""
    _fleet_repo_visibility.cache_clear()
    _visibility_registry.cache_clear()
    clear_repository_cache()


def refresh_readings() -> None:
    """Forget every catalog reading this module and the fleet registry keep, so their next use revalidates.

    ``load_model_catalog`` keeps its own stat-validated cache (invalidated automatically when
    ``model_catalog.yaml`` or its runtime override changes on disk, and never caching errors), so
    clearing it here would force unrelated request paths to re-parse the catalog under contention.
    A collection calls ``refresh_fleet_readings`` and pins a fresh model-catalog reading via
    ``pinned_catalog_reading(fresh=True)`` so a failed or valid reading is never reused across
    collections and concurrent collections never clobber each other.
    """
    model_catalog_reading.cache_clear()
    retired_subscription_model.cache_clear()
    _public_data_classes.cache_clear()
    refresh_fleet_readings()


def fleet_catalog() -> dict[str, FleetRepo] | None:
    """The fleet repository catalog, or None when it cannot be read (no publication then matches a row)."""
    try:
        return load_fleet_repos()
    except Exception:  # fail closed: an unreadable catalog matches no publication
        return None


def repository_keys(repos: Mapping[str, FleetRepo] | None) -> dict[str, str]:
    """Each registered GitHub ``owner/name``, lowercased, to its fleet repository key (the rows' ``repo``); empty
    without a catalog."""
    return {
        slug.lower(): key
        for key, repo in (repos or {}).items()
        for slug in repo.slugs
        if slug.isascii()
    }


_LABEL_FIELDS = ("harness", "model", "effort", "role", "class", "status", "repo")


def _sanitised(row: dict[str, Any]) -> dict[str, Any]:
    """A row as read, with every label revalidated, so a damaged file never puts free text in a label."""
    for name in _LABEL_FIELDS:
        value = row.get(name)
        if name == "model":
            row[name] = model_label(value)
        elif name == "class" and isinstance(value, str) and value.count("/") == 1:
            row[name] = "/".join(label(part) for part in value.split("/"))
        else:
            row[name] = label(value)
    author = row.get("author_model")
    row["author_model"] = model_label(author) if author is not None else None
    resolved = row.get("resolved_model")
    row["resolved_model"] = model_label(resolved) if resolved is not None else None
    data_class = row.get("data_class")
    row["data_class"] = label(data_class) if data_class is not None else None
    return row


# Every stored number is at most a signed 64-bit integer, so no sum or ratio over any number of rows overflows a
# float or serializes as infinity.
MAX_VALUE = 2**63 - 1


def _count_value(value: object) -> bool:
    return type(value) is int and 0 <= value <= MAX_VALUE


def _measure(value: object, top: float = MAX_VALUE) -> bool:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    return 0 <= value <= top  # NaN fails both comparisons; an integer of any size compares exactly


def _optional(value: object, check: Any) -> bool:
    return value is None or check(value)


def _reading_ok(value: object) -> bool:
    return value == "unknown" or (isinstance(value, dict) and value.keys() == {"remaining_pct"}
                                  and _measure(value["remaining_pct"], 100))


def _sha(value: object) -> bool:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def _sample_ok(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= MAX_SAMPLE_CHARS
        and not any(_needs_escape(ch) for ch in value)
        and _sample_text_cleared(value)
    )


def _review_ok(review: object, *, role: object, status: object, repo: object, data_class: object,
               check_sample_visibility: bool = True) -> bool:
    if review is None:
        return True
    if role != "review" or status != "done" or not isinstance(review, dict):
        return False
    verdict = review.get("verdict")
    if not isinstance(verdict, str) or verdict not in VERDICTS:
        return False
    priorities = review.get("priorities")
    if not _optional(priorities, lambda p: isinstance(p, dict)
                     and all(k in PRIORITIES and _count_value(n) for k, n in p.items())):
        return False
    if review.keys() == {"verdict", "priorities"}:
        return True
    if review.keys() in (
        {"verdict", "priorities", "blocking_paths"},
        {"verdict", "priorities", "blocking_paths", "blocking_total", "blocking_with_fix"},
    ):
        paths = review["blocking_paths"]
        blocking_count = sum(priorities.get(p, 0) for p in BLOCKING_PRIORITIES) if isinstance(priorities, dict) else -1
        base_ok = (verdict != "unparsed" and isinstance(priorities, dict) and isinstance(paths, list)
                   and all(isinstance(p, str) and _PATH_DIGEST.fullmatch(p) for p in paths)
                   and len(paths) == blocking_count)
        if not base_ok:
            return False
        if "blocking_total" in review:
            bt = review["blocking_total"]
            bf = review["blocking_with_fix"]
            return _count_value(bt) and _count_value(bf) and bf <= bt and bt == blocking_count
        return True
    if verdict != "unparsed" or priorities is not None or review.keys() != {
        "verdict", "priorities", "unparsed_reason", "unparsed_sample",
    }:
        return False
    reason = review["unparsed_reason"]
    sample = review["unparsed_sample"]
    if not isinstance(reason, str) or reason not in UNPARSED_REASONS:
        return False
    if reason in ("missing_result", "too_big"):
        return sample is None
    # The writer's eligibility rule again: a public repository, and a catalogued public data class when one is named.
    # Both are catalog facts; a reader that must not depend on a catalog skips them and keeps the sample shape check.
    if check_sample_visibility and (not _repo_is_public(repo) or (
            data_class is not None and (not isinstance(data_class, str) or data_class not in _public_data_classes()))):
        return sample is None
    return _optional(sample, _sample_ok)


def _well_formed(row: Mapping[str, Any], *, check_sample_visibility: bool = True) -> bool:
    """Whether every nested value has the shape ``summary_row`` writes; a damaged row is skipped, never trusted.

    ``check_sample_visibility=False`` reads no catalog: an unparsed-reply sample is checked for its own shape only,
    not for the repository and data-class visibility the writer applied when it stored it.
    """
    tokens_ = row.get("tokens")
    allowance = row.get("allowance")
    review = row.get("review")
    landing = row.get("landing")
    return all((
        all(_optional(row.get(name), lambda v: timestamp(v) is not None) for name in ("started_at", "finished_at")),
        _optional(row.get("duration_s"), _measure),
        _optional(row.get("never_started_reason"), lambda v: isinstance(v, str) and v in _REFUSAL_CODES
                  and row.get("status") == NEVER_STARTED),
        _optional(row.get("counts_as_lost"), lambda v: type(v) is bool),
        _optional(row.get("no_deliverable_cause"), lambda v: isinstance(v, str) and v in NO_DELIVERABLE_CAUSES
                  and row.get("status") == "no_deliverable"),
        isinstance(tokens_, dict) and tokens_.keys() == {"fresh_input", "cached_input", "output"}
        and all(_count_value(v) for v in tokens_.values()),
        _optional(row.get("usage_known"), lambda v: type(v) is bool),
        _optional(row.get("mode"), lambda v: isinstance(v, str) and _LABEL.fullmatch(v) is not None and ".." not in v),
        _optional(row.get("research_role"), lambda v: isinstance(v, str) and _LABEL.fullmatch(v) is not None and ".." not in v),
        _optional(row.get("implementation"), lambda v: type(v) is bool and (not v or row.get("role") == "write")),
        _optional(allowance, lambda a: isinstance(a, dict) and a.keys() == {"pool", "start", "finish"}
                  and (a["pool"] is None or (isinstance(a["pool"], str) and a["pool"] in POOLS))
                  and _reading_ok(a["start"]) and _reading_ok(a["finish"])),
        _review_ok(review, role=row.get("role"), status=row.get("status"), repo=row.get("repo"),
                   data_class=row.get("data_class"), check_sample_visibility=check_sample_visibility),
        _optional(row.get("review_evidence_absent"), lambda flag: flag is True and row.get("role") == "review"
                  and row.get("status") != NEVER_STARTED and (review is None or (
                      isinstance(review, dict) and review.get("verdict") == "unparsed"))),
        _optional(row.get("pr"), _count_value),
        _optional(row.get("repository"), lambda v: isinstance(v, str) and REPOSITORY_SLUG.fullmatch(v) is not None),
        _optional(row.get("pinned_head"), _sha),
        _optional(landing, lambda d: isinstance(d, dict) and d.keys() == {"pr", "merge_sha"}
                  and _count_value(d["pr"]) and _sha(d["merge_sha"])),
        _optional(row.get("source_mtime_ns"), _count_value),
        _optional(row.get("run_nonce"), lambda v: isinstance(v, str) and _RUN_NONCE.fullmatch(v) is not None),
        _optional(row.get("resolved_model_known"), lambda v: type(v) is bool),
        _optional(row.get("resolved_model"), lambda v: isinstance(v, str) and row.get("resolved_model_known") is True),
        _optional(row.get("credited_commits"), lambda v: isinstance(v, list) and all(_sha(sha) for sha in v)),
    ))


def read_rows(batch_state_dir: Path, *, independent: bool = False) -> tuple[list[dict[str, Any]], Counter[str]]:
    """Every task's latest row (a later line of a task id supersedes an earlier one), and read counts."""
    batch = collector_task_batch(batch_state_dir / "tasks")
    if batch is None or independent:
        # Public metrics always read independently and re-authorize the latest
        # version of each row. Never hand a public caller the trusted flight.
        return _read_rows(batch_state_dir)
    with pinned_catalog_reading():
        public, slugs, default = _fleet_repo_visibility()
        key = ("trusted-model-rows", public, frozenset(slugs.items()), default, _public_data_classes())
        rows, counts = batch.once(key, lambda: _read_rows(batch_state_dir), timeout=40)
        return rows.copy(), counts.copy()


@dataclass(frozen=True)
class _RowPrefix:
    digest: bytes
    valid: int
    malformed: int
    # Latest valid line numbers in first-seen task order. No task ids, samples or row bodies cross the pipe.
    positions: array[int]
    public_repos: frozenset[str]
    public_classes: frozenset[str]


@dataclass
class CollectorRowIndex:
    """One analytics child's reading, passed back to the next child of the same audience."""

    prefix: _RowPrefix | None = None

    @contextmanager
    def use(self) -> Iterator[None]:
        with _collector_rows.set(self):
            yield


_collector_rows: ContextVar[CollectorRowIndex | None] = ContextVar("collector_rows", default=None)


def _read_rows(batch_state_dir: Path) -> tuple[list[dict[str, Any]], Counter[str]]:
    counts: Counter[str] = Counter()
    latest: dict[str, dict[str, Any]] = {}
    try:
        fd = _open(rows_path(batch_state_dir), os.O_RDONLY)
    except FileNotFoundError:
        counts["missing"] += 1
        return [], counts
    with os.fdopen(fd, "rb") as stream:
        if (index := _collector_rows.get()) is not None:
            with pinned_catalog_reading():
                return _collector_read(stream, index)
        _index_rows(stream, latest, counts)
    counts["rows"] = len(latest)
    return list(latest.values()), counts


def _parsed_row(line: bytes) -> dict[str, Any] | None:
    try:
        row = _load_line(line)
    except (ValueError, RecursionError):
        return None
    if (not isinstance(row, dict) or row.get("schema") != ROW_SCHEMA or not valid_task_id(row.get("task_id"))
            or not _well_formed(row)):
        return None
    return _sanitised(row)


def _collector_read(stream: BinaryIO, index: CollectorRowIndex) -> tuple[list[dict[str, Any]], Counter[str]]:
    """Reuse only the positions and checks of survivors of a byte-identical prefix under the same sample rules.

    Hash the very bytes being parsed. A changed or shortened prefix (including a completed partial line)
    discards the tentative result. Always parse the tail, even when a file was replaced between reads.
    """
    public = _fleet_repo_visibility()[0]
    classes = _public_data_classes()
    prefix = index.prefix
    digest = hashlib.sha256()
    latest: dict[str, dict[str, Any]] = {}
    positions: dict[str, int] = {}
    valid = malformed = 0
    if prefix is not None and (prefix.public_repos, prefix.public_classes) == (public, classes):
        keep = set(prefix.positions)
        found = {}
        for number, line in enumerate(islice(stream, prefix.valid + prefix.malformed)):
            digest.update(line)
            if number in keep:
                try:
                    found[number] = _load_line(line)
                except (ValueError, RecursionError):  # not the line that was checked: the hash differs too
                    break
        if digest.digest() == prefix.digest and len(found) == len(keep):
            for number in prefix.positions:
                # The same bytes passed _well_formed under the same catalog in the reading that kept them.
                kept = _sanitised(found[number])
                latest[kept["task_id"]] = kept
                positions[kept["task_id"]] = number
            valid, malformed = prefix.valid, prefix.malformed
        else:
            stream.seek(0)
            digest = hashlib.sha256()
        del found, keep

    for number, line in enumerate(stream, valid + malformed):
        digest.update(line)
        if (row := _parsed_row(line)) is None:
            malformed += 1
            continue
        valid += 1
        latest[row["task_id"]] = row
        positions[row["task_id"]] = number
    index.prefix = _RowPrefix(digest.digest(), valid, malformed, array("Q", positions.values()), public, classes)
    counts = Counter(rows=len(latest))
    if valid:
        counts["lines"] = valid
    if malformed:
        counts["malformed_lines"] = malformed
    return list(latest.values()), counts


def _index_rows(lines: Iterable[bytes], latest: dict[str, dict[str, Any]], counts: Counter[str]) -> None:
    """Put each well-formed row in ``latest`` under its task id; a later line supersedes an earlier one."""
    with pinned_catalog_reading():
        for line in lines:
            if (row := _parsed_row(line)) is None:
                counts["malformed_lines"] += 1
                continue
            counts["lines"] += 1
            latest[row["task_id"]] = row


def _settled_records(tasks_dir: Path, counts: Counter[str]) -> Iterator[tuple[Path, dict[str, Any], int]]:
    seen: set[str] = set()
    for path in iter_task_records(tasks_dir, include_archive=True):
        if path.name.endswith(".write-boundary.json") or ".sandbox." in path.name:
            continue
        try:
            # Stat first: a write after the stat is newer than this read, so its own row outranks this one.
            mtime_ns = os.stat(path).st_mtime_ns
            record = read_cached_task_record(path, tasks_dir=tasks_dir, retain=False)
        except (OSError, ValueError, TypeError, RecursionError):
            counts["unreadable"] += 1
            continue
        if not isinstance(record, dict) or not isinstance(record.get("task_id"), str):
            continue
        if not valid_task_id(record["task_id"]):
            counts["invalid_task_id"] += 1
            continue
        if record["task_id"] in seen:  # the hot record outranks an archived copy
            counts["duplicate_task_ids"] += 1
            continue
        seen.add(record["task_id"])
        yield path, record, mtime_ns


def _stale(present: Mapping[str, Any] | None, candidate: Mapping[str, Any]) -> bool:
    """Refresh missing or older rows, or a row of the same record version that its sidecar no longer supports.

    A row shows only what its record and sidecar prove when it is written: nothing is carried over from a stored
    row, so a sidecar that is gone, replaced or unreadable now yields the row it yields on its own.
    """
    if present is None:
        return True
    stored = present.get("source_mtime_ns")
    source = candidate["source_mtime_ns"]
    if not isinstance(stored, int) or stored < source:
        return True
    return stored == source and any(present.get(key) != candidate.get(key) for key in (
        "role", "class", "mode", "research_role", "review", "effort", "pinned_head",
        "never_started_reason", "no_deliverable_cause", "counts_as_lost",
        "review_evidence_absent", "usage_known", "implementation", "tokens", "credited_commits",
    ))


def backfill(tasks_dir: Path, batch_state_dir: Path, *, dry_run: bool = False) -> dict[str, int]:
    """Add a row for every settled record without a current one; idempotent. Records and stored rows are read outside the lock.

    A new last line supersedes an older record version, or a row whose review its record's sidecar no longer gives.
    """
    counts: Counter[str] = Counter()
    candidates: list[tuple[Path, dict[str, Any], dict[str, Any]]] = []
    with pinned_catalog_reading():
        for path, record, mtime_ns in _settled_records(tasks_dir, counts):
            row = summary_row(path, record, mtime_ns)
            if row is None:
                counts["active_or_foreign"] += 1
                continue
            candidates.append((path, record, row))
        counts["settled_records"] = len(candidates)
        if dry_run:
            present = {row["task_id"]: row for row in read_rows(batch_state_dir)[0]}
            counts["would_add"] = sum(row["task_id"] not in present for _, _, row in candidates)
            counts["would_refresh"] = sum(row["task_id"] in present and _stale(present[row["task_id"]], row)
                                          for _, _, row in candidates)
            return dict(sorted(counts.items()))
        latest: dict[str, dict[str, Any]] = {}
        written: Counter[str] = Counter()
        with _LedgerLines(rows_path(batch_state_dir)) as ledger:
            _index_rows(ledger.unread(), latest, Counter())
            due = [item for item in candidates if _stale(latest.get(item[2]["task_id"]), item[2])]
            for start in range(0, len(due), _BACKFILL_BATCH):
                if start:
                    # Longer than a waiting writer's poll interval, so it gets the lock between two batches.
                    time.sleep(2 * _LOCK_POLL_S)  # nosemgrep: python.lang.best-practice.arbitrary-sleep
                with _locked(batch_state_dir) as path:
                    _index_rows(ledger.unread(locked=True), latest, Counter())
                    lines = []
                    for source, record, row in due[start:start + _BACKFILL_BATCH]:
                        stored = latest.get(row["task_id"])
                        if _stale(stored, row):
                            # Role and the payload can both follow the sidecar, including when the unlocked
                            # payload is null. Re-read under the lock before this row replaces a stored one.
                            row = summary_row(source, record, row["source_mtime_ns"]) or row
                        if _stale(stored, row):
                            lines.append(_line(row))
                            written["added" if stored is None else "refreshed"] += 1
                    if lines:
                        # Appended, never rewritten: a last line supersedes an older row of its task id.
                        _append_line(path, b"".join(lines))
        counts["added"], counts["refreshed"] = written["added"], written["refreshed"]
        counts["already_present"] = len(candidates) - written.total()
    return dict(sorted(counts.items()))


# The Ruff check-attempt ledger (#1615, report-only). ``ruff-attempts.jsonl`` holds one receipt line per observed
# version of a CI ``Ruff`` check-run attempt; ``ruff-collector.json`` holds the collector's frozen
# ``pilot_window_start``, its last clean watermark, the runs it still revisits and every interval it could not read
# whole. Their one writer is the scheduled ``import-ruff-attempts`` subcommand (receipts and state are written under
# ``rows.lock``; ``ruff-collector.lock`` keeps two collectors apart); the Monitor route only reads them and never
# reaches GitHub. Receipts carry labels, counts, timestamps, PR numbers, commit SHAs and Ruff rule codes: no file
# path, message or log text. Nothing here gates a merge.
RUFF_SCHEMA = "ruff-attempt.v1"
RUFF_STATE_SCHEMA = "ruff-collector.v1"
RUFF_FILE = "ruff-attempts.jsonl"
RUFF_STATE_FILE = "ruff-collector.json"
RUFF_COLLECTOR_LOCK = "ruff-collector.lock"
RUFF_CHECK_NAME = "Ruff"
RUFF_WORKFLOW = "ci-gate.yml"
# The step names of the CI Gate ``Ruff`` job (.github/workflows/ci-gate.yml): setup, then the lint, then the guards.
RUFF_STEP = "Ruff check lu_machinery/"
GUARD_STEPS = ("Refuse unbounded JSON readers", "Refuse new state path literals",
               "Refuse non-empty CHANGELOG.md Unreleased section")
# A change to one of these files can change what Ruff reports in files the pull request never touched.
RUFF_CONFIG_FILES = frozenset({"pyproject.toml", "ruff.toml", ".ruff.toml"})
# Precedence order: an attempt takes the first bucket whose evidence it has.
RUFF_BUCKETS = ("cancelled_or_superseded", "infrastructure_failure", "missing_or_reused_evidence", "guard_failure",
                "ruff_code_failure", "base_only_ruff_failure", "ambiguous_base_or_merge_context", "ruff_pass")
FINDING_ORIGINS = frozenset({"pr", "base", "unresolved"})
# Ruff's GitHub output titles an annotation ``ruff (I001)`` (CI Gate, Ruff 0.15); a rule name such as
# ``invalid-syntax`` takes the code's place for a parse error.
_RUFF_CODE = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,39}\Z")
_RULE_TITLE = re.compile(r"[Rr]uff \(([A-Za-z][A-Za-z0-9-]{0,39})\)\Z")
# ``ruff check lu_machinery`` reports repository-relative paths under the checked tree; anything else is unresolved.
_LINTED_PATH = re.compile(r"lu_machinery/(?:[^/\x00]+/)*[^/\x00]+\Z")
_RUFF_KEYS = frozenset({
    "schema", "repository", "repository_id", "pr", "measured_head_sha", "check_name", "check_run_id", "run_id",
    "run_attempt", "started_at", "completed_at", "status", "conclusion", "steps", "findings", "base_sha",
    "tested_sha", "head_commits", "diff_size", "check_version", "observed_at",
})


def ruff_identity(receipt: Mapping[str, Any]) -> tuple[int, int, str, str, int]:
    """The stable attempt identity; a late ``base_sha`` or ``tested_sha`` never makes a second attempt."""
    return (receipt["repository_id"], receipt["pr"], receipt["measured_head_sha"], receipt["check_name"],
            receipt["check_run_id"])


def _steps_ok(steps: object) -> bool:
    return steps is None or (isinstance(steps, list) and all(
        isinstance(step, dict) and step.keys() == {"number", "name", "status", "conclusion"}
        and _count_value(step["number"]) and isinstance(step["name"], str) and len(step["name"]) <= 200
        and isinstance(step["status"], str) and _optional(step["conclusion"], lambda v: isinstance(v, str))
        for step in steps))


def _findings_ok(findings: object) -> bool:
    return findings is None or (isinstance(findings, list) and all(
        isinstance(item, dict) and item.keys() == {"code", "origin"} and isinstance(item["code"], str)
        and _RUFF_CODE.fullmatch(item["code"]) is not None and item["origin"] in FINDING_ORIGINS
        for item in findings))


def _ruff_ok(receipt: object) -> bool:
    if not isinstance(receipt, dict) or receipt.keys() != _RUFF_KEYS or receipt["schema"] != RUFF_SCHEMA:
        return False
    return all((
        isinstance(receipt["repository"], str) and REPOSITORY_SLUG.fullmatch(receipt["repository"]) is not None,
        _count_value(receipt["repository_id"]), _count_value(receipt["pr"]), _sha(receipt["measured_head_sha"]),
        isinstance(receipt["check_name"], str) and _LABEL.fullmatch(receipt["check_name"]) is not None,
        _count_value(receipt["check_run_id"]), _optional(receipt["run_id"], _count_value),
        _optional(receipt["run_attempt"], _count_value),
        all(_optional(receipt[name], lambda v: timestamp(v) is not None)
            for name in ("started_at", "completed_at", "observed_at")),
        receipt["observed_at"] is not None,
        isinstance(receipt["status"], str) and _LABEL.fullmatch(receipt["status"]) is not None,
        _optional(receipt["conclusion"], lambda v: isinstance(v, str) and _LABEL.fullmatch(v) is not None),
        _steps_ok(receipt["steps"]), _findings_ok(receipt["findings"]),
        _optional(receipt["base_sha"], _sha), _optional(receipt["tested_sha"], _sha),
        _optional(receipt["head_commits"], lambda v: isinstance(v, list) and all(_sha(sha) for sha in v)),
        _optional(receipt["diff_size"], _count_value),
        _optional(receipt["check_version"], lambda v: isinstance(v, str) and _LABEL.fullmatch(v) is not None),
    ))


def classify_ruff_attempt(receipt: Mapping[str, Any]) -> str:
    """The one bucket of an attempt, in ``RUFF_BUCKETS`` precedence; each outcome needs only its own evidence.

    A proven setup failure before the lint is ``infrastructure_failure`` even without findings, and a lint failure
    with complete findings whose base attribution is unresolved is ``ambiguous_base_or_merge_context``, never
    missing evidence. ``ruff_pass`` needs positive step evidence: the lint step and every guard step succeeded.
    """
    conclusion = receipt.get("conclusion")
    if receipt.get("status") == "completed" and conclusion in {"cancelled", "stale"}:
        return "cancelled_or_superseded"
    steps = receipt.get("steps")
    if receipt.get("status") != "completed" or conclusion == "skipped" or not steps or any(
            step["status"] != "completed" for step in steps):
        # Still running, skipped because main-proof reused a tree, or step evidence missing or truncated.
        return "missing_or_reused_evidence"
    named = Counter(step["name"] for step in steps)
    lint = [step for step in steps if step["name"] == RUFF_STEP]
    if named[RUFF_STEP] != 1 or any(named[name] > 1 for name in GUARD_STEPS):
        return "missing_or_reused_evidence"
    lint_step = lint[0]
    if lint_step["conclusion"] == "skipped" and any(
            step["number"] < lint_step["number"] and step["conclusion"] == "failure" for step in steps):
        return "infrastructure_failure"
    if lint_step["conclusion"] == "success":
        guards = {step["name"]: step["conclusion"] for step in steps if step["name"] in GUARD_STEPS}
        if any(value == "failure" for value in guards.values()):
            return "guard_failure"
        if len(guards) == len(GUARD_STEPS) and all(value == "success" for value in guards.values()):
            return "ruff_pass"
        return "missing_or_reused_evidence"
    findings = receipt.get("findings")
    if lint_step["conclusion"] != "failure" or not findings:
        return "missing_or_reused_evidence"
    origins = {finding["origin"] for finding in findings}
    if "pr" in origins:
        return "ruff_code_failure"
    if origins == {"base"}:
        return "base_only_ruff_failure"
    return "ambiguous_base_or_merge_context"


def ruff_complete(receipt: Mapping[str, Any]) -> bool:
    """Whether the receipt carries the evidence its own outcome needs."""
    return classify_ruff_attempt(receipt) != "missing_or_reused_evidence"


def _ruff_rank(receipt: Mapping[str, Any]) -> tuple[bool, bool, int, str, str]:
    """Complete beats incomplete; then more evidence (a head commit list, then more resolved finding origins), so a
    later read that lost the comparison never replaces a proved outcome; then the later observation; then the line
    digest, so any order of the same lines selects the same receipt."""
    resolved = sum(finding["origin"] != "unresolved" for finding in receipt["findings"] or [])
    return (ruff_complete(receipt), receipt["head_commits"] is not None, resolved, receipt["observed_at"],
            hashlib.sha256(_line(receipt)).hexdigest())


def ruff_path(batch_state_dir: Path) -> Path:
    return batch_state_dir / ROWS_DIR / RUFF_FILE


def _ruff_lines(path: Path, counts: Counter[str]) -> list[dict[str, Any]]:
    try:
        fd = _open(path, os.O_RDONLY)
    except FileNotFoundError:
        counts["missing"] += 1
        return []
    lines = []
    with os.fdopen(fd, "rb") as stream:
        for raw in stream:
            try:
                receipt = _load_line(raw)
            except (ValueError, RecursionError):
                counts["malformed_lines"] += 1
                continue
            if not _ruff_ok(receipt):
                counts["malformed_lines"] += 1
                continue
            counts["lines"] += 1
            lines.append(receipt)
    return lines


def read_ruff_attempts(batch_state_dir: Path) -> tuple[list[dict[str, Any]], Counter[str]]:
    """One winning receipt per stable attempt identity (``_ruff_rank``), and read counts."""
    counts: Counter[str] = Counter()
    winners: dict[tuple[int, int, str, str, int], dict[str, Any]] = {}
    for receipt in _ruff_lines(ruff_path(batch_state_dir), counts):
        key = ruff_identity(receipt)
        if key not in winners or _ruff_rank(receipt) > _ruff_rank(winners[key]):
            winners[key] = receipt
    counts["attempts"] = len(winners)
    return [winners[key] for key in sorted(winners)], counts


def _observation(receipt: Mapping[str, Any]) -> bytes:
    """What a receipt observed: its line without ``observed_at``, so re-reading an unchanged attempt is no news."""
    return _line({key: value for key, value in receipt.items() if key != "observed_at"})


def record_ruff_attempts(batch_state_dir: Path, receipts: Iterable[Mapping[str, Any]]) -> int:
    """Append each well-formed receipt whose observation the ledger does not already hold; returns the lines added.

    Append-only: a replayed receipt, or a revisit that saw the same attempt again, adds nothing, and an incomplete
    receipt never replaces a complete one because the reader, not the writer, selects the winner.
    """
    receipts = list(receipts)
    if not all(_ruff_ok(receipt) for receipt in receipts):
        raise ValueError("malformed Ruff attempt receipt")
    return _append_absent(batch_state_dir, RUFF_FILE, [(_observation(receipt), _line(receipt)) for receipt in receipts],
                          _ruff_ok, _observation, None)


def _state_path(batch_state_dir: Path) -> Path:
    return batch_state_dir / ROWS_DIR / RUFF_STATE_FILE


def _interval_ok(item: object) -> bool:
    return (isinstance(item, dict) and item.keys() == {"since", "until", "reason"}
            and timestamp(item["since"]) is not None and timestamp(item["until"]) is not None
            and isinstance(item["reason"], str) and _LABEL.fullmatch(item["reason"]) is not None)


def _known_run_ok(item: object) -> bool:
    return (isinstance(item, dict) and item.keys() == {"created_at", "done", "pr", "base_sha", "attempts"}
            and timestamp(item["created_at"]) is not None and type(item["done"]) is bool
            and _optional(item["pr"], _count_value) and _optional(item["base_sha"], _sha)
            and _count_value(item["attempts"]))


def read_ruff_state(batch_state_dir: Path) -> dict[str, Any] | None:
    """The collector state, or None when absent; a damaged state raises ValueError (it is never guessed)."""
    try:
        fd = _open(_state_path(batch_state_dir), os.O_RDONLY)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(MAX_RESULT_BYTES + 1)
    if len(raw) > MAX_RESULT_BYTES:
        raise ValueError("the Ruff collector state is too large")
    state = _load_line(raw)
    if not (isinstance(state, dict) and state.get("schema") == RUFF_STATE_SCHEMA
            and isinstance(state.get("repository"), str) and REPOSITORY_SLUG.fullmatch(state["repository"])
            and timestamp(state.get("pilot_window_start")) is not None
            and _optional(state.get("watermark"), lambda v: timestamp(v) is not None)
            and isinstance(state.get("incomplete_intervals"), list)
            and all(_interval_ok(item) for item in state["incomplete_intervals"])
            and isinstance(state.get("known_runs"), dict)
            and all(key.isdigit() and _known_run_ok(item) for key, item in state["known_runs"].items())):
        raise ValueError("the Ruff collector state is malformed")
    return state


def _write_state(batch_state_dir: Path, state: Mapping[str, Any]) -> None:
    with _locked(batch_state_dir) as rows_file:
        path = rows_file.with_name(RUFF_STATE_FILE)
        temporary = path.with_name(f".{RUFF_STATE_FILE}.{os.getpid()}.{time.time_ns()}.tmp")
        try:
            with os.fdopen(_open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "wb") as stream:
                stream.write(_line(state))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def added_lines(patch: object) -> set[int] | None:
    """The new-side line numbers a unified-diff patch adds, or None when there is no readable patch."""
    if not isinstance(patch, str):
        return None
    added: set[int] = set()
    line_no = None
    for line in patch.splitlines():
        if line.startswith("@@"):
            match = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
            if match is None:
                return None
            line_no = int(match[1])
        elif line_no is None or line.startswith("\\"):
            continue
        elif line.startswith("+"):
            added.add(line_no)
            line_no += 1
        elif not line.startswith("-"):
            line_no += 1
    return added


def _whole_files(comparison: Mapping[str, Any] | None) -> dict[str, Mapping[str, Any]] | None:
    """A comparison's files by name, or None unless the list is provably whole (GitHub stops at 300, silently)."""
    if comparison is None:
        return None
    files: dict[str, Mapping[str, Any]] = {item["filename"]: item for item in comparison["files"]
                                           if isinstance(item, dict) and isinstance(item.get("filename"), str)}
    return files if len(comparison["files"]) < 300 and len(files) == len(comparison["files"]) else None


def finding_origins(annotations: list[Mapping[str, Any]], comparison: Mapping[str, Any] | None,
                    base_side: Mapping[str, Any] | None) -> list[dict[str, str]]:
    """Each Ruff annotation as ``{code, origin}``.

    The CI job lints the pull request's merge with its base, so an annotation's line is a line of the merge tree.
    ``comparison`` is ``base...head`` (what the pull request changed since the merge-base) and ``base_side`` is
    ``head...base`` (what the base changed since then). A file the base left alone has the pull request's lines in
    the merge tree, so a finding on a line the pull request added there is ``pr``. A file the pull request left
    alone is the base's copy, so its finding is ``base`` (when the file list is whole and no Ruff configuration
    changed). Anything else, including any file both sides changed, is ``unresolved``.
    """
    files: dict[str, Mapping[str, Any]] = {}
    if comparison is not None:
        files = {item["filename"]: item for item in comparison["files"]
                 if isinstance(item, dict) and isinstance(item.get("filename"), str)}
    whole = _whole_files(comparison) is not None
    base_changed = _whole_files(base_side)
    config_changed = any(_basename(name) in RUFF_CONFIG_FILES for name in files)
    findings = []
    for annotation in annotations:
        match = _RULE_TITLE.fullmatch(str(annotation.get("title") or ""))
        if match is None:
            continue
        path, line = annotation.get("path"), annotation.get("start_line")
        origin = "unresolved"
        if (comparison is not None and isinstance(path, str) and _LINTED_PATH.fullmatch(path)
                and ".." not in path.split("/") and type(line) is int):
            changed = files.get(path)
            if changed is None:
                origin = "base" if whole and not config_changed else "unresolved"
            elif (base_changed is not None and path not in base_changed
                  and (lines := added_lines(changed.get("patch"))) is not None and line in lines):
                origin = "pr"
        findings.append({"code": match[1], "origin": origin})
    return findings


def _basename(name: str) -> str:
    return name.rsplit("/", 1)[-1]


def _steps(job: Mapping[str, Any]) -> list[dict[str, Any]] | None:
    steps = job.get("steps")
    if not isinstance(steps, list) or not all(
            isinstance(step, dict) and _count_value(step.get("number")) and isinstance(step.get("name"), str)
            and isinstance(step.get("status"), str) for step in steps):
        return None
    return [{"number": step["number"], "name": step["name"][:200], "status": label(step["status"]),
             "conclusion": label(step["conclusion"]) if isinstance(step.get("conclusion"), str) else None}
            for step in steps]


def _head_commits(comparison: Mapping[str, Any] | None) -> list[str] | None:
    """Every commit of ``base..head``, or None unless GitHub returned all ``total_commits`` of them."""
    if comparison is None:
        return None
    shas = [item.get("sha") if isinstance(item, dict) else None for item in comparison["commits"]]
    if len(shas) != comparison["total_commits"] or not all(isinstance(sha, str) and _SHA.fullmatch(sha)
                                                           for sha in shas):
        return None
    return sorted(set(cast(list[str], shas)))


def _diff_size(comparison: Mapping[str, Any] | None) -> int | None:
    if comparison is None:
        return None
    files = comparison["files"]
    if _whole_files(comparison) is None or not all(_count_value(item.get("additions"))
                                                   and _count_value(item.get("deletions")) for item in files):
        return None
    total: int = sum(item["additions"] + item["deletions"] for item in files)
    return total


def _run_pr(run: Mapping[str, Any], pulls: list[Mapping[str, Any]], repository: str,
            known: Mapping[str, Any] | None) -> tuple[int | None, str | None]:
    """The pull request a ``pull_request`` run measured, and its base commit.

    The run's own association first, then the one same-repository pull request whose head branch is the run's, then
    what an earlier collection recorded: a force-pushed head drops out of both GitHub lists.
    """
    head = run.get("head_sha")
    entries = [item for item in run.get("pull_requests") or [] if isinstance(item, dict)
               and _count_value(item.get("number")) and isinstance(item.get("head"), dict)
               and item["head"].get("sha") == head]
    if len(entries) == 1:
        base = entries[0].get("base")
        base_sha = base.get("sha") if isinstance(base, dict) else None
        return entries[0]["number"], base_sha if isinstance(base_sha, str) and _SHA.fullmatch(base_sha) else None
    matches = [pull for pull in pulls if isinstance(pull.get("head"), dict)
               and pull["head"].get("ref") == run.get("head_branch")
               and isinstance(pull["head"].get("repo"), dict)
               and pull["head"]["repo"].get("full_name") == repository]
    if len(matches) == 1:
        base = matches[0].get("base")
        base_sha = base.get("sha") if isinstance(base, dict) else None
        return matches[0]["number"], base_sha if isinstance(base_sha, str) and _SHA.fullmatch(base_sha) else None
    if known is not None and known["pr"] is not None:
        return known["pr"], known["base_sha"]
    return None, None


def _lint_failed(steps: list[dict[str, Any]] | None) -> bool:
    return bool(steps) and any(step["name"] == RUFF_STEP and step["conclusion"] == "failure"
                               for step in cast(list[dict[str, Any]], steps))


def _utc_iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


@contextmanager
def _collector_lock(batch_state_dir: Path) -> Iterator[None]:
    directory = batch_state_dir / ROWS_DIR
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = _open(directory / RUFF_COLLECTOR_LOCK, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise TimeoutError("another Ruff attempt collector is running") from None
        yield
    finally:
        os.close(fd)


def import_ruff_attempts(batch_state_dir: Path, client: Any, *, repository: str,
                         pilot_window_start: datetime | None = None, workflow: str = RUFF_WORKFLOW,
                         check_name: str = RUFF_CHECK_NAME, revisit_days: float = 3.0,
                         overlap_minutes: float = 10.0, now: datetime | None = None) -> dict[str, int]:
    """One forward-only collection of CI ``Ruff`` attempts since the last clean watermark; returns counts.

    Revisions come from the CI workflow's own ``pull_request`` run inventory, so a red head force-pushed to a green
    one between two collections keeps its run. Updated pull requests' heads are read with ``filter=all`` to find
    attempts of runs outside the inventory window, and every known run is revisited for ``revisit_days`` for new
    attempts. A failed inventory, pull-request or check-run read records ``[watermark, now)`` as incomplete and keeps
    the watermark; a run still unresolved when its revisit window closes becomes a zero-length incomplete interval at
    its creation time. A later clean collection from the same watermark re-reads, and clears, a failed interval.
    """
    with _collector_lock(batch_state_dir):
        moment = now or datetime.now(UTC)
        state = read_ruff_state(batch_state_dir)
        if state is None:
            if pilot_window_start is None:
                raise ValueError("the first collection needs --pilot-window-start")
            state = {"schema": RUFF_STATE_SCHEMA, "repository": repository,
                     "pilot_window_start": _utc_iso(pilot_window_start), "watermark": None,
                     "incomplete_intervals": [], "known_runs": {}}
        elif state["repository"] != repository:
            raise ValueError("the Ruff collector state belongs to another repository")
        elif pilot_window_start is not None and timestamp(state["pilot_window_start"]) != pilot_window_start:
            raise ValueError("pilot_window_start is frozen; it cannot change after the first collection")
        since = timestamp(state["watermark"] or state["pilot_window_start"])
        assert since is not None
        read_since = since - timedelta(minutes=overlap_minutes)
        counts: Counter[str] = Counter()
        failures: list[str] = []

        def read(call: Callable[[], Any], counter: str, *, interval: bool) -> Any:
            try:
                return call()
            except github_client.GitHubIncompleteRead as exc:
                counts[counter] += 1
                if interval:
                    failures.append(label(exc.reason, "github_read_incomplete"))
                return None

        runs = read(partial(github_client.workflow_runs_created_since, client, repository, workflow, read_since),
                    "inventory_unreadable", interval=True) or []
        pulls = read(partial(github_client.pulls_updated_since, client, repository, read_since),
                     "pulls_unreadable", interval=True) or []
        documents = {run["id"]: run for run in runs if isinstance(run, dict) and _count_value(run.get("id"))}
        counts["inventory_runs"] = len(documents)
        counts["updated_pulls"] = len(pulls)
        known = state["known_runs"]
        revisit_after = moment - timedelta(days=revisit_days)
        pending = {int(key) for key, item in known.items()
                   if int(key) not in documents and (not item["done"]
                                                     or cast(datetime, timestamp(item["created_at"])) >= revisit_after)}
        heads = {run.get("head_sha") for run in documents.values()}
        heads |= {pull["head"].get("sha") for pull in pulls if isinstance(pull.get("head"), dict)}
        for head in sorted(sha for sha in heads if isinstance(sha, str) and _GIT_HEAD_SHA.fullmatch(sha)):
            rows = read(partial(github_client.check_runs_all, client, repository, head),
                        "check_runs_unreadable", interval=True)
            for seen in check_run_attempts(rows or [], head, repository, check_name):
                if seen["run_id"] is not None and seen["run_id"] not in documents:
                    pending.add(seen["run_id"])
        for run_id in sorted(pending):
            document = read(partial(github_client.workflow_run, client, repository, run_id),
                            "runs_unreadable", interval=False)
            if document is not None:
                documents[run_id] = document
            elif str(run_id) in known:
                known[str(run_id)]["done"] = False
            else:
                # Seen on a head but unreadable: revisited, then reported as an incomplete interval.
                known[str(run_id)] = {"created_at": _utc_iso(moment), "done": False, "pr": None, "base_sha": None,
                                      "attempts": 0}
        receipts = []
        comparisons: dict[tuple[str, str], Any] = {}
        observed_at = _utc_iso(moment)
        for run_id, run in sorted(documents.items()):
            if run.get("event") != "pull_request" or not _GIT_HEAD_SHA.fullmatch(str(run.get("head_sha"))):
                continue
            head = run["head_sha"]
            entry = known.get(str(run_id))
            pr, base_sha = _run_pr(run, pulls, repository, entry)
            created = timestamp(run.get("created_at"))
            repository_value = run.get("repository")
            repository_id = repository_value.get("id") if isinstance(repository_value, dict) else None
            if pr is None or created is None or not _count_value(repository_id) or not _count_value(
                    run.get("run_attempt")):
                # Kept and revisited; still unmapped when its window closes, it is reported as an incomplete interval.
                counts["unmapped_runs"] += 1
                known[str(run_id)] = {"created_at": _utc_iso(created) if created else observed_at, "done": False,
                                      "pr": entry["pr"] if entry else None,
                                      "base_sha": entry["base_sha"] if entry else None,
                                      "attempts": entry["attempts"] if entry else 0}
                continue
            if entry is not None and entry["done"] and entry["attempts"] == run["run_attempt"]:
                # Every attempt of this run is already recorded complete; only a new attempt needs its jobs.
                counts["runs_unchanged"] += 1
                continue
            if base_sha is not None and (base_sha, head) not in comparisons:
                comparisons[(base_sha, head)] = read(
                    partial(github_client.compare_commits, client, repository, base_sha, head),
                    "compares_unreadable", interval=False)
            comparison = comparisons.get((base_sha, head)) if base_sha is not None else None
            if base_sha is not None and comparison is None:
                # A receipt without its comparison would carry less evidence than one an earlier read may have stored:
                # record nothing for this run now and read it again on the next collection.
                counts["runs_deferred"] += 1
                known[str(run_id)] = {"created_at": _utc_iso(created), "done": False, "pr": pr, "base_sha": base_sha,
                                      "attempts": entry["attempts"] if entry else 0}
                continue
            done, deferred, run_receipts = True, False, []
            for attempt in range(1, run["run_attempt"] + 1):
                jobs = read(partial(github_client.attempt_jobs, client, repository, run_id, attempt),
                            "jobs_unreadable", interval=False)
                if jobs is None:
                    done = False
                    continue
                named = [job for job in jobs if isinstance(job, dict) and job.get("name") == check_name
                         and _count_value(job.get("id"))]
                if len(named) != 1:
                    done = done and not named
                    continue
                job = named[0]
                steps = _steps(job)
                findings = None
                if _lint_failed(steps):
                    annotations = read(partial(github_client.check_run_annotations, client, repository, job["id"]),
                                       "annotations_unreadable", interval=False)
                    base_side = None
                    if base_sha is not None:
                        if (head, base_sha) not in comparisons:
                            comparisons[(head, base_sha)] = read(
                                partial(github_client.compare_commits, client, repository, head, base_sha),
                                "compares_unreadable", interval=False)
                        base_side = comparisons[(head, base_sha)]
                        if base_side is None:
                            deferred = True
                            break
                    findings = None if annotations is None else finding_origins(annotations, comparison, base_side)
                receipt = {
                    "schema": RUFF_SCHEMA, "repository": repository, "repository_id": repository_id, "pr": pr,
                    "measured_head_sha": head, "check_name": check_name, "check_run_id": job["id"],
                    "run_id": run_id, "run_attempt": attempt,
                    "started_at": _iso(job.get("started_at")),
                    "completed_at": _iso(job.get("completed_at")),
                    "status": label(job.get("status"), "unknown"),
                    "conclusion": label(job["conclusion"]) if isinstance(job.get("conclusion"), str) else None,
                    "steps": steps, "findings": findings, "base_sha": base_sha, "tested_sha": None,
                    "head_commits": _head_commits(comparison), "diff_size": _diff_size(comparison),
                    "check_version": label(f"{RUFF_SCHEMA}:{workflow}", "unknown"), "observed_at": observed_at,
                }
                run_receipts.append(receipt)
                done = done and ruff_complete(receipt)
            if deferred:
                counts["runs_deferred"] += 1
                known[str(run_id)] = {"created_at": _utc_iso(created), "done": False, "pr": pr, "base_sha": base_sha,
                                      "attempts": entry["attempts"] if entry else 0}
                continue
            receipts.extend(run_receipts)
            known[str(run_id)] = {"created_at": _utc_iso(created), "done": done and comparison is not None, "pr": pr,
                                  "base_sha": base_sha, "attempts": run["run_attempt"]}
        intervals = state["incomplete_intervals"]
        for key, item in list(known.items()):
            if cast(datetime, timestamp(item["created_at"])) < revisit_after:
                if not item["done"]:
                    intervals.append({"since": item["created_at"], "until": item["created_at"],
                                      "reason": "run_unresolved"})
                    counts["runs_closed_unresolved"] += 1
                del known[key]
        if failures:
            # The watermark stays, so the next collection re-reads this whole interval.
            intervals[:] = [item for item in intervals
                            if not (item["reason"] != "run_unresolved" and timestamp(item["since"]) == since)]
            intervals.append({"since": _utc_iso(since), "until": observed_at, "reason": failures[0]})
        else:
            # A clean read from the watermark covers every failed interval that started there.
            intervals[:] = [item for item in intervals if item["reason"] == "run_unresolved"
                            or cast(datetime, timestamp(item["since"])) < since]
            state["watermark"] = observed_at
        counts["receipts_added"] = record_ruff_attempts(batch_state_dir, receipts)
        counts["receipts_observed"] = len(receipts)
        counts["incomplete_intervals"] = len(intervals)
        _write_state(batch_state_dir, state)
        return dict(sorted(counts.items()))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lu_machinery.api.model_stats_rows",
        description=(
            "Backfill the durable model-stats summary rows (#581) from every dispatch task record, hot and archived.\n"
            "Rerun after an update to recover review evidence from retained task results. "
            "Not for live statistics: the Monitor route /api/fleet/model-stats reads the rows."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  .venv/bin/python -m lu_machinery.api.model_stats_rows backfill --dry-run\n"
            "  .venv/bin/python -m lu_machinery.api.model_stats_rows backfill\n"
            "  .venv/bin/python -m lu_machinery.api.model_stats_rows backfill --batch-state-dir batch_state\n\n"
            "Outputs: appends missing rows to <batch-state-dir>/model-stats/rows.jsonl (atomic replace under\n"
            "rows.lock) and prints one JSON object of counts (settled_records, added, refreshed, already_present,\n"
            "unreadable, duplicate_task_ids, active_or_foreign; would_add and would_refresh with --dry-run).\n"
            "A refreshed row replaces one taken from an older version of its record, or one whose review the\n"
            "record's sidecar no longer gives (rows carry nothing over from the stored row). Task records are never\n"
            "changed.\n\n"
            "Exit codes: 0 rows written or nothing to add; 1 the task store or the rows file could not be used.\n\n"
            "Related: lu_machinery/api/model_stats_router.py, docs/runbooks/model-stats.md, issue #581."
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="{backfill,import-ruff-attempts}")
    run = commands.add_parser(
        "backfill", help="Add a summary row for every settled task record that has none (idempotent).",
        description="Add a summary row for every settled task record (hot directory, then archive) that has none.",
    )
    run.add_argument(
        "--batch-state-dir", type=Path, default=None,
        help="The batch_state directory holding tasks/ and model-stats/ (default: the dispatch task store's "
             "parent, LU_TASKS_DIR's parent when set). Example: --batch-state-dir batch_state",
    )
    run.add_argument(
        "--dry-run", action="store_true",
        help="Count the rows that would be added or refreshed and write nothing (default: write).",
    )
    ruff = commands.add_parser(
        "import-ruff-attempts", formatter_class=argparse.RawDescriptionHelpFormatter,
        help="Collect CI Ruff check-run attempts since the last clean watermark (report-only, #1615).",
        description=(
            "Forward-only, off-request collection of every CI Gate 'Ruff' check-run attempt on pull requests, for\n"
            "the report-only Ruff statistics of /api/fleet/model-stats. Run it on a schedule; the Monitor route\n"
            "never calls GitHub. Reads the CI workflow's pull_request runs created since the watermark, pull\n"
            "requests updated since then, every check run of their heads (filter=all), each attempt's job steps,\n"
            "the lint's annotations and base...head comparisons. Nothing it records gates a merge."
        ),
        epilog=(
            "Examples:\n"
            "  .venv/bin/python -m lu_machinery.api.model_stats_rows import-ruff-attempts \\\n"
            "      --repository owner/name --pilot-window-start 2026-11-29T00:00:00Z\n"
            "  .venv/bin/python -m lu_machinery.api.model_stats_rows import-ruff-attempts \\\n"
            "      --repository owner/name\n\n"
            "Outputs: appends new receipt lines to <batch-state-dir>/model-stats/ruff-attempts.jsonl, rewrites\n"
            "<batch-state-dir>/model-stats/ruff-collector.json (frozen pilot_window_start, watermark, runs being\n"
            "revisited, incomplete intervals), both under rows.lock, and prints one JSON object of counts.\n\n"
            "Exit codes: 0 collected (an unreadable interval is recorded as incomplete, not an error); 1 the state\n"
            "is malformed, belongs to another repository, the pilot start would change, another collector is\n"
            "running, or the files could not be written.\n\n"
            "Related: lu_machinery/api/model_stats_router.py, issue #1615."
        ),
    )
    ruff.add_argument("--batch-state-dir", type=Path, default=None,
                      help="The batch_state directory holding model-stats/ (default: the dispatch task store's "
                           "parent). Example: --batch-state-dir batch_state")
    ruff.add_argument("--repository", required=True,
                      help="The GitHub owner/name whose pull requests are measured. "
                           "Example: --repository owner/name")
    ruff.add_argument("--pilot-window-start", type=_aware_time, default=None,
                      help="ISO 8601 start of the pilot window; required on the first collection, frozen after it "
                           "(default: the stored value). Example: --pilot-window-start 2026-11-29T00:00:00Z")
    ruff.add_argument("--workflow", default=RUFF_WORKFLOW,
                      help=f"The CI workflow file whose runs are inventoried (default: {RUFF_WORKFLOW}).")
    ruff.add_argument("--check-name", default=RUFF_CHECK_NAME,
                      help=f"The check-run and job name of the lint (default: {RUFF_CHECK_NAME}).")
    ruff.add_argument("--revisit-days", type=_positive, default=3.0,
                      help="Days a known run is revisited for new attempts (default: 3).")
    ruff.add_argument("--overlap-minutes", type=_non_negative, default=10.0,
                      help="Minutes each read reaches back before the watermark, for late-listed runs (default: 10).")
    return parser


def _aware_time(raw: str) -> datetime:
    moment = timestamp(raw)
    if moment is None or "T" not in raw:
        raise argparse.ArgumentTypeError("expected an ISO 8601 date and time, such as 2026-11-29T00:00:00Z")
    return moment


def _positive(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("expected a positive number")
    return value


def _non_negative(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("expected a number of zero or more")
    return value


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    batch_state_dir = args.batch_state_dir if args.batch_state_dir is not None else tasks_dir().parent
    if args.command == "import-ruff-attempts":
        if not REPOSITORY_SLUG.fullmatch(args.repository):
            print(json.dumps({"error": "repository must be owner/name"}), file=sys.stderr)
            return 1
        try:
            counts = import_ruff_attempts(
                batch_state_dir, github_client.GitHubClient(), repository=args.repository,
                pilot_window_start=args.pilot_window_start, workflow=args.workflow, check_name=args.check_name,
                revisit_days=args.revisit_days, overlap_minutes=args.overlap_minutes)
        except (OSError, ValueError, TimeoutError) as exc:
            print(json.dumps({"error": str(exc) if isinstance(exc, ValueError | TimeoutError)
                              else f"model-stats files unavailable: {type(exc).__name__}"}), file=sys.stderr)
            return 1
        print(json.dumps(counts, sort_keys=True))
        return 0
    tasks = batch_state_dir / "tasks"
    if not tasks.is_dir():
        print(json.dumps({"error": "task store not found"}), file=sys.stderr)
        return 1
    try:
        counts = backfill(tasks, batch_state_dir, dry_run=args.dry_run)
    except OSError as exc:
        print(json.dumps({"error": f"rows file unavailable: {type(exc).__name__}"}), file=sys.stderr)
        return 1
    print(json.dumps(counts, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

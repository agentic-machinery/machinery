"""Canonical cross-family reviewer resolver for code-review closeout.

Family follows the MODEL, not the harness or CLI name — the same underlying
model reachable through different tooling (native CLI, opencode, a `-tools`
V7 seat) always resolves to the same family, so an author can't dodge the
cross-family requirement by switching harness. Domain and data-egress
exclusions are fail-closed: an unspecified or non-matching policy excludes
a gated candidate, it does not admit it. Missing lane-health data is fail-open
(no signal ≠ unhealthy, matching ``scripts/api/lane_health.py``'s convention),
but an explicitly unhealthy route is unavailable. Fresh exhaustion excludes
the observed Codex account. Claude retains its existing account cap protection.

The model inventory, candidate routes, and risk ladders are loaded from the
versioned ``scripts/config/model_catalog.yaml`` catalog at import time
(``REVIEW_CANDIDATES`` / ``REVIEW_LADDERS`` via ``_catalog_candidate`` /
``_catalog_ladder``). Policy changes belong in YAML. Reviewer order follows the
review rotation rule at the top of ``agents_extensions/shared/rules/model-assignment.md``
(REVIEW-ROTATION-GROK-1127); ``read_recent_review_counts`` supplies its recent-review
counts. Fable holds no review role (#9583).
A formal review at high or critical risk is performed only by the models
``review_scheduler.risk_reviewer_models`` lists; that is an
eligibility gate, so it binds explicit pins and custom ladders too.
Retired models are refused, including explicit reviewer pins.
Its separate freshness lint forces a provider/CLI/source review every 30 days
without making a stale catalog an operational outage at runtime.

Optional subject seats, subject families, and owned paths exclude the seat a
change governs (for example every Grok candidate when the diff edits
``scripts/agent_runtime/adapters/grok_build.py``). Omitting all three leaves
selection unchanged. Ambiguous path inference fails closed instead of guessing.
"""

from __future__ import annotations

import contextlib
import math
import os
import re
import shlex
import stat
import threading
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, BinaryIO, Literal

from lu_machinery.agent_runtime.agent_identity import resolve_retired_agent_alias
from lu_machinery.common import json_depth
from lu_machinery.common.commit_id import is_commit_id
from lu_machinery.fleet import credit_lane
from lu_machinery.fleet.claude_account_lane import ClaudeAccount, bind_snapshot, require_account
from lu_machinery.review.app_bot_authorship import VERIFIED_APP_BOT
from lu_machinery.review.capacity import (
    ALLOWANCE_EXHAUSTED,
    ALLOWANCE_EXHAUSTION_REASONS,
    STALE_ROUTE,
    ReviewCapacity,
    review_capacity,
    review_capacity_action,
)
from lu_machinery.review.family_exclusions import GEMINI_API_ROUTE, GEMINI_REVIEW_TRANSPORTS, GEMINI_ROUTE_REFUSAL
from lu_machinery.review.mixed_review_sets import MIXED_REVIEW_SETS
from lu_machinery.review.model_catalog import (
    REVIEW_SELECTION_PROFILES,
    VALID_REVIEW_PROFILES,
    VALID_RISKS,
    invocation_model,
    load_model_catalog,
    resolve_catalog_model_id,
    retired_model_refusal,
    risk_reviewer_refusal,
)
from lu_machinery.review.reviewer_scheduler import (
    _candidate_pool,
    _route_record,
    agy_account_key,
    bind_agy_review_account,
    bind_codex_review_account,
    circuit_exclusion_reason,
    codex_account_key,
    gemini_api_provider,
)
from lu_machinery.review.role_resolution import invocation_agy_account, invocation_codex_account
from lu_machinery.review.security_paths import effective_review_risk, is_security_sensitive_change
from lu_machinery.review.subject_seat import prepare_subject_exclusion, subject_exclusion_reason
from lu_machinery.review.ukrainian_seats import UKRAINIAN_SEAT_FAMILIES

CandidateStatus = Literal["eligible", "selected", "advisory_only", "excluded"]
_SEALED_REVIEW_EXECUTABLE = "agent_runtime.runner:invoke_inter_agent"
# Native AGY and Muse reviews run through the dispatcher, which the catalog names by its
# checkout-relative path. Its first component is the machinery package's directory name, taken
# from this module's unresolved location, so a symlinked package keeps its checkout name
# and a short import spelling (the package directory on ``sys.path``) cannot shorten it.
_NATIVE_REVIEW_EXECUTABLE = f"{Path(os.path.abspath(__file__)).parents[1].name}/dispatch.py"
RECENT_REVIEW_WINDOW_DAYS = 7
# Frozen input contract for both rotation ledgers: a deeper line is skipped, never parsed.
_RECENT_REVIEW_JSON_MAX_DEPTH = 16
# Longest ledger line read whole. A publication is a flat record of short fields, and a
# summary_row has fixed fields, a sample of at most 200 characters and one 16-hex digest per
# blocking finding, so written lines stay a few KiB. A longer line is drained and skipped.
_RECENT_REVIEW_MAX_LINE_BYTES = 1024 * 1024
_CODE_INFRA_REVIEW_CLASSES = frozenset(
    f"{profile}/{risk}" for profile in VALID_REVIEW_PROFILES for risk in (*VALID_RISKS, "unknown")
)
_AGY_POOL_SPENT = "AGY pool used up or held by its plan: the review runs on the Gemini API credit (#3162)"
_BROWSER_UNAVAILABLE = "REVIEW_BROWSER_UNAVAILABLE"
_ROUTING_STALE = "REVIEW_ROUTING_STALE"


def _reject_duplicate_members(pairs: list[tuple[str, object]]) -> dict[str, object]:
    members = dict(pairs)
    if len(members) != len(pairs):
        raise ValueError("duplicate JSON object member")
    return members


def _reject_json_constant(token: str) -> object:
    raise ValueError(f"non-JSON constant {token}")


def _finite_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"JSON number {token} is not finite")
    return value


_REVERSE_LEDGER_CHUNK_BYTES = 64 * 1024  # not-a-parameter: fixed reverse-scan I/O read buffer size
_STATS_ROWS_DIR = "model-stats"
_STATS_PUBLICATIONS_FILE = "publications.jsonl"
_STATS_ROWS_FILE = "rows.jsonl"
_ROW_TASK_ID = re.compile(rb'"task_id"\s*:\s*"([^"\\]*)"')
_UTC_PUBLICATION_DAY = re.compile(rb'"published_at"\s*:\s*"(\d{4}-\d\d-\d\d)T\d\d:\d\d:\d\dZ"')


def _bounded_ledger_lines(stream: BinaryIO) -> Iterator[bytes]:
    """Each ledger line of at most the byte limit; a longer line is drained in bounded chunks and skipped."""
    limit = _RECENT_REVIEW_MAX_LINE_BYTES
    while line := stream.readline(limit + 1):
        if len(line) <= limit:
            yield line
            continue
        while not line.endswith(b"\n"):
            line = stream.readline(limit + 1)
            if not line:
                break


def _bounded_reverse_ledger_lines(stream: BinaryIO) -> Iterator[bytes]:
    """Each ledger line of at most ``_RECENT_REVIEW_MAX_LINE_BYTES`` from EOF to BOF.

    Lines longer than the byte limit are skipped without buffering more than the limit plus
    one read chunk. Handles missing trailing newlines, empty lines, and truncated tails
    identically to :func:`_bounded_ledger_lines` in reverse order.
    """
    limit = _RECENT_REVIEW_MAX_LINE_BYTES
    pos = stream.seek(0, os.SEEK_END)
    if pos == 0:
        return
    pending: bytes | None = b""
    pending_has_nl = False

    while pos > 0:
        read_size = min(_REVERSE_LEDGER_CHUNK_BYTES, pos)
        pos -= read_size
        stream.seek(pos)
        chunk = stream.read(read_size)
        if not chunk:
            break
        end = len(chunk)
        while True:
            nl = chunk.rfind(b"\n", 0, end)
            if nl == -1:
                piece = chunk[:end]
                if pending is not None:
                    if len(piece) + len(pending) + (1 if pending_has_nl else 0) > limit:
                        pending = None
                    else:
                        pending = piece + pending
                break
            piece = chunk[nl + 1 : end]
            if pending is not None:
                line_len = len(piece) + len(pending) + (1 if pending_has_nl else 0)
                if 0 < line_len <= limit:
                    yield piece + pending + (b"\n" if pending_has_nl else b"")
            pending = b""
            pending_has_nl = True
            end = nl
            if end == 0:
                break

    if pending is not None:
        line_len = len(pending) + (1 if pending_has_nl else 0)
        if 0 < line_len <= limit:
            yield pending + (b"\n" if pending_has_nl else b"")


def _load_ledger_line(line: bytes) -> Any:
    """One rotation-ledger line as strict JSON.

    The line must be UTF-8 (both writers emit ASCII JSON), at most 16 levels deep, with no
    duplicate members, no NaN/Infinity and no number that overflows to infinity (``1e9999``).
    """
    return json_depth.loads(
        line.decode("utf-8"),
        max_depth=_RECENT_REVIEW_JSON_MAX_DEPTH,
        object_pairs_hook=_reject_duplicate_members,
        parse_constant=_reject_json_constant,
        parse_float=_finite_float,
    )


def _persisted_row_shape(row: Mapping[str, object]) -> bool:
    """Whether a row is a settled code/infra review row as ``model_stats_rows.summary_row`` persists it.

    Only the stored fields are read, never a catalog, so a catalog that cannot be read can
    never change which rows count. Every label must already be in the form the writer stores:
    what the canonical sanitiser keeps, with the effort lowercase, as ``effective_effort``
    writes it on every path. The role is ``review``; the class is ``profile/risk`` with a
    code/infra profile and a supported risk, or the ``unknown`` risk the writer records when a
    task named none; the PR is absent or a positive integer; the pinned head is absent or a
    commit SHA; the status is settled. The caller applies this before supersession, so a row that fails it
    is skipped and can never replace an earlier valid row.
    """
    from lu_machinery.api import model_stats_rows

    labels = model_stats_rows._LABEL_FIELDS
    optional_labels = ("author_model", "data_class")
    sanitised = model_stats_rows._sanitised({name: row.get(name) for name in (*labels, *optional_labels)})
    if not all(type(row.get(name)) is str and sanitised[name] == row[name] for name in labels):
        return False
    if not all(
        row.get(name) is None or (type(row[name]) is str and sanitised[name] == row[name]) for name in optional_labels
    ):
        return False
    pr = row.get("pr")
    return (
        row["effort"] == str(row["effort"]).lower()
        and row["role"] == "review"
        and row["class"] in _CODE_INFRA_REVIEW_CLASSES
        and (pr is None or (type(pr) is int and pr > 0))
        and (row.get("pinned_head") is None or model_stats_rows._sha(row["pinned_head"]))
        and row["status"] not in model_stats_rows.ACTIVE
    )


def _open_regular_in_dir(dir_fd: int, filename: str) -> int | None:
    try:
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        file_stat = os.fstat(fd)
    except OSError:
        os.close(fd)
        return None
    if not stat.S_ISREG(file_stat.st_mode):
        os.close(fd)
        return None
    return fd


def _default_batch_state_dir() -> Path | None:
    from lu_machinery.common.repo_root import MachineryConfigError
    from lu_machinery.common.task_store_paths import tasks_dir

    try:
        return tasks_dir().parent
    except (MachineryConfigError, OSError):
        return None


def _published_review_rows(
    batch_state_dir: Path, *, cutoff: datetime, reference_now: datetime
) -> list[tuple[dict[str, Any], dict[str, object]]]:
    """Each published code/infra review of record in ``[cutoff, reference_now]`` with the row of its review task.

    Reads ``<batch_state>/model-stats/publications.jsonl`` (the published-verdict ledger written by
    ``record_cf_verdict``) and joins each publication to the latest valid ``rows.jsonl`` row of the same task id, on
    the row's repository (the GitHub owner/name ``summary_row`` stores at record time; a row without one joins
    nothing), its pinned head and, when the row names one, its PR. No model or fleet catalog is read. Missing or
    unsafe state paths fail closed to ``[]``.
    """
    stats_dir = batch_state_dir / _STATS_ROWS_DIR
    try:
        dir_fd = os.open(stats_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return []

    try:
        pubs_fd = _open_regular_in_dir(dir_fd, _STATS_PUBLICATIONS_FILE)
        if pubs_fd is None:
            return []
        try:
            if os.fstat(pubs_fd).st_size == 0:
                os.close(pubs_fd)
                return []
        except OSError:
            os.close(pubs_fd)
            return []

        from lu_machinery.api import model_stats_rows

        # Each task's in-window publications.
        published: dict[str, list[dict[str, Any]]] = {}
        first_day = cutoff.astimezone(UTC).date().isoformat().encode("ascii")
        try:
            with os.fdopen(pubs_fd, "rb") as stream:
                for line in _bounded_ledger_lines(stream):
                    # Only the top level can carry published_at in a valid publication.
                    # Leave offsets, escapes and the cutoff day to the exact timestamp check.
                    day = _UTC_PUBLICATION_DAY.search(line)
                    if day and day[1] < first_day:
                        continue
                    try:
                        entry = _load_ledger_line(line)
                    except (ValueError, RecursionError):
                        continue
                    if not model_stats_rows._publication_ok(entry):
                        continue
                    published_at = model_stats_rows.timestamp(entry["published_at"])
                    # Filter to the window before target matching so a newer
                    # future-dated publication can never hide an in-window publication.
                    if published_at is None or not (cutoff <= published_at <= reference_now):
                        continue
                    published.setdefault(entry["task_id"], []).append(entry)
        except OSError:
            return []

        rows_fd = _open_regular_in_dir(dir_fd, _STATS_ROWS_FILE)
        if rows_fd is None:
            return []
        if not published:
            os.close(rows_fd)
            return []

        latest_rows: dict[str, dict[str, object]] = {}
        remaining = {tid.encode("ascii") for tid in published}
        try:
            with os.fdopen(rows_fd, "rb") as stream:
                for line in _bounded_reverse_ledger_lines(stream):
                    # Check exact IDs against the set, never search each row for every published ID.
                    # A nested key can precede the real one. Only Unicode escapes can hide a valid
                    # task ID or key, so send those lines straight to the strict parser too.
                    if b"\\u" not in line and remaining.isdisjoint(_ROW_TASK_ID.findall(line)):
                        continue
                    try:
                        row = _load_ledger_line(line)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(row, dict) or row.get("schema") != model_stats_rows.ROW_SCHEMA:
                        continue
                    tid = row.get("task_id")
                    if (
                        not isinstance(tid, str)
                        or tid not in published
                        or tid in latest_rows
                        or not model_stats_rows.valid_task_id(tid)
                        # Exclude non-code/infra rows before validating potentially costly reply samples.
                        or not _persisted_row_shape(row)
                        or not model_stats_rows._well_formed(row, check_sample_visibility=False)
                    ):
                        continue
                    # Walking EOF -> BOF means the first row for ``tid`` that passes every check
                    # above is the last valid row in the file; stop as soon as all published task
                    # ids are resolved.
                    latest_rows[tid] = row
                    remaining.remove(tid.encode("ascii"))
                    if not remaining:
                        break
        except OSError:
            return []
    finally:
        os.close(dir_fd)

    joined: list[tuple[dict[str, Any], dict[str, object]]] = []
    for tid, row in latest_rows.items():
        repository, row_pr, pinned_head = row.get("repository"), row.get("pr"), row.get("pinned_head")
        if not isinstance(repository, str):
            continue
        # Both slugs passed the ASCII owner/name grammar, so lower() is GitHub's case-insensitive match.
        joined.extend(
            (entry, row)
            for entry in published[tid]
            if entry["repository"].lower() == repository.lower()
            and entry["head"] == pinned_head
            and row_pr in (None, entry["pr"])
        )
    return joined


def _reference_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    return now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)


_RECENT_WINDOW_CACHE_LOCK = threading.Lock()
_RECENT_WINDOW_CACHE_KEY: tuple[Any, ...] | None = None
_RECENT_WINDOW_CACHE_VALUE: int | None = None


def clear_recent_review_window_cache() -> None:
    """Clear the stat-validated cache for ``recent_review_window_days``."""
    global _RECENT_WINDOW_CACHE_KEY, _RECENT_WINDOW_CACHE_VALUE
    with _RECENT_WINDOW_CACHE_LOCK:
        _RECENT_WINDOW_CACHE_KEY = None
        _RECENT_WINDOW_CACHE_VALUE = None


def default_recent_review_window_days() -> int:
    """Return ``recent_review_window_days`` live from ``review_budget_policy.yaml`` via ``config_layer``."""
    global _RECENT_WINDOW_CACHE_KEY, _RECENT_WINDOW_CACHE_VALUE
    from lu_machinery.config_layer.loader import config_cache_key, load_config

    cache_key = config_cache_key("review_budget_policy.yaml")
    with _RECENT_WINDOW_CACHE_LOCK:
        if cache_key == _RECENT_WINDOW_CACHE_KEY and _RECENT_WINDOW_CACHE_VALUE is not None:
            return _RECENT_WINDOW_CACHE_VALUE
    document = load_config("review_budget_policy.yaml").data
    raw = document.get("recent_review_window_days", RECENT_REVIEW_WINDOW_DAYS) if isinstance(document, Mapping) else None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise ValueError("recent_review_window_days must be a positive integer")
    with _RECENT_WINDOW_CACHE_LOCK:
        _RECENT_WINDOW_CACHE_KEY = cache_key
        _RECENT_WINDOW_CACHE_VALUE = raw
    return raw


def read_recent_review_counts(
    batch_state_dir: Path | None = None,
    *,
    window_days: int | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Count recent published code/infra reviews of record per stored model label.

    Each review task whose latest row joins a publication over the trailing ``window_days``
    ``[now - window_days, now]`` earns one count (:func:`_published_review_rows`). When
    ``window_days`` is omitted, ``recent_review_window_days`` is read live from
    ``review_budget_policy.yaml`` through ``config_layer``. When ``window_days`` is passed
    explicitly, the counts depend on those two ledger files alone: no model or fleet catalog
    is read, so a catalog read failure never changes review credit.
    Keys are the model labels the writer stored (``summary_row`` writes the catalog
    id at record time); ``resolve_reviewer`` maps them onto its candidates. Missing
    or unsafe state paths fail closed to ``{}``.
    """
    if window_days is None:
        window_days = default_recent_review_window_days()
    if isinstance(window_days, bool) or not isinstance(window_days, int) or window_days < 1:
        raise ValueError("window_days must be a positive integer")
    if batch_state_dir is None:
        batch_state_dir = _default_batch_state_dir()
        if batch_state_dir is None:
            return {}
    reference_now = _reference_now(now)
    joined = _published_review_rows(
        batch_state_dir, cutoff=reference_now - timedelta(days=window_days), reference_now=reference_now
    )
    rows = {str(row["task_id"]): row for _, row in joined}
    return dict(Counter(str(row["model"]) for row in rows.values()))  # stored labels, checked by _persisted_row_shape


APPROVAL_AUDIT_SCHEMA = "review-approval-audit.v1"


def approval_audit_sample(
    endpoint: str, batch_state_dir: Path | None = None, *, now: datetime | None = None
) -> dict[str, Any]:
    """The sampled second-review audit of one review endpoint's first formal approvals (C-10094).

    ``review_scheduler.endpoints.<endpoint>.approval_audit`` names ``sample_size`` and ``since``. The sample is the
    first ``sample_size`` distinct (repository, PR, head) APPROVED publications at or after ``since`` whose review
    row names a model that endpoint's catalog candidates run, in publication order. Each needs a second review of
    the same head by another eligible seat. Raises ValueError when the endpoint has no valid audit setting.
    """
    from lu_machinery.api import model_stats_rows

    catalog = _current_catalog()
    endpoint_policy = _scheduler_policy(catalog)["endpoints"].get(endpoint)
    audit = endpoint_policy.get("approval_audit") if isinstance(endpoint_policy, Mapping) else None
    if not isinstance(audit, Mapping) or set(audit) != {"sample_size", "since"}:
        raise ValueError(f"review_scheduler.endpoints.{endpoint} has no approval_audit {{sample_size, since}}")
    size, since = audit["sample_size"], model_stats_rows.timestamp(audit["since"])
    if isinstance(size, bool) or not isinstance(size, int) or size < 1 or since is None:
        raise ValueError(f"review_scheduler.endpoints.{endpoint}.approval_audit needs a positive sample_size and an ISO since")
    models = {candidate.concrete_model for candidate in REVIEW_CANDIDATES.values() if candidate.route == endpoint}
    if batch_state_dir is None:
        batch_state_dir = _default_batch_state_dir()
    joined = (
        _published_review_rows(batch_state_dir, cutoff=since, reference_now=_reference_now(now))
        if batch_state_dir is not None
        else []
    )
    approvals: dict[tuple[str, int, str], dict[str, Any]] = {}
    for entry, row in sorted(joined, key=lambda pair: (model_stats_rows.timestamp(pair[0]["published_at"]), pair[0]["task_id"])):
        model = resolve_catalog_model_id(str(row["model"]), catalog) or str(row["model"])
        if entry["verdict"] != "APPROVED" or model not in models:
            continue
        approvals.setdefault((entry["repository"].lower(), entry["pr"], entry["head"]), {
            "repository": entry["repository"], "pr": entry["pr"], "head": entry["head"], "task_id": entry["task_id"],
            "published_at": entry["published_at"], "model": model,
        })
    sample = list(approvals.values())[:size]
    return {
        "schema": APPROVAL_AUDIT_SCHEMA, "endpoint": endpoint, "models": sorted(models), "sample_size": size,
        "since": audit["since"], "sampled": len(sample), "complete": len(sample) == size, "approvals": sample,
    }


def _normalize_recent_review_counts(
    counts: Mapping[str, int], *, catalog: dict[str, Any] | None = None, candidates: Mapping[str, ReviewerCandidate] | None = None
) -> dict[str, int]:
    if not isinstance(counts, Mapping):
        raise ValueError("recent_review_counts must be a mapping")
    active_catalog = catalog if catalog is not None else _current_catalog()
    active_candidates = candidates if candidates is not None else REVIEW_CANDIDATES
    normalized: dict[str, int] = {}
    for key, value in counts.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("recent_review_counts keys must be non-empty strings")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"recent_review_counts[{key!r}] must be a non-negative integer")
        stripped = key.strip()
        if stripped in active_candidates:
            model = active_candidates[stripped].concrete_model
        else:
            model = resolve_catalog_model_id(stripped, active_catalog) or stripped
        normalized[model] = normalized.get(model, 0) + value
    return normalized


def normalize_review_task_id(task_id: str, *, agent: str = "") -> str:
    """Compare task identities using the X-Agent suffix spelling, ignoring case."""
    value = task_id.strip()
    if agent:
        for prefix in (f"{agent}-", f"{agent}/"):
            if value.casefold().startswith(prefix.casefold()):
                value = value[len(prefix) :]
                break
    elif "/" in value:
        value = value.split("/", 1)[1]
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip(".-")
    return (safe or "task").casefold()


def review_task_id_comparison_keys(task_id: str, *, agent: str = "") -> frozenset[str]:
    """Retain raw and harness-stripped identities across reviewer seats."""
    from lu_machinery.agent_runtime.agent_identity import SEAT_ALIASES
    from lu_machinery.agent_runtime.registry import AGENTS

    value = task_id.strip().casefold()
    spellings = {value}
    for harness in {*AGENTS, *SEAT_ALIASES, agent} - {""}:
        for prefix in (f"{harness.casefold()}-", f"{harness.casefold()}/"):
            if value.startswith(prefix):
                spellings.add(value[len(prefix) :])
    return frozenset(re.sub(r"[^a-z0-9._-]+", "-", spelling).strip(".-") or "task" for spelling in spellings)


def red_team_seat_refusal(
    reviewer_models: Iterable[object],
    *,
    author_models: Iterable[object] = (),
    author_model: object = None,
    author_task_models: Iterable[object] = (),
    allow_same_model: bool = False,
) -> str | None:
    """Compare all known authors; an explicit model adds identity and never replaces evidence."""
    explicit = resolve_catalog_model_id(author_model)
    authors = {resolve_catalog_model_id(model) for model in author_models}
    if author_model and explicit is None:
        return "RED_TEAM_REFUSED: --review-author-model is not a catalog model; the flag only adds a comparison model"
    authors.discard(None)
    validated = {resolve_catalog_model_id(model) for model in author_task_models} - {None}
    if explicit is not None and validated and explicit not in validated:
        return "RED_TEAM_REFUSED: conflicting author identity; --review-author-model only adds a comparison model, never overwrites recorded task evidence"
    if explicit is not None:
        authors.add(explicit)
    if not authors:
        return "RED_TEAM_REFUSED: no validated author model; supply --review-author-model"
    if not allow_same_model and any(resolve_catalog_model_id(model) in authors for model in reviewer_models):
        return "RED_TEAM_REFUSED: reviewer model equals a branch author model"
    return None


# Operator 2026-09-27: "only claude, gpt and gemini should be involved in
# ukrainian content. no other models allowed if it is about ukrainian lang.
# culture, heritage."
UKRAINIAN_CONTENT_PATHS = (
    "curriculum/",
    "scripts/curriculum/",
    "scripts/data/stress_overrides.yaml",
    "scripts/verification/stress*",
    "scripts/pipeline/stress_annotator.py",
    "scripts/lexicon/",
    "site/src/lib/lexicon/",
    "scripts/review/prompts/",
    "scripts/build/phases/",
    "scripts/build/fresh/prompt*",
    "docs/epics/fresh-build-*",
    "schemas/activities-*",
)
_UKRAINIAN_CONTENT_FAMILIES = frozenset({"anthropic", "openai", "google"})


def is_ukrainian_content_change(inputs: ResolverInputs) -> bool:
    """Classify a review from its paths or explicit language routing signal."""
    if inputs.language_lane or inputs.review_profile.strip().casefold() == "ukrainian":
        return True
    return any(
        path == pattern or (pattern.endswith("/") and path.startswith(pattern)) or fnmatchcase(path, pattern)
        for path in (*inputs.changed_paths, *inputs.owned_paths)
        for pattern in UKRAINIAN_CONTENT_PATHS
    )


_UKRAINIAN_LOCALE_PATH = re.compile(r"(?:^|[/._-])uk(?:[/._-]|$)", re.IGNORECASE)
_CYRILLIC_PATH = re.compile(r"[\u0400-\u04ff]")
EXAM_VERSION_BASELINE_PATH = "scripts/quality/exam-version-literal-baseline.yaml"


def _is_safe_lesson_path(path: object) -> bool:
    return (
        isinstance(path, str)
        and bool(path)
        and not path.startswith("/")
        and "\\" not in path
        and ".." not in path.split("/")
    )


def lesson_content_globs(repository: str | None) -> tuple[str, ...]:
    """Return configured ``review_scheduler.lesson_content_paths`` entries for ``repository``."""
    lesson_paths = _scheduler_policy().get("lesson_content_paths") or {}
    repo_key = (repository or "").casefold()
    if not repo_key:
        return ()
    return next((tuple(value) for key, value in lesson_paths.items() if key.casefold() == repo_key), ())


def _is_actual_kubedojo_lesson_page(path: object) -> bool:
    """Whether ``path`` is an actual lesson page under ``src/content/docs/`` (``.md`` or ``.mdx``)."""
    if not (_is_safe_lesson_path(path) and isinstance(path, str) and path.startswith("src/content/docs/")):
        return False
    return PurePosixPath(path).suffix.casefold() in {".md", ".mdx"}


def _is_baseline_allowed_companion(path: object) -> bool:
    """Non-baseline paths permitted alongside ``EXAM_VERSION_BASELINE_PATH`` in the same PR."""
    if not (_is_safe_lesson_path(path) and isinstance(path, str)):
        return False
    if path.startswith("src/data/daily/"):
        return False
    if path.startswith("src/content/docs/"):
        return _is_actual_kubedojo_lesson_page(path)
    return PurePosixPath(path).suffix.casefold() in {".md", ".mdx", ".json"}


def is_lesson_content_change(inputs: ResolverInputs, *, require_changed_paths: bool = False) -> bool:
    """Whether every changed path is lesson content of the reviewed repository (C-10094).

    ``review_scheduler.lesson_content_paths`` names each repository's lesson globs. No paths, an unlisted
    repository or any path outside the globs is not lesson content, so the code/infra exclusions still bind.
    ``EXAM_VERSION_BASELINE_PATH`` qualifies only when listed verbatim for the repository, actually present
    in verified ``changed_paths`` with verified exact-base..head deletion-only lines, paired with at least
    one changed actual lesson page in ``changed_paths``, and accompanied by no non-lesson companions.
    """
    globs = lesson_content_globs(inputs.repository)
    if require_changed_paths and not inputs.changed_paths:
        return False
    paths = (*inputs.changed_paths, *inputs.owned_paths)
    if not (globs and paths):
        return False
    if not all(_is_safe_lesson_path(path) and any(fnmatchcase(path, glob) for glob in globs) for path in paths):
        return False
    if EXAM_VERSION_BASELINE_PATH not in paths:
        return True
    return (
        EXAM_VERSION_BASELINE_PATH in globs
        and inputs.exam_version_baseline_deletion_only is True
        and EXAM_VERSION_BASELINE_PATH in inputs.changed_paths
        and any(_is_actual_kubedojo_lesson_page(path) for path in inputs.changed_paths)
        and all(
            path == EXAM_VERSION_BASELINE_PATH or _is_baseline_allowed_companion(path)
            for path in paths
        )
    )


def same_model_lesson_red_team_allowed(inputs: ResolverInputs, *, require_changed_paths: bool = False) -> bool:
    """Whether a red-team review may use another worker of the author's model (#4300, kube-dojo #4964).

    Applies only to code-profile reviews of an all-lesson change in a repository listed under
    ``review_scheduler.lesson_content_paths`` (English ``.md``/``.mdx`` lesson pages, their ``.json``/``.md``
    lesson records and lab proofs, and ``EXAM_VERSION_BASELINE_PATH`` only with a changed actual lesson page
    and verified exact-base..head deletion-only baseline lines). All ``src/data/daily/`` files, code files
    (``.ts``, ``.js``, ``.astro``, etc.), Ukrainian content, infra or security scope, mixed changes, missing
    paths and unlisted repositories keep the existing refusal.
    """
    if (inputs.review_profile or "").strip().casefold() != "code":
        return False
    if is_ukrainian_content_change(inputs):
        return False
    paths = (*inputs.changed_paths, *inputs.owned_paths)
    if any(
        isinstance(path, str) and (_UKRAINIAN_LOCALE_PATH.search(path) or _CYRILLIC_PATH.search(path))
        for path in paths
    ):
        return False
    if any(
        isinstance(path, str)
        and path != EXAM_VERSION_BASELINE_PATH
        and (
            path.startswith("src/data/daily/")
            or (path.startswith("src/content/docs/") and not _is_actual_kubedojo_lesson_page(path))
            or PurePosixPath(path).suffix.casefold() not in {".md", ".mdx", ".json"}
        )
        for path in paths
    ):
        return False
    if is_security_sensitive_change(inputs.changed_paths, inputs.owned_paths):
        return False
    return is_lesson_content_change(inputs, require_changed_paths=require_changed_paths)


def catalog_author_exclusion(
    candidate: ReviewerCandidate, inputs: ResolverInputs, author_families: Iterable[str]
) -> str | None:
    """Why the catalog bars ``candidate`` from reviewing work by ``author_families``, or None (C-10093, #4322).

    ``excluded_author_families_by_profile`` and ``required_author_families_by_profile`` are catalog rules,
    not family independence, so no review mode or tier waives them. Ukrainian content keeps its seats
    whatever the requested profile (C-10094).
    """
    if not candidate.excluded_profile_author_families and not candidate.required_profile_author_families:
        return None
    # When verified changed_paths exist, caller-declared owned_paths must never
    # turn a non-Ukrainian diff into Ukrainian content and switch off C-10093.
    ukrainian_inputs = replace(inputs, owned_paths=()) if inputs.changed_paths else inputs
    profile = "ukrainian" if is_ukrainian_content_change(ukrainian_inputs) else inputs.review_profile.strip().casefold()
    family = next((f for f in sorted(author_families) if (profile, f) in candidate.excluded_profile_author_families), None)
    if family:
        return f"catalog excludes this seat from {profile} review of {family}-authored work (C-10093)"
    if candidate.required_profile_author_families:
        allowed = {f for p, f in candidate.required_profile_author_families if p == profile}
        if not allowed:
            return f"catalog restricts this seat to other review profiles, not {profile} (#4322)"
        non_bot = {f for f in author_families if f != VERIFIED_APP_BOT}
        if not non_bot or not (non_bot <= allowed):
            allowed_str = ", ".join(sorted(allowed))
            actual_str = ", ".join(sorted(non_bot)) or "none"
            return (
                f"catalog restricts this seat's {profile} review to {allowed_str}-authored work, "
                f"not {actual_str} (#4322)"
            )
    return None


# --- family resolution -------------------------------------------------------


from lu_machinery.identity import (
    _VALID_CONCRETE_FAMILIES as _VALID_CONCRETE_FAMILIES,
)
from lu_machinery.identity import (
    AMBIGUOUS_AUTHOR_FAMILY as AMBIGUOUS_AUTHOR_FAMILY,
)
from lu_machinery.identity import (
    AMBIGUOUS_HARNESS_SEATS as AMBIGUOUS_HARNESS_SEATS,
)
from lu_machinery.identity import (
    CONFLICTING_AUTHOR_FAMILY as CONFLICTING_AUTHOR_FAMILY,
)
from lu_machinery.identity import (
    CURSOR_AUTO_HARNESS_SEATS as CURSOR_AUTO_HARNESS_SEATS,
)
from lu_machinery.identity import (
    CURSOR_AUTO_MODEL_TOKENS as CURSOR_AUTO_MODEL_TOKENS,
)
from lu_machinery.identity import (
    CURSOR_AUTO_UNION_FAMILIES as CURSOR_AUTO_UNION_FAMILIES,
)
from lu_machinery.identity import (
    CURSOR_AUTO_UNION_FAMILY as CURSOR_AUTO_UNION_FAMILY,
)
from lu_machinery.identity import (
    UNATTESTED_AUTHOR_FAMILY as UNATTESTED_AUTHOR_FAMILY,
)
from lu_machinery.identity import (
    UNATTESTED_HARNESS_SEATS as UNATTESTED_HARNESS_SEATS,
)
from lu_machinery.identity import (
    UNATTESTED_MODEL_TOKENS as UNATTESTED_MODEL_TOKENS,
)
from lu_machinery.identity import (
    UNKNOWN_AUTHOR_FAMILY as UNKNOWN_AUTHOR_FAMILY,
)
from lu_machinery.identity import (
    UNRESOLVED_AUTHOR_FAMILIES as UNRESOLVED_AUTHOR_FAMILIES,
)
from lu_machinery.identity import (
    resolve_author_family as resolve_author_family,
)
from lu_machinery.identity import (
    resolve_family as resolve_family,
)

# --- candidates ---------------------------------------------------------------


@dataclass(frozen=True)
class ReviewerCandidate:
    name: str
    family: str
    concrete_model: str
    route: str
    transport: str
    invocation: str
    quality_tier: str
    last_resort: bool = False
    seat_priority: int = 100
    model_roles: frozenset[str] = field(default_factory=frozenset)
    # Optional subset for semantic ranking, never a grant of activity roles.
    suitability_roles: frozenset[str] = field(default_factory=frozenset)
    # Same-model route preference; other models retain their resource ranking.
    transport_fallback_for: str | None = None
    health_keys: frozenset[str] = field(default_factory=frozenset)
    requires_silence_timeout: bool = False
    # Fail-closed data-egress gate: eligible only when the caller's
    # data_egress_policy exactly matches this value. None = no egress gate.
    requires_data_egress_policy: str | None = None
    # Hard exclusion regardless of anything else (e.g. cost policy).
    always_excluded_reason: str | None = None
    review_profiles: frozenset[str] = field(default_factory=lambda: frozenset({"code"}))
    capabilities: frozenset[str] = field(default_factory=frozenset)
    # Domains (review_profile-adjacent, e.g. "folk_content") where this
    # candidate is a hard no per model-assignment.md carve-outs.
    domain_excluded_from: frozenset[str] = field(default_factory=frozenset)
    # Author families for which this candidate is advisory-only rather than
    # hard-excluded on a same-family match (e.g. openai_frontier for an
    # OpenAI-family author: still consulted, never the formal gate).
    advisory_only_for_author_families: frozenset[str] = field(default_factory=frozenset)
    # (review profile, author family) pairs this candidate never formally reviews (C-10093: Sol on Google
    # code/infra); a frozenset of pairs keeps the frozen candidate hashable.
    excluded_profile_author_families: frozenset[tuple[str, str]] = field(default_factory=frozenset)
    # When non-empty, this candidate reviews only the listed (review profile, author family) pairs (#4322:
    # Astra on Google code/infra/English lessons). Every non-bot author family on the branch must be in it.
    required_profile_author_families: frozenset[tuple[str, str]] = field(default_factory=frozenset)
    # When set, reviews of record using this seat must run at this exact reasoning effort (#4322).
    required_effort: str | None = None
    endpoint: str = ""
    formal_review_eligible: bool = False
    formal_review_exclusion_reason: str = ""
    participant: str = ""
    adapter_transport: str = ""
    catalog_transport: str = ""
    sealed_executable: str = ""
    quota_bucket: str = ""
    credential_bucket: str = ""
    quota_limit: int = 0
    credential_limit: int = 0
    capacity_weight: float = 1.0


def _current_catalog() -> dict[str, Any]:
    return load_model_catalog()


def _scheduler_policy(catalog: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
    source = catalog if catalog is not None else _current_catalog()
    policy = source["review_scheduler"]
    assert isinstance(policy, Mapping)
    return policy


def _scheduler_policy_version(catalog: Mapping[str, Any] | None = None) -> str:
    return str(_scheduler_policy(catalog)["policy_version"])


def _catalog_candidate(name: str, catalog: Mapping[str, Any] | None = None) -> ReviewerCandidate:
    from lu_machinery.review.role_resolution import resolve_routing_reference

    source = catalog if catalog is not None else _current_catalog()
    seat_priority = 100
    if "roles" in source:
        matches = [
            (seat_name, route_name)
            for seat_name, seat in source["seats"].items()
            for route_name, route in seat["routes"].items()
            if route.get("legacy_name") == name
        ]
        seat_name, route_name = matches[0]
        seat_priority = int(source["seats"][seat_name].get("priority", 100))
        raw = resolve_routing_reference(
            {"role": "legacy_reviewers", "seat": seat_name, "route_name": route_name, "field": "candidate"},
            dict(source),
        )
    else:
        raw = source["review_candidates"][name]
    model_id = raw["model_id"]
    model = source["models"][model_id]
    endpoint = source["review_scheduler"]["endpoints"].get(raw["route"], {})
    endpoint_models = endpoint.get("models", [])
    endpoint_formal = bool(endpoint.get("formal_review_eligible", False))
    model_formal = isinstance(endpoint_models, list) and model_id in endpoint_models
    exclusion_reason = str(endpoint.get("formal_review_exclusion_reason", ""))
    if endpoint_formal and not model_formal:
        exclusion_reason = f"sealed endpoint {raw['route']!r} is not pinned for model {model_id!r}"
    candidate = ReviewerCandidate(
        name=name,
        family=model["family"],
        concrete_model=model_id,
        route=raw["route"],
        transport=raw["transport"],
        invocation=raw["invocation"],
        quality_tier=model["tier"],
        last_resort=raw.get("last_resort", False),
        seat_priority=seat_priority,
        model_roles=frozenset(model["roles"]),
        suitability_roles=frozenset(raw.get("suitability_roles", [])),
        transport_fallback_for=raw.get("transport_fallback_for"),
        health_keys=frozenset(raw.get("health_keys", [])),
        requires_silence_timeout=bool(raw.get("requires_silence_timeout", False)),
        requires_data_egress_policy=raw.get("requires_data_egress_policy"),
        review_profiles=frozenset(raw.get("review_profiles", [])),
        capabilities=frozenset(raw.get("capabilities", [])),
        domain_excluded_from=frozenset(raw.get("domain_excluded_from", [])),
        advisory_only_for_author_families=frozenset(raw.get("advisory_only_for_author_families", [])),
        excluded_profile_author_families=frozenset(
            (profile, family)
            for profile, families in raw.get("excluded_author_families_by_profile", {}).items()
            for family in families
        ),
        required_profile_author_families=frozenset(
            (profile, family)
            for profile, families in raw.get("required_author_families_by_profile", {}).items()
            for family in families
        ),
        required_effort=raw.get("required_effort"),
        endpoint=raw["route"],
        formal_review_eligible=endpoint_formal and model_formal,
        formal_review_exclusion_reason=exclusion_reason,
        participant=endpoint.get("participant", ""),
        adapter_transport=endpoint.get("adapter_transport", ""),
        catalog_transport=endpoint.get("catalog_transport", ""),
        sealed_executable=endpoint.get("sealed_executable", ""),
        quota_bucket=endpoint.get("quota_bucket", ""),
        credential_bucket=endpoint.get("credential_bucket", ""),
        quota_limit=int(endpoint.get("quota_limit", 0)),
        credential_limit=int(endpoint.get("credential_limit", 0)),
        capacity_weight=float(endpoint.get("capacity_weight", 0)),
    )

    if account_key := codex_account_key(candidate):
        candidate = replace(candidate, quota_bucket=account_key, credential_bucket=account_key)
    return candidate


_DERIVED_CACHE_LOCK = threading.Lock()
_DERIVED_CACHE_CATALOG: dict[str, Any] | None = None
_DERIVED_CACHE_AGENT_DEFAULTS_KEY: tuple[Any, ...] | None = None
_DERIVED_CACHE_CANDIDATES: dict[str, ReviewerCandidate] | None = None
_DERIVED_CACHE_LADDERS: dict[str, tuple[tuple[ReviewerCandidate, ...], ...]] | None = None


def _agent_defaults_cache_key() -> tuple[Any, ...] | None:
    try:
        from lu_machinery.config_layer.agent_defaults import AGENT_DEFAULTS_CONFIG
        from lu_machinery.config_layer.loader import config_cache_key

        return config_cache_key(AGENT_DEFAULTS_CONFIG)
    except Exception:
        return None


def _current_derived_views(
    catalog: dict[str, Any] | None = None,
) -> tuple[dict[str, ReviewerCandidate], dict[str, tuple[tuple[ReviewerCandidate, ...], ...]]]:
    global _DERIVED_CACHE_CATALOG, _DERIVED_CACHE_AGENT_DEFAULTS_KEY
    global _DERIVED_CACHE_CANDIDATES, _DERIVED_CACHE_LADDERS
    source = catalog if catalog is not None else _current_catalog()
    agent_defaults_key = _agent_defaults_cache_key() if catalog is None else None
    if catalog is None and agent_defaults_key is not None:
        with _DERIVED_CACHE_LOCK:
            if (
                source is _DERIVED_CACHE_CATALOG
                and agent_defaults_key == _DERIVED_CACHE_AGENT_DEFAULTS_KEY
                and _DERIVED_CACHE_CANDIDATES is not None
                and _DERIVED_CACHE_LADDERS is not None
            ):
                return _DERIVED_CACHE_CANDIDATES, _DERIVED_CACHE_LADDERS
    candidates = {name: _catalog_candidate(name, source) for name in source["review_candidates"]}
    ladders = {
        risk: tuple(tuple(candidates[name] for name in rung) for rung in source["review_ladders"][risk])
        for risk in sorted(VALID_RISKS)
    }
    if catalog is None and agent_defaults_key is not None:
        with _DERIVED_CACHE_LOCK:
            _DERIVED_CACHE_CATALOG = source
            _DERIVED_CACHE_AGENT_DEFAULTS_KEY = agent_defaults_key
            _DERIVED_CACHE_CANDIDATES = candidates
            _DERIVED_CACHE_LADDERS = ladders
    return candidates, ladders


class _LiveCatalogDict(dict[str, Any]):
    """Read-through live mapping over ``model_catalog.yaml`` with ``monkeypatch.setitem`` support."""

    def __init__(self, loader: Callable[[], dict[str, Any]]) -> None:
        super().__init__()
        self._loader = loader
        self._overrides: dict[str, Any] = {}
        self._deleted: set[str] = set()

    def _effective(self) -> dict[str, Any]:
        live = dict(self._loader())
        for key in self._deleted:
            live.pop(key, None)
        live.update(self._overrides)
        return live

    def __getitem__(self, key: str) -> Any:
        return self._effective()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self._effective().get(key, default)

    def __contains__(self, key: object) -> bool:
        return key in self._effective()

    def __iter__(self):
        return iter(self._effective())

    def __len__(self) -> int:
        return len(self._effective())

    def keys(self):
        return self._effective().keys()

    def values(self):
        return self._effective().values()

    def items(self):
        return self._effective().items()

    def copy(self) -> dict[str, Any]:
        return self._effective()

    def __setitem__(self, key: str, value: Any) -> None:
        self._deleted.discard(key)
        live = self._loader()
        if key in live and live[key] == value:
            self._overrides.pop(key, None)
        else:
            self._overrides[key] = value

    def __delitem__(self, key: str) -> None:
        if key not in self._effective():
            raise KeyError(key)
        self._overrides.pop(key, None)
        if key in self._loader():
            self._deleted.add(key)

    def pop(self, key: str, *args: Any) -> Any:
        eff = self._effective()
        if key in eff:
            val = eff[key]
            self.__delitem__(key)
            return val
        if args:
            return args[0]
        raise KeyError(key)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _LiveCatalogDict):
            return self._effective() == other._effective()
        return self._effective() == other

    def __repr__(self) -> str:
        return repr(self._effective())


def review_candidates() -> dict[str, ReviewerCandidate]:
    """Return live catalog-backed review candidates (reflecting any active runtime override)."""
    return dict(REVIEW_CANDIDATES)


def review_ladders() -> dict[str, tuple[tuple[ReviewerCandidate, ...], ...]]:
    """Return live catalog-backed review ladders (reflecting any active runtime override)."""
    return dict(REVIEW_LADDERS)


def _live_review_candidates() -> dict[str, ReviewerCandidate]:
    return _current_derived_views()[0]


def _live_review_ladders() -> dict[str, tuple[tuple[ReviewerCandidate, ...], ...]]:
    return _current_derived_views()[1]


REVIEW_CANDIDATES: dict[str, ReviewerCandidate] = _LiveCatalogDict(_live_review_candidates)


def candidate_dispatch_model(candidate: ReviewerCandidate) -> str:
    """The ``--model`` a review dispatch to ``candidate`` must send.

    A Cursor seat runs its exact Cursor slug (``grok-4.7-high``), because that
    slug is what the runtime then attests; other routes use the catalog id.
    """
    if candidate.transport == "cursor":
        return invocation_model(candidate.invocation) or candidate.concrete_model
    return candidate.concrete_model


# Catalog ids a Cursor review receipt may attest: the Cursor seats the resolver
# can select (pinned on the formal Cursor endpoint, #9488). Composer, Auto and
# Cursor-routed Claude are unpinned, so a verdict from them is never recorded.
def formal_cursor_review_models() -> frozenset[str]:
    return frozenset(
        candidate.concrete_model
        for candidate in REVIEW_CANDIDATES.values()
        if candidate.route == "cursor" and candidate.transport == "cursor" and candidate.formal_review_eligible
    )


def _catalog_ladder(risk: str) -> tuple[tuple[ReviewerCandidate, ...], ...]:
    return _current_derived_views()[1][risk]


def _live_scheduler_policy() -> dict[str, Any]:
    policy = _current_catalog()["review_scheduler"]
    assert isinstance(policy, dict)
    return policy


REVIEW_LADDERS: dict[str, tuple[tuple[ReviewerCandidate, ...], ...]] = _LiveCatalogDict(_live_review_ladders)
_SCHEDULER_POLICY: dict[str, Any] = _LiveCatalogDict(_live_scheduler_policy)


if TYPE_CHECKING:
    FORMAL_CURSOR_REVIEW_MODELS: frozenset[str]
    OPENAI_FRONTIER: ReviewerCandidate
    DEFAULT_CODE_LADDER: tuple[tuple[ReviewerCandidate, ...], ...]
    CRITICAL_CODE_LADDER: tuple[tuple[ReviewerCandidate, ...], ...]

_LAZY_CONSTANTS: dict[str, Any] = {}


def __getattr__(name: str) -> Any:
    """Resolve legacy catalog-derived module constants lazily so importing the module parses no YAML."""
    if name in _LAZY_CONSTANTS:
        return _LAZY_CONSTANTS[name]
    if name == "FORMAL_CURSOR_REVIEW_MODELS":
        value: Any = formal_cursor_review_models()
    elif name == "OPENAI_FRONTIER":
        value = REVIEW_CANDIDATES["openai_frontier"]
    elif name == "DEFAULT_CODE_LADDER":
        value = REVIEW_LADDERS["medium"]
    elif name == "CRITICAL_CODE_LADDER":
        value = REVIEW_LADDERS["critical"]
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    _LAZY_CONSTANTS[name] = value
    return value

_HEALTH_RANK: dict[str, int] = {"healthy": 0, "degraded": 1, "near_cap": 2, "degraded_telemetry": 3, "unhealthy": 4}
_HEALTH_ALIASES: dict[str, str | None] = {
    "healthy": "healthy",
    "cool": "healthy",
    "pre_launch": "healthy",
    "degraded": "degraded",
    "warm": "degraded",
    "near_cap": "near_cap",
    "hot": "near_cap",
    "degraded_telemetry": "degraded_telemetry",
    # routing-budget emits this when CodexBar probe fails/times out. That is
    # missing capacity evidence, not a proven dead seat — fail-open like
    # "unknown" (operator 2026-08-03: red probe must not ban CF lanes).
    "unavailable": None,
    # The endpoint uses unknown when budget evidence is absent. Preserve the
    # module's fail-open convention by treating it exactly like a missing key.
    "unknown": None,
    # state_router sets agents.<route>.status="need_login" when a lane is
    # unauthenticated (for example Cursor NEED_LOGIN). That lane cannot review,
    # so treat it as unhealthy rather than failing whole-snapshot resolution.
    "need_login": "unhealthy",
    "unhealthy": "unhealthy",
}


def _health_rank(status: str | None) -> int:
    # Unknown is eligible without attesting health; this rank is ordering only.
    if status is None:
        return 0
    return _HEALTH_RANK[status]


def _normalize_health_status(value: object, *, label: str) -> str | None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} health status must be a non-empty string")
    token = value.strip().lower()
    if token not in _HEALTH_ALIASES:
        raise ValueError(f"{label} has unsupported health status {value!r}; expected one of {sorted(_HEALTH_ALIASES)}")
    return _HEALTH_ALIASES[token]


def normalize_routing_snapshot(snapshot: Mapping[str, object] | None) -> dict[str, str]:
    """Accept either a flat route->status map or `/api/state/routing-budget`."""
    if not snapshot:
        return {}
    if not isinstance(snapshot, Mapping):
        raise ValueError("routing snapshot must be a mapping")
    if "agents" not in snapshot:
        normalized_flat: dict[str, str] = {}
        for route, status in snapshot.items():
            normalized_status = _normalize_health_status(status, label=str(route))
            if normalized_status is not None:
                normalized_flat[str(route)] = normalized_status
        return normalized_flat

    agents = snapshot.get("agents")
    if not isinstance(agents, Mapping):
        raise ValueError("routing snapshot agents must be a mapping")
    normalized: dict[str, str] = {}
    for route, raw in agents.items():
        if not isinstance(raw, Mapping):
            raise ValueError(f"routing snapshot agents.{route} must be a mapping")
        health = raw.get("health")
        status = raw.get("status")
        is_healthy = isinstance(health, Mapping) and health.get("healthy") is True
        if is_healthy and status == "unavailable":
            normalized[str(route)] = "degraded_telemetry"
            continue
        if isinstance(health, Mapping) and health.get("healthy") is False:
            normalized[str(route)] = "unhealthy"
            continue
        if status is None and is_healthy:
            normalized[str(route)] = "healthy"
            continue
        if status is None:
            # A transaction-local scheduler snapshot may carry only pressure
            # counters. Health remains fail-open when it is genuinely absent.
            continue
        if isinstance(status, str):
            status = credit_lane.pool_pace_status(raw, status)
        normalized_status = _normalize_health_status(status, label=f"agents.{route}")
        if normalized_status is not None:
            normalized[str(route)] = normalized_status
    return normalized


@dataclass(frozen=True)
class ResolverInputs:
    # Concrete seat/model id, OR a "<ambiguous-harness>:<concrete-model>"
    # composite (e.g. "cursor:claude-opus-5-6") disambiguating a multi-model
    # harness session. See resolve_author_family for the exact contract.
    author_model: str
    review_profile: str = "code"
    risk: str = "medium"
    domain: str = "code"
    changed_paths: tuple[str, ...] = ()
    language_lane: bool = False
    required_capabilities: frozenset[str] = field(default_factory=frozenset)
    # Optional exact catalog model role (for example ``security_review``).
    # When omitted, profile/risk role suitability comes from model_catalog.
    requested_role: str | None = None
    # Fail-closed: None/unrecognized means the strictest reading, not "anything goes."
    data_egress_policy: str | None = None
    isolation_required: bool = False
    # Fresh CodexBar/routing-budget snapshot: seat or family name -> health status
    # ("healthy" | "degraded" | "near_cap" | "unhealthy"). Optional — omit for a
    # snapshot-blind resolution (ladder order alone decides).
    routing_snapshot: Mapping[str, object] | None = None
    # Explicit, caller-asserted author model family (e.g. from session logs),
    # validated against _VALID_CONCRETE_FAMILIES. Required to disambiguate a
    # bare ambiguous-harness author_model; optional corroboration otherwise —
    # a mismatch against the resolved family is a fail-closed conflict.
    author_family: str | None = None
    # Exact PR head used solely for a stable final tie-break among equal
    # quality/pressure candidates. It never relaxes a hard policy gate.
    exact_head: str | None = None
    # Formal review is the resolver's normal mode. Advisory callers may opt
    # out only when they are not attempting to satisfy the cross-family gate.
    formal_review: bool = True
    # An explicit pin is an exceptional pressure override. It still receives
    # every safety, independence, egress, isolation, executable and circuit
    # gate; a missing reason fails closed.
    pinned_candidate: str | None = None
    pressure_override_reason: str | None = None
    # Seats whose own boundary this change governs. Empty means "no subject
    # information" and must leave selection byte-identical.
    subject_seats: frozenset[str] = field(default_factory=frozenset)
    subject_families: frozenset[str] = field(default_factory=frozenset)
    owned_paths: tuple[str, ...] = ()
    # Normalized paths that inferred a subject seat. Trace text only.
    subject_evidence: tuple[str, ...] = ()
    # Concrete families that previously refused this PR via a provider safety filter (subject refusal).
    # Excluded across all heads of the PR so the same company is not asked again.
    safety_refused_families: frozenset[str] = field(default_factory=frozenset)
    first_reviewer_family: str | None = None
    # Complete branch authorship (#9739): every committed author family plus an
    # incoming writer's (``record_cf_verdict.collect_branch_review_facts``).
    # Selection checks the whole set and partitions the approved mixed-family pair.
    # ``author_model``/``author_family`` may
    # add to it but never replace or shrink it. Empty keeps single-author mode.
    author_families: frozenset[str] = field(default_factory=frozenset)
    author_models: tuple[str | None, ...] = ()
    author_task_models: tuple[str, ...] = ()
    # Complete committed attribution, retained when a mixed-family pair divides review scope.
    author_commits: tuple[tuple[str, str], ...] = ()
    # Commits whose authorship was not proven. A red-team-only seat refuses
    # these even when a receipt admitted them for ordinary red-team review.
    unknown_history: tuple[str, ...] = ()
    # Verified app-bot commits have no model. A red-team-only seat refuses
    # them: that exception covers the restricted author's commits only.
    app_bot_commits: tuple[str, ...] = ()
    # The account a claude-route reviewer runs as: the account part of its
    # route key (#10619, #10630). Required, with no default: a construction
    # without a ``ClaudeAccount`` raises ``TypeError``. A mapping
    # ``routing_snapshot`` is bound to this account on construction (and on
    # every ``replace``), so the resolver only ever holds the account's
    # ``claude_account_lane.bind_snapshot`` view; a snapshot already bound to
    # another account raises ``AccountRequired`` (#10770). The plan-headroom
    # stop reads the claude lane's usage as it. An unresolved account excludes
    # every claude-route seat and no other.
    claude_account: ClaudeAccount = field(kw_only=True)
    # A structural check that no quota decides (authoring feasibility, verdict
    # qualification). The account still decides: an unresolved one removes the
    # claude seats. Headroom is omitted explicitly; pauses still apply.
    structural: bool = field(default=False, kw_only=True)
    # The reviewed repository (``owner/name``) whose paths ``owned_paths`` name. None, or a
    # repository the fleet catalog cannot resolve, keeps the pre-extraction ``scripts/``
    # relocation (``subject_seat.legacy_scripts_layout``).
    repository: str | None = field(default=None, kw_only=True)
    # Verified exact-base..head Git proof that EXAM_VERSION_BASELINE_PATH has strictly
    # deletion-only line changes (no additions, modifications, mode/type changes, file
    # add/delete, or ambiguous merge-base). Default False fails closed.
    exam_version_baseline_deletion_only: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        require_account(self.claude_account)
        if type(self.exam_version_baseline_deletion_only) is not bool:
            raise TypeError("exam_version_baseline_deletion_only must be a bool")
        if isinstance(self.routing_snapshot, Mapping) and self.routing_snapshot:
            bound = bind_snapshot(self.routing_snapshot, account=self.claude_account)
            object.__setattr__(self, "routing_snapshot", bound)


def complete_author_families(inputs: ResolverInputs, single_family: str) -> frozenset[str] | None:
    """Complete author families before any per-seat partition, or None for conflicting attribution.

    Without ``inputs.author_families`` this is just ``single_family``.
    Unknown committed authors are reviewable by any known reviewer family (#9944).
    A verified app bot (#10531) has no model family: it is a complete
    attribution that no reviewer family matches.
    """
    committed = {family for _sha, family in inputs.author_commits} - {VERIFIED_APP_BOT}
    if not committed <= inputs.author_families:
        return None
    if not inputs.author_families:
        return frozenset({single_family})
    members = set(inputs.author_families)
    if inputs.author_model or inputs.author_family:
        members.add(single_family)
    if not all(
        member in _VALID_CONCRETE_FAMILIES
        or member in {CURSOR_AUTO_UNION_FAMILY, UNKNOWN_AUTHOR_FAMILY, VERIFIED_APP_BOT}
        for member in members
    ):
        return None
    return frozenset(members)


_FAMILY_NAMES = {"anthropic": "Anthropic", "google": "Google", "openai": "OpenAI"}


def is_mixed_family_set(families: Iterable[str]) -> bool:
    """An approved pair set, and nothing else (a verified app bot is not a family)."""
    return frozenset(families) - {VERIFIED_APP_BOT} in MIXED_REVIEW_SETS


def _is_mixed_pair_candidate(inputs: ResolverInputs) -> bool:
    """Whether ``inputs`` is a code/infra mixed-family branch whose commits could take the pair."""
    authors = complete_author_families(inputs, resolve_author_family(inputs.author_model, inputs.author_family))
    committed = frozenset(family for _sha, family in inputs.author_commits) - {VERIFIED_APP_BOT}
    return (
        inputs.review_profile in {"code", "infra"} and not inputs.language_lane
        and is_mixed_family_set(committed)
        and authors is not None and authors - {VERIFIED_APP_BOT} == committed
    )


def has_eligible_outside_reviewer(
    inputs: ResolverInputs,
    *,
    candidates: Iterable[ReviewerCandidate] | None = None,
    catalog: dict[str, Any] | None = None,
) -> bool:
    """Whether any catalog seat outside all branch author families is structurally eligible for the whole head."""
    author_family = resolve_author_family(inputs.author_model, inputs.author_family)
    authors = complete_author_families(inputs, author_family)
    if authors is None:
        return False
    probe = replace(inputs, routing_snapshot=None, structural=True, pinned_candidate=None, formal_review=True)
    if probe.owned_paths or probe.subject_seats or probe.subject_families:
        prepared = prepare_subject_exclusion(
            subject_seats=probe.subject_seats, subject_families=probe.subject_families,
            owned_paths=probe.owned_paths, repository=probe.repository,
        )
        if prepared.fail_closed_reason:
            return False
        probe = replace(probe, subject_seats=prepared.seats, subject_families=prepared.families, subject_evidence=prepared.evidence)
    pool = tuple(candidates) if candidates is not None else tuple(
        c for c in REVIEW_CANDIDATES.values() if gemini_api_provider(c) is None
    )
    return any(
        c.family not in authors and _evaluate_candidate(
            c, probe, author_family=author_family, review_mode="cross_family", catalog=catalog, allow_mixed_pair=False,
        ).status == "eligible"
        for c in pool
    )


def mixed_family_review(
    inputs: ResolverInputs,
    *,
    candidates: Iterable[ReviewerCandidate] | None = None,
    catalog: dict[str, Any] | None = None,
) -> bool:
    """The one decision for the mixed-family pair fallback: only when no eligible whole-head outsider exists."""
    return _is_mixed_pair_candidate(inputs) and not has_eligible_outside_reviewer(
        inputs, candidates=candidates, catalog=catalog
    )


class SharedAuthorCommit(ValueError):
    """A valid mixed-family attribution cannot be split into independent scopes."""


def has_shared_author_commit(commits: tuple[tuple[str, str], ...]) -> bool:
    """Distinguish a valid shared commit from other failures to build a pair."""
    family = next((family for _sha, family in commits if family != VERIFIED_APP_BOT), "")
    try:
        mixed_family_scope(commits, family)
    except SharedAuthorCommit:
        return True
    return False


def mixed_family_scope(author_commits: Iterable[tuple[str, str]], reviewer_family: str) -> tuple[str, ...]:
    """Every commit outside the reviewer's family; a commit two families authored has no partition.

    Rule: each commit is reviewed by a seat outside its family, each seat's scope is the commits
    its own family did not author, and the gate needs an approval covering every author family.
    """
    commits = tuple(author_commits)
    families = frozenset(family for _sha, family in commits) - {VERIFIED_APP_BOT}
    if not is_mixed_family_set(families) or reviewer_family not in families:
        names = [_FAMILY_NAMES[family] for family in sorted(families & _FAMILY_NAMES.keys())]
        named = " or ".join(names) if len(names) <= 2 else f"{', '.join(names[:-1])} or {names[-1]}"
        raise ValueError(f"mixed-family review requires an {named or 'author-family'} seat")
    if len(families) > 2 and any(family == VERIFIED_APP_BOT for _sha, family in commits):
        # The Anthropic/OpenAI pair keeps bot commits as whole-head context; the three-family pair has no seat scoped to them.
        raise ValueError("three-family review cannot scope a verified app-bot commit")
    attributed = [(sha, family) for sha, family in commits if family in families]
    if any(not is_commit_id(sha) for sha, _family in attributed):
        raise ValueError("mixed-family review requires complete commit scopes for both families")
    if len({sha for sha, _family in attributed}) != len(set(attributed)):
        raise SharedAuthorCommit("mixed-family review cannot partition a commit authored by both families")
    return tuple(sorted({sha for sha, family in attributed if family != reviewer_family}))


@dataclass(frozen=True)
class CommitReviewScope:
    reviewer_family: str
    author_family: str
    commits: tuple[str, ...]
    context_head: str | None


@dataclass(frozen=True)
class CandidateResult:
    name: str
    concrete_model: str
    family: str
    route: str
    transport: str
    invocation: str
    quality_tier: str
    requires_silence_timeout: bool
    status: CandidateStatus
    reason: str | None
    health: str | None
    capacity: ReviewCapacity | None = None
    suitability_rank: int | None = None
    # Pure deterministic balancing receipt for eligible candidates. The tuple
    # is deliberately opaque-but-stable so ledger callers can persist the
    # exact decision without this resolver acquiring storage authority.
    selection_score: tuple[object, ...] | None = None
    # Credit-period receipt when a lane's published
    # ``credit_balance_present`` state decided this candidate's eligibility.
    credit: Mapping[str, object] | None = field(default=None, hash=False)

    @property
    def quota_bucket(self) -> str:
        """Canonical quota bucket for persistence with this pure receipt."""
        if self.route == "codex":
            return codex_account_key(self) or ""
        endpoint = _scheduler_policy()["endpoints"].get(self.route, {})
        return str(endpoint.get("quota_bucket", ""))

    @property
    def credential_bucket(self) -> str:
        """Credential-sharing bucket bound to the sealed ACP participant."""
        if self.route == "codex":
            return codex_account_key(self) or ""
        endpoint = _scheduler_policy()["endpoints"].get(self.route, {})
        return str(endpoint.get("credential_bucket", ""))

    @property
    def quota_limit(self) -> int:
        """Rolling-window accounting capacity supplied to ledger admission."""
        endpoint = _scheduler_policy()["endpoints"].get(self.route, {})
        return int(endpoint.get("quota_limit", 0))

    @property
    def credential_limit(self) -> int:
        """Shared credential admission capacity supplied to the ledger."""
        endpoint = _scheduler_policy()["endpoints"].get(self.route, {})
        return int(endpoint.get("credential_limit", 0))

    @property
    def participant(self) -> str:
        """Exact ACPX participant used by the sealed review executable."""
        endpoint = _scheduler_policy()["endpoints"].get(self.route, {})
        return str(endpoint.get("participant", ""))

    @property
    def adapter_transport(self) -> str:
        """Runner-owned adapter transport, distinct from catalog model transport."""
        endpoint = _scheduler_policy()["endpoints"].get(self.route, {})
        return str(endpoint.get("adapter_transport", ""))

    @property
    def sealed_executable(self) -> str:
        """Canonical sealed execution boundary that invokes the participant."""
        endpoint = _scheduler_policy()["endpoints"].get(self.route, {})
        return str(endpoint.get("sealed_executable", ""))


@dataclass(frozen=True)
class ReviewerResolution:
    selected: CandidateResult | None
    advisory: tuple[CandidateResult, ...]
    trace: tuple[CandidateResult, ...]
    substitution_note: str | None
    policy_version: str
    catalog_reviewed_on: str
    resolved_risk: str
    # Set (non-None) instead of walking the ladder at all when the author's
    # model family could not be resolved to a concrete family — unknown,
    # ambiguous-harness, or conflicting-signal identities never get a formal
    # reviewer selected, since there is nothing reliable to diff a
    # candidate's family against.
    fail_closed_reason: str | None = None
    # Two-seat plan. Mixed critical-tier authors carry review_scopes; the existing
    # generic unattested-harness plan does not. ``selected`` stays None — there
    # is no single reviewer of record; BOTH quorum seats must independently
    # return an exact-head PASS verdict. Because the seats are from distinct
    # attested families and the hidden author is at most one family, at
    # least one quorum verdict is necessarily cross-family.
    quorum: tuple[CandidateResult, ...] = ()
    quorum_rule: str | None = None

    @property
    def reason_code(self) -> str | None:
        # Typed refusals use a prefix in the existing receipt field. Ordinary
        # resolutions keep the same serialized fields as historical receipts.
        for code in (_BROWSER_UNAVAILABLE, _ROUTING_STALE, PROVIDER_SAFETY_REFUSAL_NO_ALTERNATE):
            if self.fail_closed_reason and self.fail_closed_reason.startswith(f"{code}:"):
                return code
        return None

    @property
    def review_scopes(self) -> tuple[CommitReviewScope, ...]:
        return ()


@dataclass(frozen=True)
class MixedFamilyResolution(ReviewerResolution):
    review_scopes: tuple[CommitReviewScope, ...] = ()


@dataclass(frozen=True)
class RedTeamResolution(ReviewerResolution):
    review_mode: str = "red_team"
    limitation: str = "Separate non-author red-team review; this label does not attest cross-family review."


_DUAL_FAMILY_QUORUM_RULE = (
    "unattested-harness author (harness attests no pinned model): the formal gate "
    "requires two independent exact-head PASS verdicts from distinct attested, "
    "formal-review-eligible families; whichever family the hidden author actually "
    "was, at least one verdict is necessarily cross-family"
)

PROVIDER_SAFETY_REFUSAL_NO_ALTERNATE = "PROVIDER_SAFETY_REFUSAL_NO_ALTERNATE"


def _safety_refusal_no_alternate(refused_families: frozenset[str]) -> str:
    """One-line refusal when no other qualified reviewer family is free after a provider safety refusal."""
    refused_list = ", ".join(sorted(refused_families))
    return (
        f"{PROVIDER_SAFETY_REFUSAL_NO_ALTERNATE}: no other qualified reviewer family is free for this pull request "
        f"after excluding {refused_list} (provider safety filter refusal); will not retry {refused_list}"
    )


def _plan_refusal(resolution: ReviewerResolution, inputs: ResolverInputs) -> ReviewerResolution:
    """Explain a failed selection without treating unrelated capacity readings as its cause."""
    detail = resolution.fail_closed_reason
    stale = [
        row.name for row in resolution.trace
        if row.reason == STALE_ROUTE and row.health != "unhealthy"
        and (not inputs.pinned_candidate or row.name == inputs.pinned_candidate)
    ]
    if stale:
        from lu_machinery.api.state_router import ROUTING_BUDGET_TTL_S

        # Monitor refreshes asynchronously. A new read after one cache TTL can
        # trigger another attempt, but cannot guarantee a fresh observation.
        attempt = datetime.now(UTC) + timedelta(seconds=ROUTING_BUDGET_TTL_S)
        fields = [f"stale_routes={','.join(stale)}"]
        diagnostics = (inputs.routing_snapshot or {}).get("diagnostics")
        if isinstance(diagnostics, Mapping):
            fields.append(f"snapshot_freshness={credit_lane.snapshot_freshness(diagnostics)[0]}")
            for key in ("data_age_s", "stale_threshold_s"):
                value = diagnostics.get(key)
                if type(value) is int or (isinstance(value, float) and math.isfinite(value)):
                    fields.append(f"{key}={value}")
        fields.append(f"next_refresh_attempt_at={attempt.isoformat()}")
        if detail:
            fields.append(detail)
        detail = f"{_ROUTING_STALE}: retryable=true " + " ".join(fields)
    if "browser" in inputs.required_capabilities:
        browser = f"{_BROWSER_UNAVAILABLE}: no eligible review plan satisfies the required browser capability"
        detail = f"{browser}; {detail}" if detail else browser
    return replace(resolution, fail_closed_reason=detail)


def _health_of(candidate: ReviewerCandidate, health: Mapping[str, str] | None) -> str | None:
    """``candidate``'s status in a :func:`normalize_routing_snapshot` route-health map."""
    if not health:
        return None
    if gemini_api_provider(candidate) is not None:  # never the health of the lanes that share its harness or family
        return health.get(candidate.name)
    return (
        health.get(candidate.name)
        or health.get(candidate.route)
        or health.get(candidate.concrete_model)
        or health.get(candidate.family)
        or next(
            (health[key] for key in sorted(candidate.health_keys) if key in health),
            None,
        )
    )


def _near_cap_credit(candidate: ReviewerCandidate, snapshot: Mapping[str, object] | None) -> dict[str, object] | None:
    """Credit receipt for a near-cap candidate from the snapshot's ``agents.<route>.credit`` (#9517).

    Only a full routing-budget snapshot carries the credit state its producer
    computed with :func:`credit_lane.lane_credit_state`; a flat health map has
    none. :func:`credit_lane.published_credit_relief` re-checks the published
    state against the complete lane record (snapshot staleness, probe
    freshness, age and stale flag; #9740 F6), the local policy, the clock and
    the current shared runtime rate-limit records.
    """
    agents = snapshot.get("agents") if isinstance(snapshot, Mapping) else None
    record = _route_record(candidate, snapshot, prefer_route=True) if isinstance(agents, Mapping) else None
    if not isinstance(record, Mapping):
        return None
    diagnostics = snapshot.get("diagnostics") if isinstance(snapshot, Mapping) else None
    snapshot_stale = isinstance(diagnostics, Mapping) and diagnostics.get("stale") is True
    return credit_lane.published_credit_relief(
        candidate.route,
        record.get("credit"),
        candidate.concrete_model,
        record=record,
        snapshot_stale=snapshot_stale,
    )


def _contributor_mode_off(invocation: str) -> bool:
    try:
        tokens = shlex.split(invocation)
    except ValueError:
        return False
    indices = [i for i, tok in enumerate(tokens) if tok == "--contributor-mode"]
    if len(indices) != 1:
        return False
    idx = indices[0]
    return idx + 1 < len(tokens) and tokens[idx + 1] == "off"


def _gemini_api_refusal(provider: str, inputs: ResolverInputs) -> str | None:
    """Why a review may not be offered on the Gemini API endpoint ``provider`` (#3162), as its dispatch would refuse.

    A private repository never goes to this route. The credit is read from the snapshot, whose reader sees every run;
    a finished review (``structural``) is not judged on what the credit is now.
    """
    from lu_machinery.dispatcher.agy_sandbox import private_repository
    from lu_machinery.dispatcher.providers.opencode import (
        GEMINI_DISPATCH_FLOOR_USD,
        GEMINI_ENDPOINTS,
        credit_floor_refusal,
    )

    if inputs.repository and private_repository(inputs.repository):
        return "the Gemini API route takes no private repository"
    if inputs.structural:
        return None
    rows = (inputs.routing_snapshot or {}).get("gemini_api_credit")
    row = rows.get(GEMINI_ENDPOINTS.get(provider)) if isinstance(rows, Mapping) else None
    return credit_floor_refusal(
        provider, row if isinstance(row, Mapping) else {}, GEMINI_DISPATCH_FLOOR_USD, mode="read-only",
    )


def _pool_spent(candidate: ReviewerCandidate, inputs: ResolverInputs) -> bool:
    """Whether ``candidate``'s AGY pool is used up now, or its plan holds it.

    Monitor's ``pools`` row is the one source for each account. An account that is only ahead of its even line is not
    spent: both subscriptions are used up before a review costs API credit (owner rule, #3584). An old snapshot and a
    week that has reset say nothing, not even about a plan's hold.
    """
    from lu_machinery.dispatcher import pool_pace

    snapshot = inputs.routing_snapshot
    pools = snapshot.get("pools") if isinstance(snapshot, Mapping) else None
    row = pools.get(_candidate_pool(candidate)) if isinstance(pools, Mapping) else None
    if snapshot is None or not isinstance(row, Mapping):
        return False
    now, diagnostics = datetime.now(UTC), snapshot.get("diagnostics")
    fresh, _ = credit_lane.snapshot_freshness(diagnostics if isinstance(diagnostics, Mapping) else None)
    reset = pool_pace._moment(row.get("weekly_resets_at"))
    if fresh != credit_lane.FRESH or not pool_pace.is_current(snapshot, now) or (reset is not None and reset <= now):
        return False
    if credit_lane.plan_closed({"pool_pace": row}):
        return True
    used = pool_pace._used(row)
    if row.get("status") == "unknown" or used is None:  # so Monitor also marks an old reading
        return False
    return used >= credit_lane.SUBSCRIPTION_NEAR_CAP_USED_PCT


def _agy_pools_spent(candidates: Iterable[ReviewerCandidate], inputs: ResolverInputs) -> bool:
    """Whether every AGY pool this review could draw is spent (#3162).

    A seat that names no account can run on each account this host is signed in to, whichever one the pace or the
    default would pick now. An account that is only rate-limited for the moment still counts with its reading.
    """
    from lu_machinery.agent_runtime.agy_accounts import AgyAccountRefused, agy_account_env, configured_agy_accounts
    from lu_machinery.review.role_resolution import invocation_agy_account

    pools: dict[str, ReviewerCandidate] = {}
    for candidate in candidates:
        if (candidate.route, candidate.family) != ("agy", "google") or (
            inputs.review_profile.strip().casefold() not in candidate.review_profiles
        ):
            continue
        named = "--agy-account" in candidate.invocation
        for label in (invocation_agy_account(candidate.invocation),) if named else configured_agy_accounts():
            with contextlib.suppress(AgyAccountRefused):
                agy_account_env(label, os.environ)
                pools[label] = candidate if named else replace(
                    candidate, invocation=f"{candidate.invocation} --agy-account {label}")
    return bool(pools) and all(_pool_spent(pool, inputs) for pool in pools.values())


def _hard_exclusion_reason(
    candidate: ReviewerCandidate, inputs: ResolverInputs, *, catalog: dict[str, Any] | None = None
) -> str | None:
    """Non-family exclusions: cost policy, domain carve-out, data-egress
    (fail-closed), missing required capability. Family/advisory handling is
    the caller's job — this only covers filters that apply regardless."""
    if candidate.always_excluded_reason:
        return candidate.always_excluded_reason
    account = inputs.claude_account
    if candidate.route == "claude" and not account.resolved:
        return f"claude account unresolved: {account.refusal}"
    from lu_machinery.agent_runtime.model_pause import (
        ModelPausedRefused,
        account_used_pct,
        policy_for_seat,
        refusal_reason,
        role_refusal_reason,
    )

    if restricted := role_refusal_reason(
        candidate_dispatch_model(candidate), {"review", inputs.requested_role or "review"},
        shadow=not inputs.formal_review,
    ):
        return restricted

    snapshot = inputs.routing_snapshot
    view = snapshot if isinstance(snapshot, Mapping) and isinstance(snapshot.get("agents"), Mapping) else None
    try:
        paused = refusal_reason(
            candidate_dispatch_model(candidate),
            policy=policy_for_seat(
                candidate.route,
                review=True,
                check_headroom=not inputs.structural,
                plan_metered=not (candidate.route == "claude" and account.api_key),
                codex_account=(
                    invocation_codex_account(candidate.invocation, resolve_default=True)
                    if candidate.route == "codex"
                    else None
                ),
                agy_account=(
                    invocation_agy_account(candidate.invocation, resolve_default=True)
                    if candidate.route == "agy"
                    else None
                ),
            ),
            used_pct=account_used_pct(account, view=view),
        )
    except ModelPausedRefused as exc:
        return str(exc)
    if paused:
        return paused
    # Custom ladders and pins cannot fabricate review authority for a
    # mechanical-only catalog model, even by supplying reviewer metadata.
    active_catalog = catalog if catalog is not None else _current_catalog()
    identity = resolve_catalog_model_id(candidate.concrete_model, active_catalog)
    if identity and "mechanical_only" in active_catalog["models"][identity]["roles"]:
        return "mechanical-only catalog seats never perform review or approval (#9996)"
    if (
        inputs.review_profile.strip().casefold() in {"code", "infra"}
        and is_security_sensitive_change(inputs.changed_paths, inputs.owned_paths)
        and "critical_review" not in candidate.model_roles
    ):
        return "security-sensitive target requires the catalog critical_review role"
    if inputs.formal_review:
        if not candidate.formal_review_eligible:
            return candidate.formal_review_exclusion_reason or (
                "formal-review transport is not eligible for a sealed cross-family gate"
            )
        if not candidate.endpoint or candidate.endpoint != candidate.route:
            return "sealed endpoint identity is missing or does not match the candidate route"
        if not candidate.participant or not candidate.sealed_executable:
            return "sealed ACP participant or review executable identity is missing"
        native_agy = candidate.route == "agy" and candidate.adapter_transport == "native_agy"
        native_muse = candidate.route == "muse" and candidate.adapter_transport == "native_muse"
        native_api = candidate.route == GEMINI_API_ROUTE and candidate.adapter_transport == "native_opencode"
        native_review = native_agy or native_muse or native_api
        if candidate.route == "agy" and not native_agy:
            return "native AGY review endpoint identity is required; ACP wrapper is not a formal review route"
        if native_agy:
            # #10073: AGY reviews in the dispatch worktree, without the
            # source-blind parent ACP wrapper. Other endpoints stay sealed.
            if (
                candidate.participant != "agy"
                or candidate.catalog_transport != "agy"
                or candidate.transport != "agy"
                or candidate.sealed_executable != _NATIVE_REVIEW_EXECUTABLE
            ):
                return "native AGY review endpoint identity is invalid"
        elif native_api:
            from lu_machinery.dispatcher.providers.opencode import GEMINI_ENDPOINTS

            if (
                candidate.participant != "opencode"
                or candidate.catalog_transport != "opencode"
                or candidate.transport != "opencode"
                or candidate.sealed_executable != _NATIVE_REVIEW_EXECUTABLE
                or candidate.family != "google"
                or gemini_api_provider(candidate) not in GEMINI_ENDPOINTS
            ):
                return "Gemini API review endpoint identity is invalid"
        elif native_muse:
            if (
                candidate.participant != "muse"
                or candidate.catalog_transport != "native_muse"
                or candidate.transport != "native_muse"
                or candidate.sealed_executable != _NATIVE_REVIEW_EXECUTABLE
            ):
                return "native Muse review endpoint identity is invalid"
            if not _contributor_mode_off(candidate.invocation):
                return "Muse review requires contributor mode off (operator order C-2401)"
        elif candidate.adapter_transport != "acp":
            return "formal-review candidate is not bound to the ACP adapter transport"
        if not native_review:
            if candidate.sealed_executable != _SEALED_REVIEW_EXECUTABLE:
                return "candidate is not bound to the sealed ACP executable"
            from lu_machinery.agent_runtime.adapters.acpx import (
                ACPX_PARTICIPANT_CATALOG_TRANSPORTS,
                ACPX_SUPPORTED_PARTICIPANTS,
            )

            if candidate.participant not in ACPX_SUPPORTED_PARTICIPANTS:
                return "candidate ACP participant is not enabled by the runner-owned adapter registry"
            if ACPX_PARTICIPANT_CATALOG_TRANSPORTS.get(candidate.participant) != candidate.catalog_transport:
                return "candidate catalog transport does not match its runner-owned ACP participant"
        if candidate.transport != candidate.catalog_transport:
            return "candidate transport does not match its ACPX catalog transport"
        if (
            not candidate.quota_bucket
            or not candidate.credential_bucket
            or candidate.quota_limit < 1
            or candidate.credential_limit < 1
            or candidate.capacity_weight <= 0
        ):
            return "formal-review capacity configuration is invalid"
    if (provider := gemini_api_provider(candidate)) is not None and (
        refusal := _gemini_api_refusal(provider, inputs)
    ):
        return refusal
    review_profile = inputs.review_profile.strip().casefold()
    if inputs.first_reviewer_family == candidate.family:
        return "sampled second review requires a family outside the first reviewer's family"
    if review_profile == "ukrainian" and (
        inputs.subject_seats
        or inputs.subject_families
        or is_security_sensitive_change(inputs.changed_paths, inputs.owned_paths)
    ):
        return "protected scope needs a code-profile review"
    if review_profile not in candidate.review_profiles:
        return (
            f"review profile exclusion: {candidate.name} supports "
            f"{sorted(candidate.review_profiles)}, got {inputs.review_profile!r}"
        )
    if inputs.domain in candidate.domain_excluded_from:
        return f"hard domain exclusion: {candidate.name} is excluded from {inputs.domain!r} review"
    if (
        candidate.requires_data_egress_policy is not None
        and inputs.data_egress_policy != candidate.requires_data_egress_policy
    ):
        return (
            f"data-egress policy fail-closed: {candidate.name} requires "
            f"data_egress_policy={candidate.requires_data_egress_policy!r}, "
            f"got {inputs.data_egress_policy!r} (requires --data-egress-policy {candidate.requires_data_egress_policy})"
        )
    missing = inputs.required_capabilities - candidate.capabilities
    if missing:
        return f"missing required capabilities: {sorted(missing)}"
    if inputs.isolation_required and "isolation" not in candidate.capabilities:
        return "isolation required but candidate does not support process isolation"
    if (codex_account_key(candidate) == "codex:b"
            and not _route_record(candidate, inputs.routing_snapshot, prefer_route=True)):
        return "Codex account b capacity is unavailable"
    return None


def _suitability_rank(
    candidate: ReviewerCandidate, inputs: ResolverInputs, *, catalog: Mapping[str, Any] | None = None
) -> int | None:
    """Return catalog-backed semantic suitability, or fail closed.

    This intentionally precedes quality and all resource pressure. It is not a
    probabilistic score and has no rotation term: a lower integer means a
    better profile/risk role match among candidates that passed hard gates.

    A requested role narrows the profile/risk-qualified set to the candidates
    holding it (all ranked equal); it never admits a candidate the profile/risk
    order excludes, so it cannot lower the critical-risk floor (#9488).
    """
    profile = inputs.review_profile.strip().casefold()
    risk = inputs.risk.strip().casefold()
    try:
        ordered_roles = _scheduler_policy(catalog)["profile_risk_role_order"][profile][risk]
    except (KeyError, TypeError):
        return None
    roles = candidate.suitability_roles or candidate.model_roles
    rank = next((rank for rank, role in enumerate(ordered_roles) if role in roles), None)
    requested_role = (inputs.requested_role or "").strip()
    if requested_role:
        return 0 if rank is not None and requested_role in candidate.model_roles else None
    return rank


def _retired_alias_target(candidate: ReviewerCandidate) -> str | None:
    """Return the permanent substitute for a retired CLI seat, or None.

    Checks the candidate's route (dispatch agent), quota_bucket, participant,
    and name against ``RETIRED_AGENT_ALIASES`` (currently ``glm``→``cursor``,
    ``gemini``→``agy``). Catalogued candidates remain pin-eligible; automatic
    selection must not pick a retired seat.
    """
    for token in (candidate.route, candidate.quota_bucket, candidate.participant, candidate.name):
        target = resolve_retired_agent_alias(token)
        if target is not None:
            return target
    return None


def _author_family_exclusion(candidate: ReviewerCandidate, family: str, health: str | None) -> CandidateResult | None:
    """Independence of ``candidate`` from one author ``family``: an exclusion, an advisory-only result, or None."""

    def result(status: CandidateStatus, reason: str) -> CandidateResult:
        return CandidateResult(
            name=candidate.name,
            concrete_model=candidate.concrete_model,
            family=candidate.family,
            route=candidate.route,
            transport=candidate.transport,
            invocation=candidate.invocation,
            quality_tier=candidate.quality_tier,
            requires_silence_timeout=candidate.requires_silence_timeout,
            status=status,
            reason=reason,
            health=health,
        )

    from lu_machinery.review.family_exclusions import family_exclusion

    exclusion = family_exclusion(
        family=candidate.family,
        route=candidate.route,
        transport=candidate.transport,
        author_family=family,
        advisory_only_for_author_families=candidate.advisory_only_for_author_families,
        union_family=CURSOR_AUTO_UNION_FAMILY,
        union_families=CURSOR_AUTO_UNION_FAMILIES,
    )
    return result(*exclusion) if exclusion else None


def _account_view(inputs: ResolverInputs) -> ResolverInputs:
    """``inputs`` with ``routing_snapshot`` read as ``inputs.claude_account`` (#10630).

    The claude lane of a routing-budget payload is the default account's meter;
    :func:`claude_account_lane.bind_snapshot` gives the named account's view
    (an unresolved account reads an unknown meter). The snapshot is bound
    before it is normalized, so no other account's meter is read (#10770); a
    malformed payload then raises ``ValueError``, as
    :func:`normalize_routing_snapshot` does.
    """
    snapshot = inputs.routing_snapshot
    if isinstance(snapshot, Mapping) and snapshot:
        snapshot = bind_snapshot(snapshot, account=inputs.claude_account)
    normalize_routing_snapshot(snapshot)
    return inputs if snapshot is inputs.routing_snapshot else replace(inputs, routing_snapshot=snapshot)


def _agy_account_usable(candidate: ReviewerCandidate) -> bool:
    """Whether this host can dispatch ``candidate`` on its named AGY account now.

    The checks dispatch runs before launch: the binding, private login and no ambient key
    (``agy_accounts.agy_account_env``), then that account's recent rate limits for the dispatched model
    (``usage.has_headroom``, which ``dispatcher.headroom.check_runtime`` reads). A Monitor row is built from the
    subscription probe and cannot show those limits, so without this the resolver could return an account pin the
    dispatcher then refuses. Dispatch still checks again at launch.
    """
    from lu_machinery.agent_runtime import usage
    from lu_machinery.agent_runtime.agy_accounts import AgyAccountRefused, agy_account_env
    from lu_machinery.review.role_resolution import invocation_agy_account

    label = invocation_agy_account(candidate.invocation, resolve_default=True)
    try:
        agy_account_env(label, os.environ)
    except AgyAccountRefused:
        return False
    return usage.has_headroom("agy", candidate_dispatch_model(candidate), agy_account=label)[0]


def evaluate_candidate(
    candidate: ReviewerCandidate,
    inputs: ResolverInputs,
    *,
    author_family: str | None = None,
    review_mode: str = "cross_family",
) -> CandidateResult:
    """Evaluate one candidate against ``inputs`` independent of ladder position.

    Exposed directly (not just via :func:`resolve_reviewer`) so domain and
    data-egress fail-closed behavior is testable per-candidate, including for
    candidates that are not in the default ladder (for example ``QWEN``).
    ``red_team`` relaxes authorship independence only; callers must first
    validate an explicit adversarial prompt bound to the completed review.
    The routing snapshot is read as ``inputs.claude_account`` (#10630).
    """
    return _evaluate_candidate(candidate, _account_view(inputs), author_family=author_family, review_mode=review_mode)


def _target_risk(inputs: ResolverInputs) -> str:
    """Apply the same repository and security floors to the ladder and direct pins."""
    risk = effective_review_risk(inputs.risk, inputs.changed_paths, inputs.owned_paths, profile=inputs.review_profile)
    if inputs.repository and risk.strip().casefold() in VALID_RISKS:
        from lu_machinery.orchestration.fleet_repos import repository_review_risk

        floor = repository_review_risk(inputs.repository)
        if floor:
            return max(floor, risk.strip().casefold(), key=("low", "medium", "high", "critical").index)
    return risk


def _evaluate_candidate(
    candidate: ReviewerCandidate,
    inputs: ResolverInputs,
    *,
    author_family: str | None,
    review_mode: str,
    catalog: dict[str, Any] | None = None,
    allow_mixed_pair: bool | None = None,
) -> CandidateResult:
    """:func:`evaluate_candidate` on inputs whose snapshot is already the account's view."""
    if review_mode not in {"cross_family", "red_team"}:
        raise ValueError("unsupported review mode")
    # Direct dispatch admission calls this without walking a ladder. The floor
    # must bind here too, before suitability or explicit-pin evaluation.
    inputs = replace(inputs, risk=_target_risk(inputs))
    family = (
        author_family if author_family is not None else resolve_author_family(inputs.author_model, inputs.author_family)
    )
    bound = bind_agy_review_account(candidate, inputs.routing_snapshot)
    if bound is not candidate and _agy_account_usable(bound):
        # An AGY seat (Gemini or Claude/GPT) runs on account b when b has more room and every gate passes it
        # on b's own reading; otherwise it is judged on account a as before.
        on_b = _evaluate_candidate(
            bound, inputs, author_family=author_family, review_mode=review_mode, catalog=catalog, allow_mixed_pair=allow_mixed_pair,
        )
        if on_b.status != "excluded":
            return on_b
    candidate = bind_codex_review_account(candidate, inputs.routing_snapshot)
    normalized_snapshot = normalize_routing_snapshot(inputs.routing_snapshot)
    codex_meter = codex_account_key(candidate)
    if codex_meter == "codex:b" or agy_account_key(candidate):
        record = _route_record(candidate, inputs.routing_snapshot, prefer_route=True)
        normalized_snapshot = normalize_routing_snapshot({"agents": {candidate.route: record}})
    health = _health_of(candidate, normalized_snapshot)
    if (not inputs.structural and bound is candidate and "--agy-account" in candidate.invocation
            and agy_account_key(candidate) and not _agy_account_usable(candidate)):
        # A catalog seat pinned to a bound AGY account passes the same host checks dispatch runs before launch
        # (#2356 AC-04): without them the resolver could return a pin dispatch refuses. A finished review is
        # structural and never re-judged on today's host.
        return CandidateResult(
            name=candidate.name,
            concrete_model=candidate.concrete_model,
            family=candidate.family,
            route=candidate.route,
            transport=candidate.transport,
            invocation=candidate.invocation,
            quality_tier=candidate.quality_tier,
            requires_silence_timeout=candidate.requires_silence_timeout,
            status="excluded",
            reason="AGY_ACCOUNT_UNUSABLE: this host cannot dispatch on the seat's AGY account now "
                   "(binding, login or recent rate limits)",
            health=health,
        )
    if review_mode == "red_team":
        refusal = red_team_seat_refusal(
            (candidate.concrete_model,),
            author_models=inputs.author_models,
            author_model=inputs.author_model,
            author_task_models=inputs.author_task_models,
            allow_same_model=same_model_lesson_red_team_allowed(inputs),
        )
        if refusal:
            return CandidateResult(
                name=candidate.name,
                concrete_model=candidate.concrete_model,
                family=candidate.family,
                route=candidate.route,
                transport=candidate.transport,
                invocation=candidate.invocation,
                quality_tier=candidate.quality_tier,
                requires_silence_timeout=candidate.requires_silence_timeout,
                status="excluded",
                reason=refusal,
                health=health,
            )
    snapshot = inputs.routing_snapshot
    record = _route_record(candidate, snapshot, prefer_route=True)
    diagnostics = snapshot.get("diagnostics") if isinstance(snapshot, Mapping) else None
    diagnostics = diagnostics if isinstance(diagnostics, Mapping) else None
    capacity = review_capacity(
        record, diagnostics, codex_subscription=codex_meter is not None, lane=candidate.route,
    )
    usage_status = credit_lane.pool_pace_status(record, str(record.get("status") or "").strip().lower())
    if health not in {"unhealthy", "degraded_telemetry"}:
        if candidate.route == "claude" and capacity.near_cap:
            health = "near_cap"
        elif usage_status in {"cool", "warm", "hot", "near_cap"}:
            observed_health = credit_lane.health_fact(record)[0]
            health = "healthy" if observed_health == credit_lane.HEALTHY else None

    # Catalog validation protects the installed ladders; this independent gate
    # also protects explicit pins and custom candidates before any quality prior.
    active_catalog = catalog if catalog is not None else _current_catalog()
    refusal = retired_model_refusal(candidate.concrete_model, active_catalog, review_context={
        "review_mode": review_mode, "review_profile": inputs.review_profile,
        "transport": candidate.transport, "author_model": inputs.author_model,
        "author_models": (*inputs.author_models, *inputs.author_task_models),
        "unknown_history": inputs.unknown_history, "app_bot_commits": inputs.app_bot_commits,
        "requested_role": inputs.requested_role,
    })
    if (active_catalog["models"].get(resolve_catalog_model_id(candidate.concrete_model, active_catalog), {}).get("red_team_only")
            and (not inputs.formal_review or inputs.language_lane or is_ukrainian_content_change(inputs))):
        refusal = "Temporary red-team exception excludes advisory and Ukrainian review"
    model_id = resolve_catalog_model_id(candidate.concrete_model, active_catalog)
    model_family = active_catalog["models"].get(model_id, {}).get("family")
    if candidate.family not in _VALID_CONCRETE_FAMILIES:
        refusal = "reviewer family unknown: a known concrete family is required"
    if candidate.family == "deepseek" or model_family == "deepseek" or candidate.route == "deepseek":
        refusal = "DeepSeek is excluded from review-of-record by core.md P2; review-of-record needs measured evidence"
    if refusal:
        return CandidateResult(
            name=candidate.name,
            concrete_model=candidate.concrete_model,
            family=candidate.family,
            route=candidate.route,
            transport=candidate.transport,
            invocation=candidate.invocation,
            quality_tier=candidate.quality_tier,
            requires_silence_timeout=candidate.requires_silence_timeout,
            status="excluded",
            reason=refusal,
            health=health,
            capacity=capacity,
        )

    if is_ukrainian_content_change(inputs) and candidate.family not in _UKRAINIAN_CONTENT_FAMILIES:
        return CandidateResult(
            name=candidate.name,
            concrete_model=candidate.concrete_model,
            family=candidate.family,
            route=candidate.route,
            transport=candidate.transport,
            invocation=candidate.invocation,
            quality_tier=candidate.quality_tier,
            requires_silence_timeout=candidate.requires_silence_timeout,
            status="excluded",
            reason="Ukrainian-content language-lanes exclusion: reviewer model family must be Claude, GPT or Gemini",
            health=health,
            capacity=capacity,
        )
    if inputs.subject_seats or inputs.subject_families:
        subject_reason = subject_exclusion_reason(
            candidate,
            seats=inputs.subject_seats,
            families=inputs.subject_families,
            evidence=inputs.subject_evidence,
        )
        if subject_reason:
            return CandidateResult(
                name=candidate.name,
                concrete_model=candidate.concrete_model,
                family=candidate.family,
                route=candidate.route,
                transport=candidate.transport,
                invocation=candidate.invocation,
                quality_tier=candidate.quality_tier,
                requires_silence_timeout=candidate.requires_silence_timeout,
                status="excluded",
                reason=subject_reason,
                health=health,
                capacity=capacity,
            )
    if candidate.family in inputs.safety_refused_families:
        return CandidateResult(
            name=candidate.name,
            concrete_model=candidate.concrete_model,
            family=candidate.family,
            route=candidate.route,
            transport=candidate.transport,
            invocation=candidate.invocation,
            quality_tier=candidate.quality_tier,
            requires_silence_timeout=candidate.requires_silence_timeout,
            status="excluded",
            reason=(
                f"provider safety filter refused this pull request ({candidate.family}) "
                "— will not retry the same family"
            ),
            health=health,
            capacity=capacity,
        )

    # #10073 / NEON-SOLTIER-1120 / #3162: Gemini review runs only through native AGY or the Gemini API route.
    # Pins, custom ladders, advisory evaluation and forged roles cannot bypass the transport boundary.
    if (model_family == "google" and (candidate.route, candidate.transport) not in GEMINI_REVIEW_TRANSPORTS) or (
        candidate.route == "agy" and model_family != "anthropic" and candidate.transport != "agy"
    ):
        return CandidateResult(
            name=candidate.name,
            concrete_model=candidate.concrete_model,
            family=candidate.family,
            route=candidate.route,
            transport=candidate.transport,
            invocation=candidate.invocation,
            quality_tier=candidate.quality_tier,
            requires_silence_timeout=candidate.requires_silence_timeout,
            status="excluded",
            reason=GEMINI_ROUTE_REFUSAL,
            health=health,
            capacity=capacity,
        )

    retired_target = _retired_alias_target(candidate)
    if retired_target is not None and inputs.pinned_candidate != candidate.name:
        return CandidateResult(
            name=candidate.name,
            concrete_model=candidate.concrete_model,
            family=candidate.family,
            route=candidate.route,
            transport=candidate.transport,
            invocation=candidate.invocation,
            quality_tier=candidate.quality_tier,
            requires_silence_timeout=candidate.requires_silence_timeout,
            status="excluded",
            reason=f"retired→{retired_target}",
            health=health,
            capacity=capacity,
        )

    authors = complete_author_families(inputs, family)
    if authors is None:
        return CandidateResult(
            name=candidate.name,
            concrete_model=candidate.concrete_model,
            family=candidate.family,
            route=candidate.route,
            transport=candidate.transport,
            invocation=candidate.invocation,
            quality_tier=candidate.quality_tier,
            requires_silence_timeout=candidate.requires_silence_timeout,
            status="excluded",
            reason=(
                "complete author family set holds an unresolved family or omits committed attribution "
                "— independence cannot be proven"
            ),
            health=health,
            capacity=capacity,
        )
    # Not family independence: no review mode waives it (C-10093).
    if catalog_refusal := catalog_author_exclusion(candidate, inputs, authors):
        return CandidateResult(
            name=candidate.name,
            concrete_model=candidate.concrete_model,
            family=candidate.family,
            route=candidate.route,
            transport=candidate.transport,
            invocation=candidate.invocation,
            quality_tier=candidate.quality_tier,
            requires_silence_timeout=candidate.requires_silence_timeout,
            status="excluded",
            reason=catalog_refusal,
            health=health,
            capacity=capacity,
        )
    use_pair = (
        review_mode == "cross_family"
        and (mixed_family_review(inputs, catalog=active_catalog) if allow_mixed_pair is None else allow_mixed_pair)
    )
    if use_pair:
        shared = False
        try:
            shared = has_shared_author_commit(inputs.author_commits)
            refusal = (
                "mixed-family review requires seats from two author families"
                if not shared and candidate.family not in authors
                else None
            )
        except ValueError as exc:
            refusal = str(exc)
        if refusal:
            return CandidateResult(
                name=candidate.name, concrete_model=candidate.concrete_model, family=candidate.family,
                route=candidate.route, transport=candidate.transport, invocation=candidate.invocation,
                quality_tier=candidate.quality_tier, requires_silence_timeout=candidate.requires_silence_timeout,
                status="excluded", reason=refusal,
                health=health, capacity=capacity,
            )
        # Independence applies to the other family's commits; all paths still set the risk floor.
        if not shared:
            authors = authors - {candidate.family}
    advisory: CandidateResult | None = None
    for author in sorted(authors):
        # Only the recorder's prompt-bound red-team path opts into this.
        # Qualification, risk, subject exclusions and runtime identity still bind.
        if review_mode == "red_team" and candidate.family not in {*UNRESOLVED_AUTHOR_FAMILIES, "unknown"}:
            continue
        result = _author_family_exclusion(candidate, author, health)
        if result is not None and result.status == "excluded":
            return replace(result, capacity=capacity)
        advisory = advisory or result
    if advisory is not None:
        return replace(advisory, capacity=capacity)

    reason = _hard_exclusion_reason(candidate, inputs, catalog=active_catalog)
    if not reason and inputs.formal_review:
        # Operator decision 2026-10-02 (#9538): the catalog names the only
        # models that perform a formal review at this risk, on any transport.
        reason = risk_reviewer_refusal(candidate.concrete_model, inputs.risk, active_catalog)
    if reason:
        return CandidateResult(
            name=candidate.name,
            concrete_model=candidate.concrete_model,
            family=candidate.family,
            route=candidate.route,
            transport=candidate.transport,
            invocation=candidate.invocation,
            quality_tier=candidate.quality_tier,
            requires_silence_timeout=candidate.requires_silence_timeout,
            status="excluded",
            reason=reason,
            health=health,
            capacity=capacity,
        )
    operational_refusal = circuit_exclusion_reason(candidate, inputs.routing_snapshot)
    if inputs.formal_review:
        review_health = record.get("health")
        # A bound AGY account's record is its own Gemini pool row, which carries that account's streak (#2356 AC-04).
        if (candidate.route == "agy" and candidate.adapter_transport == "native_agy" and candidate.family == "google"
                and not agy_account_key(candidate)):
            # The Gemini pool's formal streak belongs to the published Gemini
            # row. The route record may instead select the shared AGY row.
            agents = snapshot.get("agents") if isinstance(snapshot, Mapping) else None
            gemini = agents.get("gemini") if isinstance(agents, Mapping) else None
            review_health = gemini.get("health") if isinstance(gemini, Mapping) else None
        if isinstance(review_health, Mapping) and review_health.get("formal_review_healthy") is False:
            operational_refusal = "formal_review_failure_streak"
    if operational_refusal:
        return CandidateResult(
            name=candidate.name,
            concrete_model=candidate.concrete_model,
            family=candidate.family,
            route=candidate.route,
            transport=candidate.transport,
            invocation=candidate.invocation,
            quality_tier=candidate.quality_tier,
            requires_silence_timeout=candidate.requires_silence_timeout,
            status="excluded",
            reason=operational_refusal,
            health=health,
            capacity=capacity,
        )
    if health == "degraded_telemetry":
        return CandidateResult(
            name=candidate.name,
            concrete_model=candidate.concrete_model,
            family=candidate.family,
            route=candidate.route,
            transport=candidate.transport,
            invocation=candidate.invocation,
            quality_tier=candidate.quality_tier,
            requires_silence_timeout=candidate.requires_silence_timeout,
            status="excluded",
            reason=f"degraded_telemetry: seat snapshot for {candidate.name!r} is self-contradictory (healthy=true, status=unavailable)",
            health=health,
            capacity=capacity,
        )
    claude_reserve = candidate.route == "claude" and health == "near_cap"
    exhausted = capacity.hard_reason == ALLOWANCE_EXHAUSTED
    credit: dict[str, object] | None = None
    if codex_meter and capacity.allowance_exhausted and health != "unhealthy":
        credit = credit_lane.codex_credit_relief(codex_meter, record, diagnostics, model=candidate.concrete_model)
        if credit is not None:
            capacity = replace(capacity, hard_reason=None)
    if health == "unhealthy" or (capacity.hard_reason and not (claude_reserve and exhausted)):
        return CandidateResult(
            name=candidate.name,
            concrete_model=candidate.concrete_model,
            family=candidate.family,
            route=candidate.route,
            transport=candidate.transport,
            invocation=candidate.invocation,
            quality_tier=candidate.quality_tier,
            requires_silence_timeout=candidate.requires_silence_timeout,
            status="excluded",
            reason=capacity.hard_reason or "lane health is unhealthy — route is operationally unavailable",
            health=health,
            capacity=capacity,
        )
    if claude_reserve and (exhausted or inputs.pinned_candidate != candidate.name):
        # A near-cap lane with a usable credit balance stays eligible for an
        # allowlisted model only (#9517); every other credit state keeps the cap.
        credit = _near_cap_credit(candidate, inputs.routing_snapshot)
        reason = capacity.hard_reason or "quota bucket is near cap — automatic assignments are prohibited"
        if credit is not None and credit["state"] != credit_lane.CREDIT_BALANCE_PRESENT:
            reason += f" ({credit['state']}: {credit['reason']})"
        elif credit is not None and not credit["model_allowed"]:
            reason += (
                f" (credit balance present, but {candidate.concrete_model} is outside the credit-period "
                f"allowlist [{', '.join(credit['allowed_models'])}])"
            )
        if credit is None or credit["state"] != credit_lane.CREDIT_BALANCE_PRESENT or not credit["model_allowed"]:
            return CandidateResult(
                name=candidate.name,
                concrete_model=candidate.concrete_model,
                family=candidate.family,
                route=candidate.route,
                transport=candidate.transport,
                invocation=candidate.invocation,
                quality_tier=candidate.quality_tier,
                requires_silence_timeout=candidate.requires_silence_timeout,
                status="excluded",
                reason=reason,
                health=health,
                capacity=capacity,
                credit=credit,
            )
        if exhausted:
            capacity = replace(capacity, hard_reason=None)

    suitability_rank = _suitability_rank(candidate, inputs, catalog=active_catalog)
    if suitability_rank is None:
        requested_role = (inputs.requested_role or "").strip()
        requested = (
            requested_role
            if requested_role and requested_role not in candidate.model_roles
            else f"{inputs.review_profile}/{inputs.risk} catalog suitability"
        )
        return CandidateResult(
            name=candidate.name,
            concrete_model=candidate.concrete_model,
            family=candidate.family,
            route=candidate.route,
            transport=candidate.transport,
            invocation=candidate.invocation,
            quality_tier=candidate.quality_tier,
            requires_silence_timeout=candidate.requires_silence_timeout,
            status="excluded",
            reason=f"missing required review role suitability: {requested}",
            health=health,
            capacity=capacity,
            credit=credit,
        )

    return CandidateResult(
        name=candidate.name,
        concrete_model=candidate.concrete_model,
        family=candidate.family,
        route=candidate.route,
        transport=candidate.transport,
        invocation=candidate.invocation,
        quality_tier=candidate.quality_tier,
        requires_silence_timeout=candidate.requires_silence_timeout,
        status="eligible",
        reason=None,
        health=health,
        capacity=capacity,
        suitability_rank=suitability_rank,
        credit=credit,
    )


def _has_observed_allowance(capacity: ReviewCapacity | None) -> bool:
    """A fresh allowance reading above the near-cap reserve; unknown or stale is not allowance."""
    return (
        capacity is not None
        and capacity.remaining_pct is not None
        and capacity.freshness == credit_lane.FRESH
        and not capacity.near_cap
    )


def _preferred_candidates(ladder: Iterable[Iterable[ReviewerCandidate]]) -> frozenset[str]:
    """Candidates an unexpired operator preference names (``model_pause``). It orders, it never admits."""
    from lu_machinery.agent_runtime.model_pause import ModelPausedRefused, active_pause, load_policy

    try:
        policy = load_policy()
    except ModelPausedRefused:  # every candidate is refused for the same reason
        return frozenset()
    now = datetime.now(UTC)
    return frozenset(
        candidate.name for rung in ladder for candidate in rung
        if active_pause(candidate_dispatch_model(candidate), policy, now, kind="prefers")
    )


def _preferred_note(seats: Iterable[CandidateResult], preferred: frozenset[str]) -> str | None:
    names = ", ".join(seat.name for seat in seats if seat.name in preferred)
    return f"MODEL_PREFERRED: {names} is preferred by operator policy" if names else None


def _billing_note(seats: Iterable[CandidateResult]) -> str | None:
    """Name the account that pays for each chosen seat on the Gemini API credit (#3162)."""
    why = "every AGY pool this review could draw is used up or held by its plan"
    notes = [
        f"selected {seat.name}: {why}, so it bills the Gemini API credit of {provider} (#3162)"
        for seat in seats if (provider := gemini_api_provider(seat)) is not None
    ]
    return "; ".join(notes) or None


def _best_eligible(
    eligible_by_fit_and_tier: dict[
        tuple[bool, int, bool, int, int, bool], list[tuple[ReviewerCandidate, CandidateResult, int]]
    ],
    *,
    exclude_families: frozenset[str] = frozenset(),
    preferred: frozenset[str] = frozenset(),
) -> tuple[ReviewerCandidate, CandidateResult, int] | None:
    """Pick the best eligible entry: primary before last resort, prioritized seat before
    standard tier, then suitability and tier, plan-backed before credit-backed, deterministic
    selection_score inside it. ``exclude_families`` lets the dual-family quorum path pick
    a second seat outside the first seat's family without relaxing the fit-before-pressure
    ordering. An eligible same-model primary transport precedes its declared fallback, and a
    same-model Codex account with observed allowance precedes one without (account b first)."""
    filtered = {
        fit_key: kept
        for fit_key, entries in eligible_by_fit_and_tier.items()
        if (kept := [item for item in entries if item[0].family not in exclude_families])
    }
    # A same-model transport fallback cannot compete with its eligible primary
    # on resource scores or head hashes. Other candidates keep their exact order.
    primary_names = {candidate.name for entries in filtered.values() for candidate, _, _ in entries}
    filtered = {
        fit_key: kept
        for fit_key, entries in filtered.items()
        if (kept := [item for item in entries if item[0].transport_fallback_for not in primary_names])
    }
    # Same-model Codex accounts: credit-backed account a (prepaid credits) outranks
    # account b to pace b's plan window (#2552); otherwise an account with observed
    # plan allowance outranks one without, and account b drains first among those.
    credit_codex_a = {
        candidate.concrete_model
        for entries in filtered.values() for candidate, result, _ in entries
        if codex_account_key(candidate) == "codex:a" and result.credit is not None
    }
    funded = {
        (candidate.concrete_model, codex_account_key(candidate))
        for entries in filtered.values() for candidate, result, _ in entries
        if codex_account_key(candidate) and _has_observed_allowance(result.capacity)
    }
    funded_models = {model for model, _ in funded}

    def yields(candidate: ReviewerCandidate, result: CandidateResult) -> bool:
        account = codex_account_key(candidate)
        if not account:
            return False
        if account == "codex:b" and candidate.concrete_model in credit_codex_a:
            return True
        if account == "codex:a" and candidate.concrete_model in credit_codex_a:
            return False
        if account == "codex:a" and (candidate.concrete_model, "codex:b") in funded:
            return True
        return candidate.concrete_model in funded_models and not _has_observed_allowance(result.capacity)

    filtered = {
        key: kept for key, entries in filtered.items()
        if (kept := [item for item in entries if not yields(item[0], item[1])])
    }
    if not filtered:
        return None
    best_fit_and_tier = min(filtered)
    # An operator preference orders candidates of this one fit and tier; it never crosses into another.
    return min(
        filtered[best_fit_and_tier], key=lambda item: (item[0].name not in preferred, item[1].selection_score or ())
    )


def resolve_reviewer(
    inputs: ResolverInputs,
    ladder: tuple[tuple[ReviewerCandidate, ...], ...] | None = None,
    *,
    runtime_state: Mapping[str, object] | None = None,
    excluded_quota_buckets: frozenset[str] = frozenset(),
    review_mode: str = "cross_family",
    recent_review_counts: Mapping[str, int] | None = None,
) -> ReviewerResolution:
    """Apply hard policy then balance the best eligible quality tier.

    Advisory-only candidates
    (e.g. ``openai_frontier`` for an OpenAI-family author) are always
    surfaced separately, regardless of which rung is selected.

    Fails closed — no candidate walked, ``selected`` stays ``None`` — when
    the author's model family cannot be resolved to a concrete family (an
    unrecognized identity, a bare ambiguous-model harness with no
    disambiguation, or a conflicting override). See
    :func:`resolve_author_family`.

    Cursor Auto authors use the Cursor family and a single cross-family
    reviewer outside Cursor. Quorum logic remains supported as fallback for
    generic unattested harnesses.
    """
    if review_mode not in {"cross_family", "red_team"}:
        raise ValueError("unsupported review mode")
    catalog = _current_catalog()
    candidates_view = dict(REVIEW_CANDIDATES)
    policy_version = _scheduler_policy_version(catalog)
    reviewed_on = catalog["reviewed_on"]
    quality_tiers = catalog["quality_tiers"]
    review_counts = _normalize_recent_review_counts(
        recent_review_counts
        if recent_review_counts is not None
        else ({} if inputs.structural else read_recent_review_counts()),
        catalog=catalog,
        candidates=candidates_view,
    )
    resolution_type = RedTeamResolution if review_mode == "red_team" else ReviewerResolution
    if review_mode == "red_team":
        # Its outside-family probes retain whole-branch exclusions, without the new pair partition.
        inputs = replace(inputs, author_commits=())
    if runtime_state is not None:
        # The state owner injects a transaction-consistent snapshot. This
        # module never reads a database or service to fill it in.
        inputs = replace(inputs, routing_snapshot=runtime_state)
    inputs = replace(inputs, risk=_target_risk(inputs))
    risk = (inputs.risk or "").strip().lower()
    review_profile = (inputs.review_profile or "").strip().casefold()
    ukrainian_red_team = review_profile == "ukrainian" and review_mode == "red_team"
    first_family = inputs.first_reviewer_family
    invalid_first_family = first_family is not None and (
        review_profile != "ukrainian"
        or not isinstance(first_family, str)
        or first_family not in UKRAINIAN_SEAT_FAMILIES
    )
    if review_profile not in REVIEW_SELECTION_PROFILES or ukrainian_red_team or invalid_first_family:
        return resolution_type(
            selected=None,
            advisory=(),
            trace=(),
            substitution_note=None,
            policy_version=policy_version,
            catalog_reviewed_on=reviewed_on,
            resolved_risk=risk,
            fail_closed_reason=(
                "A first reviewer family requires the Ukrainian profile and an eligible family"
                if invalid_first_family else
                "Ukrainian review requires cross-family review mode"
                if ukrainian_red_team else
                f"unsupported local-code-review profile {inputs.review_profile!r}; "
                f"expected one of {sorted(REVIEW_SELECTION_PROFILES)}. Learner-content semantic "
                "review belongs to track-completion via post-build-review; seats come from "
                "agents_extensions/shared/skills/review-loop/references/ukrainian.md, § Seats."
            ),
        )
    inputs = replace(inputs, review_profile=review_profile)
    if ladder is None and risk not in VALID_RISKS:
        return resolution_type(
            selected=None,
            advisory=(),
            trace=(),
            substitution_note=None,
            policy_version=policy_version,
            catalog_reviewed_on=reviewed_on,
            resolved_risk=risk,
            fail_closed_reason=(f"unsupported review risk {inputs.risk!r}; expected one of {sorted(VALID_RISKS)}"),
        )
    active_ladder = ladder if ladder is not None else REVIEW_LADDERS[risk]
    if ladder is None and review_mode == "red_team":
        # Temporary seats never enter the ordinary cross-family ladders.
        extra = tuple(candidate for candidate in candidates_view.values()
                      if catalog["models"][candidate.concrete_model].get("red_team_only"))
        if extra:
            active_ladder = (*active_ladder, extra)
    # Only the automatic choice below may add a seat that bills the Gemini API credit: no caller names one (#3162).
    active_ladder = tuple(
        tuple(candidate for candidate in rung if gemini_api_provider(candidate) is None) for rung in active_ladder)
    if inputs.pinned_candidate:
        pinned_definition = candidates_view.get(inputs.pinned_candidate)
        if pinned_definition is None:
            return resolution_type(
                selected=None,
                advisory=(),
                trace=(),
                substitution_note=None,
                policy_version=policy_version,
                catalog_reviewed_on=reviewed_on,
                resolved_risk=risk,
                fail_closed_reason=f"unknown explicit reviewer pin {inputs.pinned_candidate!r}",
            )
        if gemini_api_provider(pinned_definition) is not None:
            return resolution_type(
                selected=None,
                advisory=(),
                trace=(),
                substitution_note=None,
                policy_version=policy_version,
                catalog_reviewed_on=reviewed_on,
                resolved_risk=risk,
                fail_closed_reason=f"reviewer pin {inputs.pinned_candidate!r} bills the Gemini API credit, which only the "
                "automatic choice may offer (#3162)",
            )
        if all(candidate.name != pinned_definition.name for rung in active_ladder for candidate in rung):
            # Ladders express automatic preference, not an allowlist.  An
            # operator-requested canonical pin may name another catalogued
            # candidate, but it still goes through every hard eligibility,
            # suitability, isolation, capability, family, health, and circuit
            # gate below before it can be selected.
            active_ladder = (*active_ladder, (pinned_definition,))
    try:
        # #10630: every reading below judges the claude lane as ``inputs.claude_account``.
        inputs = _account_view(inputs)
    except ValueError as exc:
        return resolution_type(
            selected=None,
            advisory=(),
            trace=(),
            substitution_note=None,
            policy_version=policy_version,
            catalog_reviewed_on=reviewed_on,
            resolved_risk=risk,
            fail_closed_reason=f"invalid routing snapshot: {exc}",
        )

    if inputs.owned_paths or inputs.subject_seats or inputs.subject_families:
        prepared = prepare_subject_exclusion(
            subject_seats=inputs.subject_seats,
            subject_families=inputs.subject_families,
            owned_paths=inputs.owned_paths,
            repository=inputs.repository,
        )
        if prepared.fail_closed_reason:
            return resolution_type(
                selected=None,
                advisory=(),
                trace=(),
                substitution_note=None,
                policy_version=policy_version,
                catalog_reviewed_on=reviewed_on,
                resolved_risk=risk,
                fail_closed_reason=prepared.fail_closed_reason,
            )
        inputs = replace(
            inputs,
            subject_seats=prepared.seats,
            subject_families=prepared.families,
            subject_evidence=prepared.evidence,
        )

    author_family = resolve_author_family(inputs.author_model, inputs.author_family)
    complete_authors = complete_author_families(inputs, author_family)
    if first_family is not None and (complete_authors is None or first_family in complete_authors):
        return resolution_type(
            selected=None, advisory=(), trace=(), substitution_note=None,
            policy_version=policy_version,
            catalog_reviewed_on=reviewed_on,
            resolved_risk=risk,
            fail_closed_reason="The first Ukrainian reviewer must be outside the author families",
        )
    if complete_authors is None:
        return resolution_type(
            selected=None,
            advisory=(),
            trace=(),
            substitution_note=None,
            policy_version=policy_version,
            catalog_reviewed_on=reviewed_on,
            resolved_risk=risk,
            fail_closed_reason=(
                f"complete author family set {sorted(inputs.author_families)} (author_model="
                f"{inputs.author_model!r}) holds an unresolved family or omits committed attribution "
                "— independence cannot be proven"
            ),
        )
    # A complete author set is already concrete; the single-author fallbacks below do not apply.
    quorum_required = author_family == UNATTESTED_AUTHOR_FAMILY and not inputs.author_families
    pair_candidate = review_mode == "cross_family" and _is_mixed_pair_candidate(inputs)
    mixed_pair = pair_candidate and mixed_family_review(
        inputs,
        candidates=(c for rung in active_ladder for c in rung) if ladder is not None else None,
        catalog=catalog,
    )
    shared = False
    if pair_candidate:
        try:
            if mixed_pair:
                shared = has_shared_author_commit(inputs.author_commits)
            else:
                attributed = [(sha, fam) for sha, fam in inputs.author_commits if fam != VERIFIED_APP_BOT]
                if any(not is_commit_id(sha) for sha, _fam in attributed):
                    raise ValueError("mixed-family review requires complete commit scopes for both families")
                shared = len({sha for sha, _fam in attributed}) != len(set(attributed))
        except ValueError as exc:
            return resolution_type(
                selected=None, advisory=(), trace=(), substitution_note=None,
                policy_version=policy_version,
                catalog_reviewed_on=reviewed_on, resolved_risk=risk,
                fail_closed_reason=str(exc),
            )
    mixed_pair = mixed_pair and not shared
    if (quorum_required or mixed_pair) and inputs.pinned_candidate:
        return resolution_type(
            selected=None,
            advisory=(),
            trace=(),
            substitution_note=None,
            policy_version=policy_version,
            catalog_reviewed_on=reviewed_on,
            resolved_risk=risk,
            fail_closed_reason=(
                "explicit reviewer pin cannot satisfy the dual-family quorum required "
                + ("for this mixed-family target" if mixed_pair else "for an unattested-harness author")
                + " — two distinct-family seats must be resolved"
            ),
        )
    if author_family in UNRESOLVED_AUTHOR_FAMILIES and not quorum_required and not inputs.author_families:
        reason = {
            UNKNOWN_AUTHOR_FAMILY: (
                f"author identity unknown — cannot resolve a model family from author_model={inputs.author_model!r}"
            ),
            AMBIGUOUS_AUTHOR_FAMILY: (
                f"author harness is multi-model and ambiguous (author_model={inputs.author_model!r}) — "
                f"supply a concrete author model (e.g. 'cursor:{catalog['formal_cf_defaults']['claude']['model_id']}') "
                "or a validated author_family override"
            ),
            CONFLICTING_AUTHOR_FAMILY: (
                f"author identity conflict — the model embedded in author_model={inputs.author_model!r} "
                f"disagrees with the declared author_family={inputs.author_family!r} override"
            ),
        }[author_family]
        return resolution_type(
            selected=None,
            advisory=(),
            trace=(),
            substitution_note=None,
            policy_version=policy_version,
            catalog_reviewed_on=reviewed_on,
            resolved_risk=risk,
            fail_closed_reason=reason,
        )

    if inputs.pinned_candidate and not (inputs.pressure_override_reason or "").strip():
        return resolution_type(
            selected=None,
            advisory=(),
            trace=(),
            substitution_note=None,
            policy_version=policy_version,
            catalog_reviewed_on=reviewed_on,
            resolved_risk=risk,
            fail_closed_reason="explicit reviewer pin requires a non-empty pressure_override_reason",
        )

    trace: list[CandidateResult] = []
    advisory: list[CandidateResult] = []
    selected: CandidateResult | None = None
    selected_rung_index: int | None = None
    # Dispatch supplies the existing budget guard's per-model decisions.
    # They only remove candidates; hard eligibility and ranking remain here.
    # Recheck legacy usage exclusions on every call. Operational exclusions
    # remain binding even when their evidence exists only in this map.
    capacity_exclusions = {}
    for name, supplied_cause in (inputs.routing_snapshot or {}).get("review_capacity_exclusions", {}).items():
        candidate = candidates_view.get(name)
        if candidate is None:
            continue
        blocked, cause = review_capacity_action(
            candidate.route,
            _route_record(candidate, inputs.routing_snapshot, prefer_route=True),
            (inputs.routing_snapshot or {}).get("diagnostics"),
            candidate.concrete_model,
            codex_meter=codex_account_key(candidate),
        )
        if blocked:
            capacity_exclusions[name] = cause
        elif supplied_cause not in {"weekly deficit", "codexbar will_last_to_reset=False (deficit)"} and not str(
            supplied_cause
        ).startswith("near_cap ("):
            capacity_exclusions[name] = supplied_cause or "operational capacity unavailable"
    pace_retention_available = False
    eligible_quota_buckets: set[str] = set()
    # Last-resort candidates follow every eligible primary, after hard gates.
    # A ladder orders fallbacks, not traffic. Candidates in separate YAML
    # rungs with the same semantic suitability and catalog tier form one
    # balancing set, so insertion order cannot pin traffic or promote an idle
    # weaker model over a better task fit.
    # A credit-backed near-cap seat (#9517) ranks after every plan-backed seat
    # of equal standing (same last-resort flag, suitability and tier).
    eligible_by_fit_and_tier: dict[
        tuple[bool, int, bool, int, int, bool], list[tuple[ReviewerCandidate, CandidateResult, int]]
    ] = {}
    tier_for_candidate = {
        name: quality_tiers[candidate.quality_tier] for name, candidate in candidates_view.items()
    }

    # The automatic choice alone offers the Gemini API credit, and only here, before a review starts (#3162). A caller
    # with its own ladder keeps it: such a caller may name only seat and model, never the account that pays.
    if ladder is None and not inputs.pinned_candidate and _agy_pools_spent(
        [candidate for rung in active_ladder for candidate in rung], inputs,
    ):
        active_ladder = (*active_ladder, tuple(
            candidate for candidate in candidates_view.values() if gemini_api_provider(candidate) is not None
        ))
    for rung_index, rung in enumerate(active_ladder):
        for candidate_index, candidate in enumerate(rung):
            result = _evaluate_candidate(
                candidate, inputs, author_family=author_family, review_mode=review_mode, catalog=catalog, allow_mixed_pair=mixed_pair,
            )
            capacity_reason = capacity_exclusions.get(candidate.name)
            if candidate.route == "codex" and result.credit and capacity_reason in ALLOWANCE_EXHAUSTION_REASONS:
                capacity_reason = None
            if result.status == "eligible":
                eligible_quota_buckets.add(candidate.quota_bucket)
            if result.status == "eligible" and candidate.quota_bucket in excluded_quota_buckets:
                # Preserve the existing sole-reviewer pace-only retention
                # contract. Admission can recheck all hard gates without
                # dispatch capacity exclusions only for the sole eligible lane.
                agents = (inputs.routing_snapshot or {}).get("agents", {})
                diagnostics = (inputs.routing_snapshot or {}).get("diagnostics")
                capacity = (
                    result.capacity if candidate.route == "codex"
                    else review_capacity(agents.get(candidate.route, {}), diagnostics, lane=candidate.route)
                )
                pace_retention_available |= (
                    capacity is not None
                    and (candidate.route != "claude" or not capacity.near_cap)
                    and not capacity.hard_reason
                    and not capacity_reason
                )
            if result.status == "eligible" and capacity_reason:
                result = replace(result, status="excluded", reason=f"dispatch capacity: {capacity_reason}")
            if result.status == "eligible" and candidate.quota_bucket in excluded_quota_buckets:
                result = replace(
                    result,
                    status="excluded",
                    reason=(f"quota bucket {candidate.quota_bucket!r} is already reserved by an active formal review"),
                )
            if result.status == "eligible":
                result = replace(
                    result,
                    selection_score=(
                        review_counts.get(candidate.concrete_model, 0),
                        rung_index,
                        candidate_index,
                    ),
                )
            trace.append(result)
            if result.status == "advisory_only":
                advisory.append(result)
            elif result.status == "eligible":
                if (
                    candidate.seat_priority < 10
                    and inputs.pinned_candidate is None
                    and (result.health != "healthy" or result.capacity.near_cap)
                ):
                    continue
                prioritized = (
                    candidate.seat_priority < 10
                    and inputs.risk in {"low", "medium"}
                    and result.health == "healthy"
                    and not result.capacity.near_cap
                )
                fit_key = (
                    candidate.last_resort,
                    0 if prioritized else (1 if tier_for_candidate[candidate.name] <= 2 else 2),
                    not candidate.required_profile_author_families,
                    result.suitability_rank or 0,
                    tier_for_candidate[candidate.name],
                    result.credit is not None and codex_account_key(candidate) != "codex:a",
                )
                eligible_by_fit_and_tier.setdefault(fit_key, []).append((candidate, result, rung_index))

    if not inputs.pinned_candidate and any(
        gemini_api_provider(candidate) is not None
        for entries in eligible_by_fit_and_tier.values() for candidate, _, _ in entries
    ):  # a spent AGY seat that is still eligible yields to the same model on the API credit
        spent = {row.name for row in trace if (row.route, row.family) == ("agy", "google") and row.status == "eligible"}
        eligible_by_fit_and_tier = {
            key: kept for key, entries in eligible_by_fit_and_tier.items()
            if (kept := [item for item in entries if item[0].name not in spent])
        }
        trace = [
            replace(row, status="excluded", reason=_AGY_POOL_SPENT) if row.name in spent else row for row in trace
        ]

    if review_mode == "red_team" and not same_model_lesson_red_team_allowed(inputs):
        outside_family = {
            candidate.name
            for entries in eligible_by_fit_and_tier.values()
            for candidate, _, _ in entries
            if _evaluate_candidate(
                candidate, inputs, author_family=author_family, review_mode="cross_family", catalog=catalog
            ).status
            == "eligible"
        }
        if outside_family:
            eligible_by_fit_and_tier = {
                key: [item for item in entries if item[0].name in outside_family]
                for key, entries in eligible_by_fit_and_tier.items()
                if any(item[0].name in outside_family for item in entries)
            }
            trace = [
                replace(row, status="excluded", reason="eligible outside-family reviewer takes precedence")
                if row.status == "eligible" and row.name not in outside_family
                else row
                for row in trace
            ]

    preferred = _preferred_candidates(active_ladder)  # after the eligibility checks: they can outlast an expiry
    if quorum_required or mixed_pair:
        plan = "mixed-family review pair" if mixed_pair else "dual-family quorum"
        first = _best_eligible(eligible_by_fit_and_tier, preferred=preferred)
        if first is None:
            quorum_failure = (
                f"{plan} unsatisfiable: no eligible formal-review candidate"
                + ("" if mixed_pair else " for an unattested-harness author")
            )
        else:
            second = _best_eligible(
                eligible_by_fit_and_tier, exclude_families=frozenset({first[0].family}), preferred=preferred)
            quorum_failure = (
                (
                    f"{plan} unsatisfiable: only one eligible family ({first[0].family!r}) — "
                    "two distinct attested, formal-review-eligible families are required"
                )
                if second is None
                else None
            )
        if quorum_failure is not None:
            if inputs.safety_refused_families and any(row.family in inputs.safety_refused_families for row in trace):
                quorum_failure = _safety_refusal_no_alternate(inputs.safety_refused_families)
            resolution = resolution_type(
                selected=None,
                advisory=tuple(advisory),
                trace=tuple(trace),
                substitution_note=None,
                policy_version=policy_version,
                catalog_reviewed_on=reviewed_on,
                resolved_risk=risk,
                fail_closed_reason=quorum_failure,
            )
            return _plan_refusal(resolution, inputs)
        quorum_results: list[CandidateResult] = []
        for _, seat_result, _ in (first, second):
            promoted = replace(seat_result, status="selected")
            for i, entry in enumerate(trace):
                if entry is seat_result:
                    trace[i] = promoted
                    break
            quorum_results.append(promoted)
        quorum_type = MixedFamilyResolution if mixed_pair else resolution_type
        committed = {family for _sha, family in inputs.author_commits} - {VERIFIED_APP_BOT}
        scopes = tuple(
            CommitReviewScope(
                reviewer_family=seat.family,
                author_family=",".join(sorted(committed - {seat.family})),
                commits=mixed_family_scope(inputs.author_commits, seat.family),
                context_head=inputs.exact_head,
            )
            for seat in quorum_results
        ) if mixed_pair else ()
        return quorum_type(
            selected=None,
            advisory=tuple(advisory),
            trace=tuple(trace),
            substitution_note="; ".join(filter(None, (
                _preferred_note(quorum_results, preferred), _billing_note(quorum_results),
            ))) or None,
            policy_version=policy_version,
            catalog_reviewed_on=reviewed_on,
            resolved_risk=risk,
            quorum=tuple(quorum_results),
            quorum_rule=(
                "mixed-family pair: each seat reviews the commits outside its own family with the whole diff "
                "as context; both must APPROVE this exact head; one pair counts as one round"
                if mixed_pair else _DUAL_FAMILY_QUORUM_RULE
            ),
            **({"review_scopes": scopes} if mixed_pair else {}),
        )

    if inputs.pinned_candidate:
        pinned = [
            item
            for entries in eligible_by_fit_and_tier.values()
            for item in entries
            if item[0].name == inputs.pinned_candidate
        ]
        if not pinned:
            resolution = resolution_type(
                selected=None,
                advisory=tuple(advisory),
                trace=tuple(trace),
                substitution_note=None,
                policy_version=policy_version,
                catalog_reviewed_on=reviewed_on,
                resolved_risk=risk,
                fail_closed_reason=f"explicit reviewer pin {inputs.pinned_candidate!r} failed a hard eligibility gate",
            )
            return _plan_refusal(resolution, inputs)
        candidate, best, selected_rung_index = pinned[0]
        selected = best
    elif eligible_by_fit_and_tier:
        candidate, best, selected_rung_index = _best_eligible(eligible_by_fit_and_tier, preferred=preferred)
        selected = best

    if selected is not None:
        promoted = CandidateResult(
            name=best.name,
            concrete_model=best.concrete_model,
            family=best.family,
            route=best.route,
            transport=best.transport,
            invocation=best.invocation,
            quality_tier=best.quality_tier,
            requires_silence_timeout=best.requires_silence_timeout,
            status="selected",
            reason=None,
            health=best.health,
            capacity=best.capacity,
            suitability_rank=best.suitability_rank,
            selection_score=best.selection_score,
            credit=best.credit,
        )
        for i, entry in enumerate(trace):
            if entry is best:
                trace[i] = promoted
                break
        selected = promoted

    substitution_notes: list[str] = []
    if selected is not None and not inputs.pinned_candidate and (note := _preferred_note([selected], preferred)):
        substitution_notes.append(note)
    if selected is not None and candidate.last_resort:
        substitution_notes.append(
            f"last resort selected {selected.name}: no eligible primary remained or an explicit pin was requested"
        )
    if selected is not None and selected_rung_index is not None:
        higher_quality_tier_exists = any(
            _suitability_rank(candidate, inputs, catalog=catalog) == selected.suitability_rank
            and quality_tiers[candidate.quality_tier]
            < quality_tiers[selected.quality_tier]
            for rung in active_ladder
            for candidate in rung
        )
        prioritized_selection = (
            inputs.pinned_candidate is None
            and candidate is not None
            and candidate.seat_priority < 10
            and inputs.risk in {"low", "medium"}
            and selected.health == "healthy"
            and (selected.capacity is None or not selected.capacity.near_cap)
        )
        if prioritized_selection:
            substitution_notes.append(
                f"selected {selected.name} by operator decision 2026-11-01 ahead of higher-tier seats"
            )
        elif higher_quality_tier_exists:
            substitution_notes.append(
                f"fell back to {selected.name}: no eligible candidate remained in a higher-quality tier"
            )
        selected_tier = quality_tiers[selected.quality_tier]
        selected_rung_names = {
            candidate.name
            for rung in active_ladder
            for candidate in rung
            if quality_tiers[candidate.quality_tier] == selected_tier
        }
        rung_results = [entry for entry in trace if entry.name in selected_rung_names]
        unavailable = [
            entry.name
            for entry in rung_results
            if entry.status == "excluded"
            and entry.reason == "lane health is unhealthy — route is operationally unavailable"
        ]
        if unavailable:
            substitution_notes.append(
                f"selected {selected.name}: same-quality route(s) unavailable by health: {', '.join(unavailable)}"
            )
        if inputs.pinned_candidate:
            substitution_notes.append(
                f"explicit pressure override selected {selected.name}: {inputs.pressure_override_reason.strip()}"
            )
        if not inputs.pinned_candidate and (note := _billing_note([selected])):
            substitution_notes.append(note)
        if selected.credit is not None:
            substitution_notes.append(
                f"selected {selected.name} on lane {selected.route} past its plan cap: {credit_lane.DRAW_NOT_VERIFIED}; "
                f"credit-period allowlist [{', '.join(selected.credit['allowed_models'])}]"
            )

    pace_retention_available = pace_retention_available and eligible_quota_buckets <= excluded_quota_buckets
    failure = None
    if selected is None and capacity_exclusions and not pace_retention_available:
        reasons = {entry.name: entry.reason or entry.status for entry in trace}
        # Admission can restrict the ladder (e.g. code reviews exclude
        # language-only families). Name those exclusions in the refusal too.
        for rung in REVIEW_LADDERS.get(inputs.risk, ()):
            for candidate in rung:
                if candidate.name not in reasons:
                    excluded = _evaluate_candidate(
                        candidate, inputs, author_family=author_family, review_mode="cross_family", catalog=catalog
                    )
                    reasons[candidate.name] = excluded.reason or "excluded from dispatch review ladder"
        failure = "REVIEW_CAPACITY_UNAVAILABLE: " + "; ".join(f"{name}: {reason}" for name, reason in reasons.items())
    elif (
        selected is None
        and not pace_retention_available
        and is_security_sensitive_change(inputs.changed_paths, inputs.owned_paths)
    ):
        failure = "security-sensitive target: no eligible critical reviewer; see candidate exclusion reasons in trace"

    if shared and selected is None:
        failure = (
            f"SHARED_COMMIT_NO_ELIGIBLE_OUTSIDER: no eligible formal-review seat outside author families "
            f"{sorted(complete_authors or ())}; "
            + (failure or "; ".join(f"{row.name}: {row.reason or row.status}" for row in trace))
        )
    if (
        selected is None
        and inputs.safety_refused_families
        and any(row.family in inputs.safety_refused_families for row in trace)
    ):
        failure = _safety_refusal_no_alternate(inputs.safety_refused_families)

    resolution = resolution_type(
        selected=selected,
        advisory=tuple(advisory),
        trace=tuple(trace),
        substitution_note="; ".join(substitution_notes) or None,
        policy_version=policy_version,
        catalog_reviewed_on=reviewed_on,
        resolved_risk=risk,
        fail_closed_reason=failure,
    )
    if selected is None:
        return _plan_refusal(resolution, inputs)
    return resolution

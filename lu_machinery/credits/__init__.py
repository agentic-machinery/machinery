"""Shared writer, verifier and schema for per-page credits records (#2336)."""

from __future__ import annotations

from lu_machinery.credits.check import CheckResult, check_repo
from lu_machinery.credits.schema import (
    CHECKED_UNKNOWN_REASONS,
    FORBIDDEN_FIELDS,
    ROW_SCHEMA,
    SUMMARY_SCHEMA,
    SURFACES_SCHEMA,
    UNKNOWN_REASONS,
    CreditsError,
    SurfaceConfig,
    SurfaceMap,
    canonical_row_line,
    findings_attempt_digest,
    findings_attempt_public_fields,
    load_surface_map,
    parse_canonical_row,
    reduce_page_summary,
    reduce_summary,
    resolve_model_identity,
    task_record_digest,
    task_record_public_fields,
    validate_row,
    validate_summary,
)
from lu_machinery.credits.sync import SyncResult, sync_repo

__all__ = [
    "CHECKED_UNKNOWN_REASONS",
    "FORBIDDEN_FIELDS",
    "ROW_SCHEMA",
    "SUMMARY_SCHEMA",
    "SURFACES_SCHEMA",
    "UNKNOWN_REASONS",
    "CheckResult",
    "CreditsError",
    "SurfaceConfig",
    "SurfaceMap",
    "SyncResult",
    "canonical_row_line",
    "check_repo",
    "findings_attempt_digest",
    "findings_attempt_public_fields",
    "load_surface_map",
    "parse_canonical_row",
    "reduce_page_summary",
    "reduce_summary",
    "resolve_model_identity",
    "sync_repo",
    "task_record_digest",
    "task_record_public_fields",
    "validate_row",
    "validate_summary",
]

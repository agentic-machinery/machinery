"""Schema, privacy validation, surface maps and summary reduction for page credits (#2336).

Implements ``page_credits.v1`` and ``page_credits_summary.v1`` from
``docs/design/page-credits-line.md`` with schema faults F7, F8 and F9 resolved:

- F7: ``checked_head`` accepts a 40-hex Git SHA or a 64-hex SHA-256 manifest digest (or ``null``).
- F8: unknown checked bytes use ``checked_unknown_reason`` (only when ``role`` is ``reviewer`` or
  ``verifier`` and ``checked_sha256`` is ``null``), keeping ``unknown_reason`` solely for
  ``model: null``.
- F9: ``page_credits_summary.v1`` carries only ``schema`` and ``pages`` (no host-local
  ``watermarks``), so ``credits check`` recomputes the whole summary offline.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.model_families import Family
from lu_machinery.review.model_catalog import canonical_model_id, load_current_model_catalog

ROW_SCHEMA = "page_credits.v1"
SUMMARY_SCHEMA = "page_credits_summary.v1"
SURFACES_SCHEMA = "credits_surfaces.v1"

ROLES = frozenset({"writer", "reviser", "reviewer", "verifier"})
CHECK_ROLES = frozenset({"reviewer", "verifier"})
AUTHOR_ROLES = frozenset({"writer", "reviser"})

UNKNOWN_REASONS = frozenset({
    "not_recorded",
    "model_not_in_catalog",
    "identity_not_a_model",
    "ambiguous_record",
})
CHECKED_UNKNOWN_REASONS = frozenset({
    "not_recorded",
    "object_unavailable",
    "manifest_unavailable",
})

APPROVING_REVIEWER_VERDICTS = frozenset({"APPROVED", "APPROVE"})
PASSING_VERIFIER_VERDICTS = frozenset({"APPROVED", "APPROVE", "SUPPORTED", "PASS", "PASSED"})

VALID_FAMILIES = frozenset(f.value for f in Family) - {Family.FIXTURE.value, Family.UNKNOWN.value}

REQUIRED_ROW_KEYS = frozenset({
    "schema",
    "surface",
    "page",
    "role",
    "model",
    "family",
    "verdict",
    "round",
    "task",
    "pr",
    "commit",
    "date",
    "page_sha256",
    "checked_head",
    "checked_sha256",
    "evidence",
})
OPTIONAL_ROW_KEYS = frozenset({"unknown_reason", "checked_unknown_reason"})
ALLOWED_ROW_KEYS = REQUIRED_ROW_KEYS | OPTIONAL_ROW_KEYS

FORBIDDEN_FIELDS = frozenset({
    "account",
    "author",
    "author_email",
    "author_login",
    "author_name",
    "co_authored_by",
    "committer",
    "committer_email",
    "committer_name",
    "effort",
    "email",
    "github_login",
    "harness",
    "host",
    "host_path",
    "hostname",
    "login",
    "person",
    "pool",
    "storage_location",
    "storage_path",
    "user",
    "username",
})

EVIDENCE_KINDS = frozenset({"git", "pr_comment", "verdict", "store"})
STORE_NAMES = frozenset({"findings_db", "task_record"})
SUPPORTED_RESOLVERS = frozenset({"kubedojo_ledger", "kubedojo_rebind", "a1_lesson_state"})
SUPPORTED_ARCHIVE_ADAPTERS = frozenset({"archived_dispatch"})

_SURFACE_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
_PAGE_SEGMENT_RE = re.compile(r"[A-Za-z0-9._-]{1,128}\Z")
_TASK_ID_RE = re.compile(r"[a-z0-9._-]{1,120}\Z")
_SHA1_RE = re.compile(r"[0-9a-f]{40}\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_CHECKED_HEAD_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_VERDICT_RE = re.compile(r"[A-Z][A-Z0-9_-]{0,63}\Z")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_REPO_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}\Z")
_PR_COMMENT_URL_RE = re.compile(
    r"https://github\.com/[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}/pull/[1-9][0-9]*#issuecomment-[1-9][0-9]*\Z"
)
_FINDINGS_KEY_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}/[A-Za-z0-9._-]{1,128}/[A-Za-z0-9._-]{1,128}\Z")
_HOST_PATH_RE = re.compile(
    r"(?:^|[\s\"'(=])/(?:home|Users|Volumes|private|opt|srv|tmp|var|etc)(?:/[^\s\"'<>]*)?"
)
_TASK_LIKE_ID_RE = re.compile(r"(?:turn|cto|review|task|dispatch)-[a-z0-9._-]+\Z")
_JSON_MAX_DEPTH = 16


class CreditsError(ValueError):
    """Typed fail-closed refusal from the credits schema, check or sync commands."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _check_public_safe_text(value: str, field_name: str) -> None:
    if _has_control_chars(value):
        raise CreditsError("forbidden_value", f"{field_name} contains control characters")
    if _HOST_PATH_RE.search(value):
        raise CreditsError("forbidden_value", f"{field_name} contains a host path")


def is_clean_repo_relative_path(value: object) -> bool:
    """Return True when *value* is a clean ASCII POSIX path strictly inside a repository."""
    if not isinstance(value, str) or not value or not value.isascii() or value != value.strip():
        return False
    if value.startswith("/") or "\\" in value or _has_control_chars(value):
        return False
    if len(value) >= 2 and value[1] == ":":
        return False
    parts = value.split("/")
    return all(part not in {"", ".", ".."} for part in parts)


def is_valid_page_id(value: object) -> bool:
    """Return True when *value* is a safe page identifier usable as a relative ``.jsonl`` stem."""
    if not isinstance(value, str) or not value or not value.isascii():
        return False
    if value.startswith("/") or value.endswith("/") or "\\" in value:
        return False
    parts = value.split("/")
    if len(parts) > 8:
        return False
    return all(part not in {".", ".."} and _PAGE_SEGMENT_RE.fullmatch(part) is not None for part in parts)


def _valid_iso_date(value: object) -> bool:
    if not isinstance(value, str) or _DATE_RE.fullmatch(value) is None:
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _is_plain_int(value: object) -> bool:
    return type(value) is int


def resolve_model_identity(
    raw: object,
    *,
    catalog: Mapping[str, Any] | None = None,
) -> tuple[str | None, str, str | None]:
    """Resolve *raw* through ``canonical_model_id`` into ``(model, family, unknown_reason)``.

    Never guesses a model. Returns ``(None, "unknown", reason)`` when *raw* cannot be mapped to a
    catalog model id.
    """
    if raw is None:
        return None, "unknown", "not_recorded"
    if not isinstance(raw, str) or not raw.strip():
        return None, "unknown", "not_recorded"
    text = raw.strip()
    source = dict(catalog) if catalog is not None else load_current_model_catalog()
    resolved = canonical_model_id(text, source)
    if resolved is not None:
        models_section = source.get("models")
        entry = models_section.get(resolved) if isinstance(models_section, Mapping) else None
        family = entry.get("family") if isinstance(entry, Mapping) else None
        if isinstance(family, str) and family in VALID_FAMILIES:
            return resolved, family, None
    # Distinguish non-model free text / task ids from uncataloged model slugs.
    if (
        any(ch.isspace() for ch in text)
        or ";" in text
        or "/" in text
        or _TASK_LIKE_ID_RE.fullmatch(text) is not None
    ):
        return None, "unknown", "identity_not_a_model"
    return None, "unknown", "model_not_in_catalog"


def _validate_evidence(evidence: object) -> None:
    if not isinstance(evidence, Mapping):
        raise CreditsError("invalid_evidence", "evidence must be a JSON object")
    for key in evidence:
        if key in FORBIDDEN_FIELDS:
            raise CreditsError("forbidden_field", f"evidence.{key} is forbidden")
    kind = evidence.get("kind")
    if not isinstance(kind, str) or kind not in EVIDENCE_KINDS:
        raise CreditsError("invalid_evidence", f"unknown evidence kind {kind!r}")
    if kind == "git":
        if set(evidence.keys()) != {"kind", "path", "commit"}:
            raise CreditsError("invalid_evidence", "git evidence requires exact keys: kind, path, commit")
        path = evidence["path"]
        commit = evidence["commit"]
        if not is_clean_repo_relative_path(path):
            raise CreditsError("invalid_evidence", f"git evidence path must be repo-relative: {path!r}")
        if not isinstance(commit, str) or _SHA1_RE.fullmatch(commit) is None:
            raise CreditsError("invalid_evidence", f"git evidence commit must be 40-hex: {commit!r}")
    elif kind == "pr_comment":
        if set(evidence.keys()) != {"kind", "url"}:
            raise CreditsError("invalid_evidence", "pr_comment evidence requires exact keys: kind, url")
        url = evidence["url"]
        if not isinstance(url, str) or _PR_COMMENT_URL_RE.fullmatch(url) is None:
            raise CreditsError("invalid_evidence", f"invalid pr_comment url: {url!r}")
    elif kind == "verdict":
        if set(evidence.keys()) != {"kind", "repository", "pr", "head", "task"}:
            raise CreditsError("invalid_evidence", "verdict evidence requires exact keys: kind, repository, pr, head, task")
        repo = evidence["repository"]
        pr = evidence["pr"]
        head = evidence["head"]
        task = evidence["task"]
        if not isinstance(repo, str) or _REPO_SLUG_RE.fullmatch(repo) is None:
            raise CreditsError("invalid_evidence", f"invalid verdict repository: {repo!r}")
        if not _is_plain_int(pr) or pr <= 0:
            raise CreditsError("invalid_evidence", f"invalid verdict pr: {pr!r}")
        if not isinstance(head, str) or _SHA1_RE.fullmatch(head) is None:
            raise CreditsError("invalid_evidence", f"invalid verdict head: {head!r}")
        if not isinstance(task, str) or _TASK_ID_RE.fullmatch(task) is None:
            raise CreditsError("invalid_evidence", f"invalid verdict task: {task!r}")
    elif kind == "store":
        if set(evidence.keys()) != {"kind", "store", "key", "sha256"}:
            raise CreditsError("invalid_evidence", "store evidence requires exact keys: kind, store, key, sha256")
        store = evidence["store"]
        key = evidence["key"]
        digest = evidence["sha256"]
        if not isinstance(store, str) or store not in STORE_NAMES:
            raise CreditsError("invalid_evidence", f"unknown store name {store!r}")
        if not isinstance(key, str) or not key:
            raise CreditsError("invalid_evidence", "store evidence key must be a non-empty string")
        _check_public_safe_text(key, "evidence.key")
        if store == "findings_db" and _FINDINGS_KEY_RE.fullmatch(key) is None:
            raise CreditsError("invalid_evidence", f"invalid findings_db key: {key!r}")
        if store == "task_record" and _TASK_ID_RE.fullmatch(key) is None:
            raise CreditsError("invalid_evidence", f"invalid task_record key: {key!r}")
        if not isinstance(digest, str) or _SHA256_RE.fullmatch(digest) is None:
            raise CreditsError("invalid_evidence", f"store evidence sha256 must be 64-hex: {digest!r}")


def validate_row(
    row: object,
    *,
    catalog: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate one ``page_credits.v1`` row fail-closed and return a plain copy."""
    if not isinstance(row, Mapping):
        raise CreditsError("invalid_row", "row must be a JSON object")

    keys = set(row.keys())
    for key in sorted(keys):
        if key in FORBIDDEN_FIELDS:
            raise CreditsError("forbidden_field", f"forbidden field {key!r} is never allowed in credits rows")
    extra = sorted(keys - ALLOWED_ROW_KEYS)
    if extra:
        raise CreditsError("unknown_field", f"unknown field(s) outside {ROW_SCHEMA}: {', '.join(extra)}")
    missing = sorted(REQUIRED_ROW_KEYS - keys)
    if missing:
        raise CreditsError("missing_field", f"missing required field(s): {', '.join(missing)}")

    if row["schema"] != ROW_SCHEMA:
        raise CreditsError("invalid_schema", f"schema must be {ROW_SCHEMA!r}, got {row['schema']!r}")

    surface = row["surface"]
    if not isinstance(surface, str) or _SURFACE_RE.fullmatch(surface) is None:
        raise CreditsError("invalid_surface", f"invalid surface id: {surface!r}")
    page = row["page"]
    if not is_valid_page_id(page):
        raise CreditsError("invalid_page", f"invalid page id: {page!r}")

    role = row["role"]
    if not isinstance(role, str) or role not in ROLES:
        raise CreditsError("invalid_role", f"invalid role: {role!r}")

    source_catalog = dict(catalog) if catalog is not None else load_current_model_catalog()
    models_section = source_catalog.get("models")
    if not isinstance(models_section, Mapping):
        raise CreditsError("catalog_unavailable", "model catalog has no models mapping")

    model = row["model"]
    family = row["family"]
    has_unknown_reason = "unknown_reason" in row

    if model is None:
        if family != "unknown":
            raise CreditsError("invalid_family", f"family must be 'unknown' when model is null, got {family!r}")
        if not has_unknown_reason:
            raise CreditsError("missing_unknown_reason", "unknown_reason is required when model is null")
        reason = row["unknown_reason"]
        if not isinstance(reason, str) or reason not in UNKNOWN_REASONS:
            raise CreditsError("invalid_unknown_reason", f"invalid unknown_reason: {reason!r}")
    else:
        if not isinstance(model, str) or model not in models_section or canonical_model_id(model, source_catalog) != model:
            raise CreditsError("invalid_model", f"model {model!r} is not a canonical catalog id")
        expected_family = models_section[model].get("family")
        if not isinstance(family, str) or family not in VALID_FAMILIES or family != expected_family:
            raise CreditsError(
                "invalid_family",
                f"family {family!r} does not match catalog family {expected_family!r} for {model!r}",
            )
        if has_unknown_reason:
            raise CreditsError("unexpected_unknown_reason", "unknown_reason is only allowed when model is null")

    verdict = row["verdict"]
    round_num = row["round"]
    if not _is_plain_int(round_num) or round_num < 0:
        raise CreditsError("invalid_round", f"round must be a non-negative integer, got {round_num!r}")

    if role in AUTHOR_ROLES:
        if verdict is not None:
            raise CreditsError("invalid_verdict", f"verdict must be null for role {role!r}")
        if round_num != 0:
            raise CreditsError("invalid_round", f"round must be 0 for role {role!r}, got {round_num!r}")
    else:
        if not isinstance(verdict, str) or _VERDICT_RE.fullmatch(verdict) is None:
            raise CreditsError("invalid_verdict", f"verdict must be a valid uppercase token for role {role!r}")
        if round_num < 1:
            raise CreditsError("invalid_round", f"round must be >= 1 for role {role!r}, got {round_num!r}")

    task = row["task"]
    if task is not None and (not isinstance(task, str) or _TASK_ID_RE.fullmatch(task) is None):
        raise CreditsError("invalid_task", f"task id {task!r} does not match [a-z0-9._-]{{1,120}}")

    pr = row["pr"]
    if pr is not None and (not _is_plain_int(pr) or pr <= 0):
        raise CreditsError("invalid_pr", f"pr must be a positive integer or null, got {pr!r}")

    commit = row["commit"]
    if commit is not None and (not isinstance(commit, str) or _SHA1_RE.fullmatch(commit) is None):
        raise CreditsError("invalid_commit", f"commit must be 40-hex or null, got {commit!r}")

    row_date = row["date"]
    if not _valid_iso_date(row_date):
        raise CreditsError("invalid_date", f"date must be YYYY-MM-DD, got {row_date!r}")

    page_sha256 = row["page_sha256"]
    if page_sha256 is not None and (not isinstance(page_sha256, str) or _SHA256_RE.fullmatch(page_sha256) is None):
        raise CreditsError("invalid_page_sha256", f"page_sha256 must be 64-hex or null, got {page_sha256!r}")

    checked_head = row["checked_head"]
    checked_sha256 = row["checked_sha256"]
    has_checked_unknown = "checked_unknown_reason" in row

    if role in AUTHOR_ROLES:
        if checked_head is not None:
            raise CreditsError("invalid_checked_head", f"checked_head must be null for role {role!r}")
        if checked_sha256 is not None:
            raise CreditsError("invalid_checked_sha256", f"checked_sha256 must be null for role {role!r}")
        if has_checked_unknown:
            raise CreditsError(
                "unexpected_checked_unknown_reason",
                f"checked_unknown_reason is not allowed for role {role!r}",
            )
    else:
        # F7: checked_head accepts 40-hex Git SHA or 64-hex manifest SHA-256 (or null).
        if checked_head is not None and (
            not isinstance(checked_head, str) or _CHECKED_HEAD_RE.fullmatch(checked_head) is None
        ):
            raise CreditsError(
                "invalid_checked_head",
                f"checked_head must be 40-hex, 64-hex or null, got {checked_head!r}",
            )
        # F8: checked_unknown_reason is required iff checked_sha256 is null on reviewer/verifier rows.
        if checked_sha256 is None:
            if not has_checked_unknown:
                raise CreditsError(
                    "missing_checked_unknown_reason",
                    "checked_unknown_reason is required when checked_sha256 is null",
                )
            checked_reason = row["checked_unknown_reason"]
            if not isinstance(checked_reason, str) or checked_reason not in CHECKED_UNKNOWN_REASONS:
                raise CreditsError(
                    "invalid_checked_unknown_reason",
                    f"invalid checked_unknown_reason: {checked_reason!r}",
                )
        else:
            if not isinstance(checked_sha256, str) or _SHA256_RE.fullmatch(checked_sha256) is None:
                raise CreditsError(
                    "invalid_checked_sha256",
                    f"checked_sha256 must be 64-hex or null, got {checked_sha256!r}",
                )
            if has_checked_unknown:
                raise CreditsError(
                    "unexpected_checked_unknown_reason",
                    "checked_unknown_reason is only allowed when checked_sha256 is null",
                )

    _validate_evidence(row["evidence"])

    for field_name, value in row.items():
        if isinstance(value, str):
            _check_public_safe_text(value, field_name)
        elif isinstance(value, Mapping):
            for nested_key, nested_val in value.items():
                if isinstance(nested_val, str):
                    _check_public_safe_text(nested_val, f"{field_name}.{nested_key}")

    return {str(k): (dict(v) if isinstance(v, Mapping) else v) for k, v in row.items()}


def canonical_row_line(row: Mapping[str, Any], *, catalog: Mapping[str, Any] | None = None) -> str:
    """Validate *row* and serialize it as one canonical JSONL line (sorted keys, no spaces)."""
    validated = validate_row(row, catalog=catalog)
    return json.dumps(validated, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _unique_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise CreditsError("duplicate_json_key", "JSON object contains duplicate keys")
    return out


def parse_canonical_row(line: str, *, catalog: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Parse one JSONL line, verify it is canonical and schema-valid, and return the row dict."""
    try:
        parsed = json_depth.loads(line, max_depth=_JSON_MAX_DEPTH, object_pairs_hook=_unique_object_pairs)
    except CreditsError:
        raise
    except (ValueError, RecursionError) as exc:
        raise CreditsError("invalid_json", f"malformed JSON row: {exc}") from exc
    validated = validate_row(parsed, catalog=catalog)
    canonical = json.dumps(validated, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    if line != canonical:
        raise CreditsError("non_canonical_row", "credits row is not in canonical sorted-key compact JSON form")
    return validated


def reduce_page_summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Reduce one page's validated rows into its ``credits/summary.json`` entry (design §5.1)."""
    writer: str | None = None
    writer_models: list[str] = []
    writer_ambiguous = False
    revisers: list[str] = []
    last_change_sha: str | None = None
    last_any_sha: str | None = None
    incomplete = False

    resolved_writer_commits = {
        (r.get("commit"), r.get("pr"))
        for r in rows
        if r["role"] == "writer" and r["model"] is not None and r.get("commit") is not None
    }

    for row in rows:
        model = row["model"]
        role = row["role"]
        if model is None:
            if (
                role == "writer"
                and row.get("unknown_reason") == "not_recorded"
                and row.get("commit") is not None
                and (row.get("commit"), row.get("pr")) in resolved_writer_commits
            ):
                pass
            else:
                incomplete = True
                if role == "writer":
                    writer_ambiguous = True
        elif role == "writer":
            if model not in writer_models:
                writer_models.append(model)
        elif role == "reviser" and model not in revisers:
            revisers.append(model)
        row_page_sha = row.get("page_sha256")
        if isinstance(row_page_sha, str):
            last_any_sha = row_page_sha
            if role in AUTHOR_ROLES or (role == "verifier" and row.get("commit") is not None):
                last_change_sha = row_page_sha

    page_sha256 = last_change_sha or last_any_sha

    if not writer_ambiguous and len(writer_models) == 1:
        writer = writer_models[0]
    elif len(writer_models) > 1:
        writer = None
        incomplete = True

    checkers: list[str] = []
    if page_sha256 is not None:
        for row in rows:
            model = row["model"]
            role = row["role"]
            verdict = row["verdict"]
            checked_sha = row.get("checked_sha256")
            if model is None or checked_sha != page_sha256:
                continue
            if (
                (role == "reviewer" and verdict in APPROVING_REVIEWER_VERDICTS)
                or (role == "verifier" and verdict in PASSING_VERIFIER_VERDICTS)
            ) and model not in checkers:
                checkers.append(model)

    return {
        "writer": writer,
        "revisers": revisers,
        "checkers": checkers,
        "incomplete": incomplete,
        "page_sha256": page_sha256,
    }


def reduce_summary(rows_by_key: Mapping[str, Sequence[Mapping[str, Any]]]) -> dict[str, Any]:
    """Build the full ``page_credits_summary.v1`` document purely from row files (F9)."""
    pages = {
        key: reduce_page_summary(rows_by_key[key])
        for key in sorted(rows_by_key)
        if rows_by_key[key]
    }
    return {
        "schema": SUMMARY_SCHEMA,
        "pages": pages,
    }


def validate_summary(document: object) -> dict[str, Any]:
    """Validate a parsed ``page_credits_summary.v1`` document fail-closed (rejects ``watermarks``, F9)."""
    if not isinstance(document, Mapping):
        raise CreditsError("summary_invalid", "summary.json must be a JSON object")
    keys = set(document.keys())
    if keys != {"schema", "pages"}:
        extra = sorted(keys - {"schema", "pages"})
        missing = sorted({"schema", "pages"} - keys)
        detail = f"unexpected keys {extra}" if extra else f"missing keys {missing}"
        raise CreditsError("summary_invalid", f"summary.json must have exact keys schema and pages ({detail})")
    if document["schema"] != SUMMARY_SCHEMA:
        raise CreditsError("summary_invalid", f"summary schema must be {SUMMARY_SCHEMA!r}")
    pages = document["pages"]
    if not isinstance(pages, Mapping):
        raise CreditsError("summary_invalid", "summary.json pages must be an object")
    required_page_keys = {"writer", "revisers", "checkers", "incomplete", "page_sha256"}
    for key, entry in pages.items():
        if not isinstance(key, str) or "/" not in key:
            raise CreditsError("summary_invalid", f"invalid summary page key {key!r}")
        if not isinstance(entry, Mapping) or set(entry.keys()) != required_page_keys:
            raise CreditsError("summary_invalid", f"invalid summary entry shape for {key!r}")
        if type(entry["incomplete"]) is not bool:
            raise CreditsError("summary_invalid", f"incomplete must be boolean for {key!r}")
    return {"schema": SUMMARY_SCHEMA, "pages": {str(k): dict(v) for k, v in pages.items()}}


def format_summary_json(summary: Mapping[str, Any]) -> str:
    """Serialize a validated summary deterministically with trailing newline."""
    validated = validate_summary(summary)
    return json.dumps(validated, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


# --- Store record public-field projections & canonical digests (design §3.2 & §7) ---


def findings_attempt_public_fields(attempt: Mapping[str, Any]) -> dict[str, Any]:
    """Public-safe fields of a ``findings_db.attempts`` row (never paths or host metadata)."""
    return {
        "attempt_id": attempt.get("attempt_id"),
        "kind": attempt.get("kind"),
        "lesson_n": attempt.get("lesson_n"),
        "level": attempt.get("level"),
        "manifest_sha256": attempt.get("manifest_sha256"),
        "review_id": attempt.get("review_id"),
        "reviewer_family": attempt.get("reviewer_family"),
        "reviewer_model": attempt.get("reviewer_model"),
        "role": attempt.get("role"),
        "slug": attempt.get("slug"),
        "task_id": attempt.get("task_id"),
        "validated_at": attempt.get("validated_at"),
        "verdict": attempt.get("verdict"),
    }


def findings_attempt_digest(attempt: Mapping[str, Any]) -> str:
    """Canonical SHA-256 of one ``findings_db.attempts`` row's public fields."""
    payload = json.dumps(
        findings_attempt_public_fields(attempt),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def task_record_public_fields(task: Mapping[str, Any]) -> dict[str, Any]:
    """Public-safe fields of a task record (never paths, accounts, logs, prompts or host fields)."""
    return {
        "finished_at": task.get("finished_at"),
        "model": task.get("model"),
        "repository": task.get("repository"),
        "resolved_model": task.get("resolved_model") if task.get("resolved_model_known") is True else None,
        "started_at": task.get("started_at"),
        "status": task.get("status"),
        "task_id": task.get("task_id"),
    }


def task_record_digest(task: Mapping[str, Any]) -> str:
    """Canonical SHA-256 of one task record's public fields."""
    payload = json.dumps(
        task_record_public_fields(task),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


# --- Surface map (`credits/surfaces.v1.json`) ---


@dataclass(frozen=True)
class RecordPathRule:
    resolver: str
    path: str | None = None
    pattern: re.Pattern[str] | None = None

    def match(self, rel_path: str) -> re.Match[str] | bool | None:
        if self.path is not None:
            return True if rel_path == self.path else None
        if self.pattern is not None:
            return self.pattern.fullmatch(rel_path)
        return None


@dataclass(frozen=True)
class ArchiveAdapterConfig:
    kind: str
    path_template: str


@dataclass(frozen=True)
class SurfaceConfig:
    surface: str
    page_pattern: re.Pattern[str]
    record_dir: str
    exclude_pages: frozenset[str] = frozenset()
    record_paths: tuple[RecordPathRule, ...] = ()
    findings_level: str | None = None
    archive_adapter: ArchiveAdapterConfig | None = None

    def page_id_for_path(self, rel_path: str) -> str | None:
        match = self.page_pattern.fullmatch(rel_path)
        if match is None:
            return None
        page_id = match.group("page")
        if page_id in self.exclude_pages:
            return None
        if not is_valid_page_id(page_id):
            raise CreditsError("invalid_page", f"page pattern matched unsafe page id {page_id!r} for {rel_path!r}")
        return page_id

    def row_file_rel(self, page_id: str) -> str:
        if not is_valid_page_id(page_id):
            raise CreditsError("invalid_page", f"unsafe page id {page_id!r}")
        return f"{self.record_dir}/{page_id}.jsonl"

    def page_id_for_row_file(self, rel_path: str) -> str | None:
        prefix = f"{self.record_dir}/"
        if not rel_path.startswith(prefix) or not rel_path.endswith(".jsonl"):
            return None
        page_id = rel_path[len(prefix) : -len(".jsonl")]
        return page_id if is_valid_page_id(page_id) else None


@dataclass(frozen=True)
class SurfaceMap:
    credits_dir: str
    summary_file: str
    surfaces: tuple[SurfaceConfig, ...]

    def by_name(self) -> dict[str, SurfaceConfig]:
        return {s.surface: s for s in self.surfaces}

    def match_page(self, rel_path: str) -> tuple[SurfaceConfig, str] | None:
        for surface in self.surfaces:
            page_id = surface.page_id_for_path(rel_path)
            if page_id is not None:
                return surface, page_id
        return None

    def match_row_file(self, rel_path: str) -> tuple[SurfaceConfig, str] | None:
        for surface in self.surfaces:
            page_id = surface.page_id_for_row_file(rel_path)
            if page_id is not None:
                return surface, page_id
        return None

    def is_under_credits_dir(self, rel_path: str) -> bool:
        return rel_path.startswith(f"{self.credits_dir}/")


def _parse_surface_entry(raw: object, *, credits_dir: str, index: int) -> SurfaceConfig:
    if not isinstance(raw, Mapping):
        raise CreditsError("credits_map_invalid", f"surfaces[{index}] must be an object")
    allowed = {
        "surface",
        "page_pattern",
        "record_dir",
        "exclude_pages",
        "record_paths",
        "findings_level",
        "archive_adapter",
    }
    extra = sorted(set(raw.keys()) - allowed)
    if extra:
        raise CreditsError("credits_map_invalid", f"surfaces[{index}] has unknown keys: {', '.join(extra)}")
    for req in ("surface", "page_pattern", "record_dir"):
        if req not in raw:
            raise CreditsError("credits_map_invalid", f"surfaces[{index}] missing required key {req!r}")

    surface = raw["surface"]
    if not isinstance(surface, str) or _SURFACE_RE.fullmatch(surface) is None:
        raise CreditsError("credits_map_invalid", f"surfaces[{index}].surface invalid: {surface!r}")

    pattern_raw = raw["page_pattern"]
    if not isinstance(pattern_raw, str) or not pattern_raw:
        raise CreditsError("credits_map_invalid", f"surfaces[{index}].page_pattern must be a non-empty string")
    try:
        page_pattern = re.compile(pattern_raw)
    except re.error as exc:
        raise CreditsError("credits_map_invalid", f"surfaces[{index}].page_pattern invalid regex: {exc}") from exc
    if "page" not in page_pattern.groupindex:
        raise CreditsError(
            "credits_map_invalid",
            f"surfaces[{index}].page_pattern must define a (?P<page>...) capturing group",
        )

    record_dir = raw["record_dir"]
    if not is_clean_repo_relative_path(record_dir) or not record_dir.startswith(f"{credits_dir}/"):
        raise CreditsError(
            "credits_map_invalid",
            f"surfaces[{index}].record_dir must be a clean path under {credits_dir!r}: {record_dir!r}",
        )

    exclude_raw = raw.get("exclude_pages", [])
    if not isinstance(exclude_raw, list) or not all(isinstance(x, str) and x for x in exclude_raw):
        raise CreditsError("credits_map_invalid", f"surfaces[{index}].exclude_pages must be a list of strings")

    record_rules: list[RecordPathRule] = []
    rec_paths_raw = raw.get("record_paths", [])
    if not isinstance(rec_paths_raw, list):
        raise CreditsError("credits_map_invalid", f"surfaces[{index}].record_paths must be a list")
    for r_idx, item in enumerate(rec_paths_raw):
        if not isinstance(item, Mapping):
            raise CreditsError("credits_map_invalid", f"surfaces[{index}].record_paths[{r_idx}] must be an object")
        r_extra = sorted(set(item.keys()) - {"path", "pattern", "resolver"})
        if r_extra:
            raise CreditsError(
                "credits_map_invalid",
                f"surfaces[{index}].record_paths[{r_idx}] has unknown keys: {', '.join(r_extra)}",
            )
        resolver = item.get("resolver")
        if not isinstance(resolver, str) or resolver not in SUPPORTED_RESOLVERS:
            raise CreditsError(
                "unknown_resolver",
                f"surfaces[{index}].record_paths[{r_idx}].resolver unsupported: {resolver!r}",
            )
        has_path = "path" in item
        has_pattern = "pattern" in item
        if has_path == has_pattern:
            raise CreditsError(
                "credits_map_invalid",
                f"surfaces[{index}].record_paths[{r_idx}] must set exactly one of path or pattern",
            )
        if has_path:
            r_path = item["path"]
            if not is_clean_repo_relative_path(r_path):
                raise CreditsError("credits_map_invalid", f"invalid record path {r_path!r}")
            record_rules.append(RecordPathRule(resolver=resolver, path=r_path))
        else:
            r_pat = item["pattern"]
            if not isinstance(r_pat, str) or not r_pat:
                raise CreditsError("credits_map_invalid", "record_paths pattern must be a non-empty string")
            try:
                compiled = re.compile(r_pat)
            except re.error as exc:
                raise CreditsError("credits_map_invalid", f"invalid record_paths regex: {exc}") from exc
            record_rules.append(RecordPathRule(resolver=resolver, pattern=compiled))

    findings_level = raw.get("findings_level")
    if findings_level is not None and (
        not isinstance(findings_level, str) or re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", findings_level) is None
    ):
        raise CreditsError("credits_map_invalid", f"invalid findings_level: {findings_level!r}")

    archive_adapter: ArchiveAdapterConfig | None = None
    if "archive_adapter" in raw and raw["archive_adapter"] is not None:
        aa = raw["archive_adapter"]
        if not isinstance(aa, Mapping) or set(aa.keys()) != {"kind", "path_template"}:
            raise CreditsError("credits_map_invalid", "archive_adapter requires exact keys kind and path_template")
        kind = aa["kind"]
        template = aa["path_template"]
        if not isinstance(kind, str) or kind not in SUPPORTED_ARCHIVE_ADAPTERS:
            raise CreditsError("credits_map_invalid", f"unsupported archive_adapter kind: {kind!r}")
        if not isinstance(template, str) or "{page}" not in template or not is_clean_repo_relative_path(
            template.replace("{page}", "placeholder")
        ):
            raise CreditsError("credits_map_invalid", f"invalid archive_adapter path_template: {template!r}")
        archive_adapter = ArchiveAdapterConfig(kind=kind, path_template=template)

    return SurfaceConfig(
        surface=surface,
        page_pattern=page_pattern,
        record_dir=record_dir,
        exclude_pages=frozenset(exclude_raw),
        record_paths=tuple(record_rules),
        findings_level=findings_level,
        archive_adapter=archive_adapter,
    )


def load_surface_map(raw_or_path: Path | str | Mapping[str, Any]) -> SurfaceMap:
    """Load and strictly validate a product's ``credits/surfaces.v1.json``."""
    if isinstance(raw_or_path, (Path, str)):
        path = Path(raw_or_path)
        if not path.is_file():
            raise CreditsError("credits_map_missing", f"surface map not found: {path.name}")
        try:
            data = json_depth.loads(
                path.read_text(encoding="utf-8"),
                max_depth=_JSON_MAX_DEPTH,
                object_pairs_hook=_unique_object_pairs,
            )
        except CreditsError:
            raise
        except (OSError, ValueError, RecursionError) as exc:
            raise CreditsError("credits_map_invalid", f"cannot parse surface map: {exc}") from exc
    else:
        data = raw_or_path

    if not isinstance(data, Mapping):
        raise CreditsError("credits_map_invalid", "surface map must be a JSON object")
    allowed_root = {"schema", "credits_dir", "summary_file", "surfaces"}
    extra = sorted(set(data.keys()) - allowed_root)
    if extra:
        raise CreditsError("credits_map_invalid", f"surface map has unknown keys: {', '.join(extra)}")
    if data.get("schema") != SURFACES_SCHEMA:
        raise CreditsError("credits_map_invalid", f"surface map schema must be {SURFACES_SCHEMA!r}")

    credits_dir = data.get("credits_dir", "credits")
    if not is_clean_repo_relative_path(credits_dir):
        raise CreditsError("credits_map_invalid", f"invalid credits_dir: {credits_dir!r}")
    summary_file = data.get("summary_file", f"{credits_dir}/summary.json")
    if not is_clean_repo_relative_path(summary_file) or not summary_file.startswith(f"{credits_dir}/"):
        raise CreditsError("credits_map_invalid", f"invalid summary_file: {summary_file!r}")

    surfaces_raw = data.get("surfaces")
    if not isinstance(surfaces_raw, list) or not surfaces_raw:
        raise CreditsError("credits_map_invalid", "surfaces must be a non-empty list")

    surfaces: list[SurfaceConfig] = []
    seen_names: set[str] = set()
    seen_dirs: set[str] = set()
    for idx, entry in enumerate(surfaces_raw):
        parsed = _parse_surface_entry(entry, credits_dir=credits_dir, index=idx)
        if parsed.surface in seen_names:
            raise CreditsError("credits_map_invalid", f"duplicate surface id {parsed.surface!r}")
        if parsed.record_dir in seen_dirs:
            raise CreditsError("credits_map_invalid", f"duplicate record_dir {parsed.record_dir!r}")
        seen_names.add(parsed.surface)
        seen_dirs.add(parsed.record_dir)
        surfaces.append(parsed)

    # Reject nested record_dirs so every row file maps unambiguously to one surface.
    for left in seen_dirs:
        for right in seen_dirs:
            if left != right and right.startswith(f"{left}/"):
                raise CreditsError("credits_map_invalid", f"record_dir {right!r} overlaps {left!r}")

    return SurfaceMap(credits_dir=credits_dir, summary_file=summary_file, surfaces=tuple(surfaces))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def iter_canonical_lines(text: str) -> Iterable[str]:
    for line in text.splitlines():
        if line:
            yield line

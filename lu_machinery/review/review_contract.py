"""Strict structured code-review contract: schema validation, exits, receipts.

Canonical format is versioned JSON (``code-review-findings.v1``). Legacy
``FINDING:`` text blocks are **removed** as a dual source of truth — they fail
closed as invalid input (issue #5284 compatibility decision).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import unicodedata
import urllib.parse
from collections.abc import Callable, Iterator, Mapping, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from importlib.resources import (  # nosemgrep: python.lang.compatibility.python37-compatibility-importlib2
    files as _package_files,
)
from pathlib import Path, PurePosixPath
from typing import Any

from lu_machinery.agent_runtime.sources_read_only import sources_tool_sets
from lu_machinery.common import json_depth
from lu_machinery.common.jsonl import jsonl_lines
from lu_machinery.common.safe_open import UnsafeEntryError, safe_open_below
from lu_machinery.orchestration.integration_sweep import (
    ITEM_ID_RE,
    VOID_QUOTE_MISMATCH,
    VOID_REVIEWER_BOOKKEEPING,
)
from lu_machinery.review.evidence import (
    OUTCOME_MALFORMED,
    UNVERIFIED_FOLLOW_UP_OUTCOMES,
    EvidenceCheckResult,
    EvidenceError,
    changed_lines_map,
    compute_target_input_fingerprint,
    verify_finding_evidence,
)
from lu_machinery.review.target_resolution import ReviewTarget

# Deepest JSON this module reads (json_depth): reviewer replies.
_JSON_MAX_DEPTH = 512
_JSON_PROPERTY_START = re.compile(r'[ \t\r\n]*"')

SCHEMA_VERSION = "code-review-findings.v1"
RECEIPT_SCHEMA_VERSION = "code-review-receipt.v1"
BEHAVIOR_PROOF_SCHEMA_VERSION = "behavior-proof.v1"
SCHEMA_RELATIVE_PATH = "schemas/code-review-findings.v1.schema.json"


def _packaged_review_schema():
    """The canonical findings schema shipped in this package."""
    return _package_files("lu_machinery").joinpath(*SCHEMA_RELATIVE_PATH.split("/"))


def packaged_review_schema_bytes() -> bytes:
    """Bytes of the packaged findings schema.

    A uv install hard-links this file, and the attempt reader refuses a link
    count other than one. Only this fixed resource is read here.
    """
    payload = _packaged_review_schema().read_bytes()
    if not isinstance(payload, bytes):
        raise OSError("packaged review schema is not bytes")
    return payload


def is_packaged_review_schema(path: Path) -> bool:
    """Whether ``path`` is the packaged findings schema itself.

    A hard link of that file has another path, so it is not this resource.
    """
    resource = _packaged_review_schema()
    if not isinstance(resource, Path):
        return False
    try:
        return path.resolve(strict=True) == resource.resolve(strict=True)
    except OSError:
        return False


# Stable exit classes (documented in docs/review-protocol.md).
EXIT_CLEAN = 0
EXIT_ACTIONABLE = 1
EXIT_INVALID = 2
EXIT_INCOMPLETE = 3
EXIT_STALE = 4
EXIT_UNVERIFIABLE = 5

EXIT_NAMES = {
    EXIT_CLEAN: "clean",
    EXIT_ACTIONABLE: "actionable",
    EXIT_INVALID: "invalid",
    EXIT_INCOMPLETE: "incomplete",
    EXIT_STALE: "stale",
    EXIT_UNVERIFIABLE: "unverifiable",
}

ALLOWED_DISPOSITIONS = frozenset(
    {
        "in_scope_blocker",
        "follow_up",
        "stop_and_escalate",
    }
)

# Explicitly rejected identity / envelope placeholders (fail closed).
PLACEHOLDER_VALUES = frozenset(
    {
        "unknown",
        "unspecified",
        "not_provided",
    }
)

_LEGACY_FINDING_RE = re.compile(r"(?m)^FINDING:\s*$")


class ContractError(RuntimeError):
    """Structured review input failed closed before evidence verification."""

    def __init__(self, message: str, *, exit_code: int = EXIT_INVALID) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def schema_path(
    *,
    profile: str | None = None,
    task: Mapping[str, Any] | None = None,
) -> Path | None:
    """Select the structured findings schema for a review target, or None when unstructured.

    Code and infra reviews bind the canonical code-review findings schema. Ukrainian content
    reviews use item-judgment envelopes parsed from free-text blocks and do not bind a
    top-level JSON schema.
    """
    from lu_machinery.review.language_lane import is_ukrainian_review

    if profile is not None and profile.strip().casefold() == "ukrainian":
        return None
    if task is not None and is_ukrainian_review(task):
        return None
    from lu_machinery.common.repo_root import machinery_path

    return machinery_path(SCHEMA_RELATIVE_PATH)


def load_schema(
    *,
    profile: str | None = None,
    task: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    path = schema_path(profile=profile, task=task)
    if path is None:
        return None
    try:
        # The packaged file is read from the package resource. A substituted
        # path, including one a test points at, stays a direct read.
        if is_packaged_review_schema(path):
            text = packaged_review_schema_bytes().decode("utf-8")
        else:
            text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ContractError(f"schema_unavailable:{path}:{exc}", exit_code=EXIT_INVALID) from exc
    try:
        return json_depth.loads(text, max_depth=_JSON_MAX_DEPTH)
    except json.JSONDecodeError as exc:
        raise ContractError(
            f"schema_invalid_json:{path}:{exc.msg}",
            exit_code=EXIT_INVALID,
        ) from exc


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _looks_like_legacy_text(raw: str) -> bool:
    return bool(_LEGACY_FINDING_RE.search(raw))


def _is_placeholder(value: str) -> bool:
    stripped = value.strip()
    if not stripped:
        return True
    return stripped.lower() in PLACEHOLDER_VALUES


def _canonical_family(value: str) -> str:
    return value.strip().lower()


def parse_reviewer_json(raw: str) -> dict[str, Any]:
    """Parse bare JSON or the approved review-loop envelope, without prose extraction.

    A reply that is nothing but one closed ``json`` (or untagged) code fence is bare JSON.
    """
    from lu_machinery.review.verdict_parser import load_findings_json

    text = raw.strip(" \t\r\n")
    if not text:
        raise ContractError("empty_review_input", exit_code=EXIT_INCOMPLETE)
    if text.startswith("VERDICT:"):
        try:
            return _parse_review_loop_envelope(raw)
        except (ValueError, RecursionError) as exc:
            raise ContractError(f"review_envelope_unreadable:{type(exc).__name__}") from exc
    text = _whole_reply_fence(raw)
    if _looks_like_legacy_text(text) and not text.lstrip().startswith("{"):
        raise ContractError(
            f"legacy_FINDING_text_removed: use schema_version {SCHEMA_VERSION!r} JSON (see docs/review-protocol.md)",
            exit_code=EXIT_INVALID,
        )
    try:
        payload = load_findings_json(text)
    except json.JSONDecodeError as exc:
        raise ContractError(
            f"non_json_or_chatter:{exc.msg}",
            exit_code=EXIT_INVALID,
        ) from exc
    except (ValueError, RecursionError) as exc:
        raise ContractError("review_json_unreadable") from exc
    if not isinstance(payload, dict):
        raise ContractError("review_root_must_be_object", exit_code=EXIT_INVALID)
    return payload


def _whole_reply_fence(text: str) -> str:
    """The content of a reply that is exactly one closed top-level json fence, else ``text``."""
    if not text.lstrip(" \t\r\n").startswith(("```", "~~~")):
        return text
    from markdown_it import MarkdownIt

    from lu_machinery.review.verdict_parser import _closes_code_fence, _commonmark_lines

    lines = _commonmark_lines(text)
    tokens = MarkdownIt("commonmark").parse(text)
    if len(tokens) != 1 or tokens[0].type != "fence":
        return text
    block = tokens[0]
    if block.map is None:
        return text
    start, end = block.map
    if (
        block.info.strip() not in {"", "json"}
        or end - start < 2
        or not _closes_code_fence(lines[end - 1], block.markup)
        or any(line.strip(" \t") for line in (*lines[:start], *lines[end:]))
    ):
        return text
    content = "\n".join(lines[start + 1:end - 1]).strip(" \t\r\n")
    return content if content.startswith("{") else text


def _parse_review_loop_envelope(text: str) -> dict[str, Any]:
    from markdown_it import MarkdownIt

    from lu_machinery.fleet_comms.review_publication import ReviewPublicationError, resolve_verdict_and_evidence
    from lu_machinery.review.verdict_parser import (
        _REVIEW_SCORE_LABEL_RE,
        _REVIEW_VERDICT_LINE_RE,
        _closes_code_fence,
        _commonmark_lines,
        _top_level_json_values,
        _without_code_fences,
        load_findings_json,
    )

    lines = _commonmark_lines(text)
    start = next(i for i, line in enumerate(lines) if line.strip(" \t"))
    lines = lines[start:]
    text = "\n".join(lines)
    verdict = re.fullmatch(r" {0,3}VERDICT: (APPROVE|REQUEST_CHANGES|BLOCKED)(?:[ \t]+[^\r\n]+)?", lines[0])
    score = re.fullmatch(r"[ \t]*SCORE: (?:[1-9]|10)/10(?:[ \t]+[^\r\n]+|[.,;:!?)](?:[ \t]+[^\r\n]+)?)?", lines[1]) if len(lines) > 1 else None
    if verdict is None or score is None:
        raise ContractError("review_envelope_invalid_headers")
    visible = _without_code_fences(text, keep_unclosed=False)
    for label, pattern in (("VERDICT", _REVIEW_VERDICT_LINE_RE), ("SCORE", _REVIEW_SCORE_LABEL_RE)):
        if sum(
            bool(pattern.match(line) or re.match(rf"^[ \t]*{label}:", line, re.IGNORECASE))
            for line in _commonmark_lines(visible)
        ) != 1:
            raise ContractError(f"review_envelope_duplicate_{label.lower()}")
    blocks = [token for token in MarkdownIt("commonmark").parse(text) if token.type == "fence"]
    # Any other top-level JSON value is a second candidate the verdict readers would also read.
    if len(blocks) != 1 or len(list(_top_level_json_values(text))) != 1:
        raise ContractError("review_envelope_requires_one_json_block")
    block = blocks[0]
    if (
        block.level != 0
        or block.map is None
        or block.info.strip() not in {"", "json"}
        or not _closes_code_fence(lines[block.map[1] - 1], block.markup)
    ):
        raise ContractError("review_envelope_invalid_json_fence")
    try:
        payload = load_findings_json(block.content)
    except json.JSONDecodeError as exc:
        raise ContractError(f"review_envelope_invalid_json:{exc.msg}") from exc
    if not isinstance(payload, dict):
        raise ContractError("review_root_must_be_object")
    stated = verdict.group(1)
    expected = {"APPROVE": "correct", "REQUEST_CHANGES": "incorrect", "BLOCKED": "uncertain"}[stated]
    validate_reviewer_payload(payload)
    if payload["overall"]["correctness"] != expected:
        raise ContractError("review_envelope_verdict_mismatch")
    canonical = {"APPROVE": "APPROVED", "REQUEST_CHANGES": "CHANGES_REQUESTED", "BLOCKED": "BLOCKED"}[stated]
    try:
        derived, _ = resolve_verdict_and_evidence(payload, stated=canonical)
    except ReviewPublicationError as exc:
        raise ContractError(f"review_envelope_invalid_verdict:{exc}") from exc
    if derived != canonical:
        raise ContractError("review_envelope_verdict_mismatch")
    return payload


def canonical_receipt_payload(raw: str) -> dict[str, Any]:
    """Return the findings object when the reply can build a canonical receipt.

    A verdict line without the one JSON block, and a JSON object that misses
    ``confidence`` or ``verbatim``, still fail here. This does not accept a
    reply the recorder or ``verify_review`` would refuse.
    """
    from lu_machinery.review.verdict_parser import declares_incomplete_review

    text = raw.strip(" \t\r\n")
    payload = parse_reviewer_json(raw)
    envelope = text.startswith("VERDICT:")
    if not envelope:
        validate_reviewer_payload(payload)
    verdict = _effective_verdict(payload)
    if verdict is None:
        raise ContractError("review_invalid_verdict")
    if verdict == "APPROVED" and not attests_completion(payload):
        raise ContractError(
            "review_completion_not_attested: an approval needs overall.review_complete set to JSON true",
            exit_code=EXIT_INCOMPLETE,
        )
    if declares_incomplete_review(text if envelope else "", findings_payloads=(payload,)):
        raise ContractError("review_declares_incomplete", exit_code=EXIT_INCOMPLETE)
    return payload


def attests_completion(payload: Mapping[str, Any]) -> bool:
    """Whether the findings object's ``overall.review_complete`` is JSON ``true`` (never 1, "true" or a truthy value)."""
    overall = payload.get("overall")
    return isinstance(overall, Mapping) and overall.get("review_complete") is True


def _json_objects(text: str) -> list[dict[str, Any]]:
    """JSON objects in ``text``, including one that follows commentary."""
    from lu_machinery.review.verdict_parser import _not_json_constant, _unique_object

    found: list[dict[str, Any]] = []
    decoder = json.JSONDecoder(object_pairs_hook=_unique_object, parse_constant=_not_json_constant)
    index = 0
    while True:
        start = text.find("{", index)
        if start < 0:
            return found
        try:
            payload, end = json_depth.raw_decode(text, start, max_depth=_JSON_MAX_DEPTH, decoder=decoder)
        except json.JSONDecodeError:
            # A broken object can contain the decision or explain why it was
            # incomplete. Its nested objects cannot attest what it said.
            if _JSON_PROPERTY_START.match(text, start + 1):
                raise
            index = start + 1
            continue
        if isinstance(payload, dict):
            found.append(payload)
        index = max(end, start + 1)


def _outside_blockquotes(text: str) -> str:
    """Drop CommonMark blockquotes so an example object cannot lock a decision."""
    from markdown_it import MarkdownIt

    from lu_machinery.review.verdict_parser import _commonmark_lines

    raw_lines = _commonmark_lines(text, keepends=True)
    lines = _commonmark_lines(text)
    parser = MarkdownIt("commonmark")
    spans: list[tuple[int, int]] = []
    for token in parser.parse("\n".join(lines)):
        if token.type != "blockquote_open":
            continue
        source_map = token.map
        if not isinstance(source_map, (list, tuple)) or len(source_map) != 2:
            raise ValueError("CommonMark blockquote map unavailable")
        start, end = source_map
        if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(lines):
            raise ValueError("CommonMark blockquote map invalid")
        spans.append((start, end))
    parts: list[str] = []
    cursor = 0
    for start, end in sorted(spans):
        if end <= cursor:
            continue
        parts.extend(raw_lines[cursor:start])
        parts.append("\n")
        cursor = end
    parts.extend(raw_lines[cursor:])
    return "".join(parts)


def _effective_verdict(payload: Mapping[str, Any]) -> str | None:
    """The verdict the receipt's evidence states, when the payload can be read."""
    from lu_machinery.fleet_comms.review_publication import ReviewPublicationError, resolve_verdict_and_evidence

    try:
        verdict, _evidence = resolve_verdict_and_evidence(payload)
    except ReviewPublicationError:
        return None
    return verdict


def _explanation_rejections(payload: Mapping[str, Any]) -> set[str]:
    """Rejection tokens written in an explanation, even when the object is not yet valid."""
    overall = payload.get("overall")
    if not isinstance(overall, Mapping):
        return set()
    explanation = overall.get("explanation")
    if not isinstance(explanation, str):
        return set()
    from lu_machinery.fleet_comms.review_publication import _stated_verdicts

    return _stated_verdicts(explanation) - {"APPROVED"}


def _findings_candidate(payload: dict[str, Any]) -> bool:
    if payload.get("schema_version") == SCHEMA_VERSION:
        return True
    return isinstance(payload.get("overall"), dict) or isinstance(payload.get("findings"), list)


def decision_lock(raw: str) -> dict[str, Any]:
    """Freeze a reply's verdict and findings before one format correction.

    Not an approval path. ``ambiguous`` is true when the reply carries more
    than one verdict or more than one findings object. ``payload`` is set
    only when exactly one findings object is readable, even if it does not
    yet validate. ``attested`` is ``_locked_attestation``.
    """
    from lu_machinery.review.verdict_parser import (
        MISSING_CAPABILITIES_FIELD,
        declares_incomplete_review,
        recognized_verdicts,
    )

    try:
        attested = _locked_attestation(raw)
        objects = _json_objects(_outside_blockquotes(raw))
        incomplete = (
            declares_incomplete_review("", findings_payloads=objects)
            or declares_incomplete_review(raw)
            or any(MISSING_CAPABILITIES_FIELD in payload for payload in objects)
        )
        verdicts = list(dict.fromkeys(recognized_verdicts(raw)))
    except (ValueError, RecursionError):
        return {"ambiguous": True, "verdicts": [], "payload": None, "attested": False}
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    for payload in objects:
        if not _findings_candidate(payload):
            continue
        key = json.dumps(payload, sort_keys=True, default=str)
        if key not in seen:
            seen.add(key)
            candidates.append(payload)
    return {
        "ambiguous": incomplete or len(candidates) > 1 or len(verdicts) > 1,
        "verdicts": verdicts,
        "payload": candidates[0] if len(candidates) == 1 else None,
        "attested": attested,
    }


def _locked_attestation(raw: str) -> bool:
    """Read the first reply's typed completion claim for format correction."""
    try:
        payload = parse_reviewer_json(raw)
    except ContractError:
        return False
    return payload.get("schema_version") == SCHEMA_VERSION and attests_completion(payload)


def correction_refusal(lock: Mapping[str, Any], payload: Mapping[str, Any]) -> str | None:
    """Check that a corrected receipt preserves the verdict, findings and completion claim."""
    from lu_machinery.fleet_comms.review_publication import _STATED_VERDICT_TOKENS

    if lock.get("ambiguous"):
        return "review_ambiguous_verdict"
    stated = False
    prior = lock.get("payload")
    later_verdict = _effective_verdict(payload)
    if isinstance(prior, Mapping):
        prior_overall = prior.get("overall")
        later = payload.get("overall")
        later_correctness = later.get("correctness") if isinstance(later, Mapping) else None
        if isinstance(prior_overall, Mapping) and "correctness" in prior_overall:
            stated = True
            if prior_overall.get("correctness") != later_correctness:
                return "review_ambiguous_verdict"
        if "findings" in prior and prior.get("findings") != payload.get("findings"):
            return "review_ambiguous_verdict"
    verdicts = list(lock.get("verdicts") or [])
    if len(verdicts) == 1:
        stated = True
        expected = _STATED_VERDICT_TOKENS.get(str(verdicts[0]).upper())
        if expected is None or later_verdict != expected:
            return "review_ambiguous_verdict"
    if isinstance(prior, Mapping):
        prior_verdict = _effective_verdict(prior)
        if prior_verdict is not None and later_verdict != prior_verdict:
            return "review_ambiguous_verdict"
        # A missing required field can hide a rejection the explanation already states.
        # Filling the field cannot turn that rejection into an approval.
        if prior_verdict is None and (rejections := _explanation_rejections(prior)):
            allowed = set()
            if rejections & {"CHANGES_REQUESTED", "REQUEST_CHANGES"}:
                allowed.add("CHANGES_REQUESTED")
            if "BLOCKED" in rejections:
                allowed.add("BLOCKED")
            if later_verdict not in allowed:
                return "review_ambiguous_verdict"
    if not stated:
        return "review_ambiguous_verdict"
    prior_attested = lock.get("attested") is True
    # Only a strictly parsed first reply can attest completion for an approval.
    # A rejection can copy the boolean already present in its locked findings object.
    if (
        later_verdict in {"CHANGES_REQUESTED", "BLOCKED"}
        and isinstance(prior, Mapping)
        and prior.get("schema_version") == SCHEMA_VERSION
    ):
        prior_attested = prior_attested or attests_completion(prior)
    if attests_completion(payload) != prior_attested:
        return "review_completion_not_attested"
    return None


# Threads that validate at the same moment wait for the first check of the schema instead of repeating it.
_SCHEMA_CHECK_LOCK = threading.Lock()


def validate_reviewer_payload(
    payload: dict[str, Any],
    *,
    schema: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Strict JSON Schema validation (Draft 2020-12). Unknown fields fail."""
    try:
        from jsonschema import Draft202012Validator
        from jsonschema.exceptions import SchemaError

        from lu_machinery.common.schema_check import check_schema
    except ImportError as exc:  # pragma: no cover - venv always has jsonschema
        raise ContractError("jsonschema_unavailable", exit_code=EXIT_INVALID) from exc

    sch: Any = schema if schema is not None else load_schema()
    try:
        try:
            with _SCHEMA_CHECK_LOCK:
                check_schema(sch)
        except SchemaError:
            # The memoised check sorts the keys, which can change the error text. Raise the direct one.
            Draft202012Validator.check_schema(sch)
    except SchemaError as exc:
        raise ContractError(
            f"schema_meta_invalid:{exc.message}",
            exit_code=EXIT_INVALID,
        ) from exc
    validator = Draft202012Validator(sch)
    errors = sorted(validator.iter_errors(payload), key=lambda e: list(e.absolute_path))
    if errors:
        first = errors[0]
        path = ".".join(str(p) for p in first.absolute_path) or "(root)"
        message = first.message
        if first.validator == "additionalProperties":
            # Name the allowed fields so the reviewer can correct the reply in the same round.
            message += f"; allowed: {sorted(first.schema.get('properties', {}))}"
        raise ContractError(
            f"schema_violation:{path}:{message}",
            exit_code=EXIT_INVALID,
        )

    # Extra structural checks not fully expressible in JSON Schema alone.
    findings = payload["findings"]
    ids = [f["id"] for f in findings]
    if len(ids) != len(set(ids)):
        raise ContractError("duplicate_finding_ids", exit_code=EXIT_INVALID)
    for finding in findings:
        loc = finding["location"]
        if loc["end_line"] < loc["start_line"]:
            raise ContractError(
                f"invalid_line_range:{finding['id']}",
                exit_code=EXIT_INVALID,
            )
    return payload


def sort_findings_deterministically(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Stable multi-finding order: path, start_line, end_line, id."""
    return sorted(
        findings,
        key=lambda f: (
            f["location"]["path"],
            f["location"]["start_line"],
            f["location"]["end_line"],
            f["id"],
        ),
    )


@dataclass
class FindingValidation:
    id: str
    outcome: str
    matched_line: int | None = None
    matched_text: str | None = None
    detail: str = ""
    disposition: str | None = None
    disposition_rationale: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "outcome": self.outcome,
            "matched_line": self.matched_line,
            "matched_text": self.matched_text,
            "detail": self.detail,
            "disposition": self.disposition,
            "disposition_rationale": self.disposition_rationale,
        }


@dataclass
class AgentIdentity:
    model: str
    family: str
    harness: str
    selection_reason: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


@dataclass
class VerifyContext:
    """Runner-supplied envelope data (not trusted from the reviewer)."""

    issue_ref: str
    scope: dict[str, Any]
    author: AgentIdentity
    reviewer: AgentIdentity
    target: ReviewTarget
    repo_root: Path
    # Target-input fingerprint (validated review surface), not reviewer JSON.
    input_sha256: str
    # SHA-256 of the reviewer JSON bytes (recorded separately on the receipt).
    reviewer_output_sha256: str = ""
    expected_head: str | None = None
    # Required for clean/actionable: expected target-input fingerprint.
    expected_input_sha256: str | None = None
    tests: dict[str, Any] = field(default_factory=dict)
    behavior_proof: dict[str, Any] = field(default_factory=dict)
    # Supplied only by the frozen closeout state. A passing clause must use
    # this exact claim; callers must not substitute a free-text surface.
    frozen_intended_behavior: str = ""
    # #5285 owns actual isolation verification. This narrow boundary lets its
    # attestation interface plug in without duplicating isolation logic here.
    isolation_attestation_validator: Callable[[dict[str, Any], ReviewTarget], bool] | None = None
    dispositions: dict[str, dict[str, str]] = field(default_factory=dict)
    routing_lineage: dict[str, str] = field(default_factory=dict)


@dataclass
class VerifyResult:
    exit_code: int
    final_disposition: str
    payload: dict[str, Any] | None
    validations: list[FindingValidation]
    receipt: dict[str, Any]
    error: str | None = None


def _identity_errors(label: str, identity: AgentIdentity) -> list[str]:
    errors: list[str] = []
    for field_name in ("model", "family", "harness", "selection_reason"):
        value = getattr(identity, field_name)
        if not isinstance(value, str) or _is_placeholder(value):
            errors.append(f"{label}.{field_name}_missing_or_placeholder")
    return errors


def _tests_envelope_status(tests: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Validate tests closeout semantics.

    Returns (incomplete_errors, proof_failures).
    Successful closeout needs concrete commands + ``passed: true``, or explicit
    supported ``status: n/a`` with a non-empty reason. Explicit failure
    (``passed: false`` / ``status: fail``) is a proof failure, not incomplete.
    """
    incomplete: list[str] = []
    failures: list[str] = []
    if not isinstance(tests, dict) or not tests:
        return ["tests_empty"], failures

    status_raw = tests.get("status")
    status = status_raw.strip().lower() if isinstance(status_raw, str) else None
    passed = tests.get("passed")
    commands = tests.get("commands")
    reason = tests.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        rationale = tests.get("rationale")
        reason = rationale if isinstance(rationale, str) else reason

    if status in {"fail", "failed"}:
        failures.append("tests_failed")
        return incomplete, failures
    if passed is False:
        failures.append("tests_failed")
        return incomplete, failures
    if status in {"n/a", "na"}:
        if not isinstance(reason, str) or not reason.strip():
            incomplete.append("tests_na_reason_empty")
        return incomplete, failures
    if passed is True:
        if not isinstance(commands, list) or not commands:
            incomplete.append("tests_commands_missing")
        elif not all(isinstance(c, str) and c.strip() for c in commands):
            incomplete.append("tests_commands_invalid")
        return incomplete, failures

    incomplete.append("tests_result_missing_or_invalid")
    return incomplete, failures


def _behavior_proof_envelope_status(
    behavior_proof: Any,
    *,
    target_input_sha256: str,
    frozen_intended_behavior: str,
    isolation_attestation_validator: Callable[[dict[str, Any], ReviewTarget], bool] | None,
    target: ReviewTarget,
) -> tuple[list[str], list[str]]:
    """Validate source-aware / source-blind proof semantics.

    Each side must be ``status: pass`` backed by a complete, target-bound
    clause, or ``status: n/a`` with a non-empty reason. The clause claim is
    the frozen intended behavior, never a separate free-text behavior-surface
    field. Explicit ``fail`` is a proof failure (non-clean/actionable).
    Missing or invalid evidence remains incomplete.
    """
    incomplete: list[str] = []
    failures: list[str] = []
    if not isinstance(behavior_proof, dict):
        return ["behavior_proof_invalid"], failures
    if behavior_proof.get("schema_version") != BEHAVIOR_PROOF_SCHEMA_VERSION:
        incomplete.append("behavior_proof_schema_version_invalid")

    for key in ("source_aware", "source_blind"):
        proof = behavior_proof.get(key)
        if not isinstance(proof, dict) or not proof:
            incomplete.append(f"behavior_proof.{key}_missing")
            continue
        status_raw = proof.get("status")
        if not isinstance(status_raw, str) or not status_raw.strip():
            incomplete.append(f"behavior_proof.{key}_status_missing")
            continue
        status = status_raw.strip().lower()
        if key == "source_blind":
            blind_enforced = proof.get("blind_enforced")
            if blind_enforced is not None and not isinstance(blind_enforced, bool):
                incomplete.append("behavior_proof.source_blind_blind_enforced_invalid")
            if status == "pass" and not isinstance(blind_enforced, bool):
                incomplete.append("behavior_proof.source_blind_blind_enforced_missing")
            if blind_enforced is True:
                attestation = proof.get("isolation_attestation")
                if not isinstance(attestation, dict) or not attestation:
                    incomplete.append("behavior_proof.source_blind_enforced_without_attestation")
                elif attestation.get("target_input_sha256") != target_input_sha256:
                    incomplete.append("behavior_proof.source_blind_attestation_target_mismatch")
                elif isolation_attestation_validator is None:
                    incomplete.append("behavior_proof.source_blind_attestation_unvalidated")
                else:
                    try:
                        valid_attestation = isolation_attestation_validator(attestation, target)
                    except Exception:
                        valid_attestation = False
                    if valid_attestation is not True:
                        incomplete.append("behavior_proof.source_blind_attestation_invalid")
        if status == "fail":
            failures.append(f"behavior_proof.{key}_failed")
            continue
        if status == "pass":
            if not isinstance(frozen_intended_behavior, str) or not frozen_intended_behavior.strip():
                incomplete.append(f"behavior_proof.{key}_frozen_intended_behavior_missing")
                continue
            clauses = proof.get("clauses")
            if not isinstance(clauses, list) or not clauses:
                incomplete.append(f"behavior_proof.{key}_clauses_missing")
                continue

            complete_clause_found = False
            for clause in clauses:
                if not isinstance(clause, dict):
                    continue
                claim = clause.get("claim")
                binding = clause.get("target_input_sha256")
                command = clause.get("command")
                step = clause.get("step")
                has_command = isinstance(command, str) and bool(command.strip())
                has_step = isinstance(step, str) and bool(step.strip())
                has_cwd = isinstance(clause.get("cwd"), str) and bool(clause["cwd"].strip())
                exit_code = clause.get("exit_code")
                has_exit = isinstance(exit_code, int) and not isinstance(exit_code, bool)
                result = clause.get("result")
                has_result = isinstance(result, str) and bool(result.strip())
                observation = clause.get("observation")
                evidence_ref = clause.get("evidence_ref")
                complete = (
                    claim == frozen_intended_behavior
                    and binding == target_input_sha256
                    and (has_command ^ has_step)
                    and (not has_command or has_cwd)
                    and (has_exit or has_result)
                    and isinstance(observation, str)
                    and bool(observation.strip())
                    and isinstance(evidence_ref, str)
                    and bool(evidence_ref.strip())
                )
                if complete:
                    complete_clause_found = True
                    break
            if not complete_clause_found:
                incomplete.append(f"behavior_proof.{key}_complete_clause_missing")
                if not any(
                    isinstance(clause, dict)
                    and clause.get("target_input_sha256") == target_input_sha256
                    for clause in clauses
                ):
                    incomplete.append(f"behavior_proof.{key}_target_binding_mismatch")
                if not any(
                    isinstance(clause, dict)
                    and clause.get("claim") == frozen_intended_behavior
                    for clause in clauses
                ):
                    incomplete.append(f"behavior_proof.{key}_claim_mismatch")
                continue
            continue
        if status in {"n/a", "na"}:
            reason = proof.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                rationale = proof.get("rationale")
                reason = rationale if isinstance(rationale, str) else reason
            if not isinstance(reason, str) or not reason.strip():
                incomplete.append(f"behavior_proof.{key}_na_reason_empty")
            continue
        incomplete.append(f"behavior_proof.{key}_status_invalid")
    return incomplete, failures


def validate_closeout_envelope(
    ctx: VerifyContext,
    *,
    finding_ids: list[str],
) -> tuple[int, str] | None:
    """Return (exit_code, error) when envelope cannot support clean closeout.

    Never fabricates lineage. Placeholder values fail closed.

    Structural / missing / invalid envelope fields → ``EXIT_INCOMPLETE`` (or
    ``EXIT_INVALID`` for hard disposition errors alone). Explicit proof
    failures (failed tests, failed behavior proof, same-family author/reviewer)
    → ``EXIT_ACTIONABLE`` so the receipt is non-clean and never exits 0.
    """
    incomplete: list[str] = []
    proof_failures: list[str] = []
    hard_errors: list[str] = []

    if not isinstance(ctx.issue_ref, str) or _is_placeholder(ctx.issue_ref):
        incomplete.append("issue_ref_missing_or_placeholder")

    if not isinstance(ctx.scope, dict) or not ctx.scope:
        incomplete.append("scope_empty")
    else:
        # Require at least one concrete non-empty value.
        concrete = False
        for value in ctx.scope.values():
            if value is None:
                continue
            if isinstance(value, str) and _is_placeholder(value):
                continue
            if isinstance(value, (list, dict)) and not value:
                continue
            concrete = True
            break
        if not concrete:
            incomplete.append("scope_lacks_concrete_values")

    incomplete.extend(_identity_errors("author", ctx.author))
    incomplete.extend(_identity_errors("reviewer", ctx.reviewer))

    # Formal closeout requires concrete, distinct families (case-insensitive).
    author_family_ok = not any(
        e.startswith("author.family_") for e in incomplete
    )
    reviewer_family_ok = not any(
        e.startswith("reviewer.family_") for e in incomplete
    )
    if (
        author_family_ok
        and reviewer_family_ok
        and _canonical_family(ctx.author.family)
        == _canonical_family(ctx.reviewer.family)
    ):
        proof_failures.append("same_family_review")

    t_incomplete, t_failures = _tests_envelope_status(ctx.tests)
    incomplete.extend(t_incomplete)
    proof_failures.extend(t_failures)

    b_incomplete, b_failures = _behavior_proof_envelope_status(
        ctx.behavior_proof,
        target_input_sha256=ctx.input_sha256,
        frozen_intended_behavior=ctx.frozen_intended_behavior,
        isolation_attestation_validator=ctx.isolation_attestation_validator,
        target=ctx.target,
    )
    incomplete.extend(b_incomplete)
    proof_failures.extend(b_failures)

    if not isinstance(ctx.routing_lineage, dict) or not ctx.routing_lineage:
        incomplete.append("routing_lineage_empty")
    else:
        for key, value in ctx.routing_lineage.items():
            if not isinstance(key, str) or not key.strip():
                incomplete.append("routing_lineage_invalid_key")
                break
            if not isinstance(value, str) or _is_placeholder(value):
                incomplete.append(f"routing_lineage.{key}_missing_or_placeholder")

    if not ctx.expected_input_sha256 or _is_placeholder(str(ctx.expected_input_sha256)):
        incomplete.append("expected_input_sha256_required")

    finding_id_set = set(finding_ids)
    disposition_keys = set(ctx.dispositions.keys())
    unknown = sorted(disposition_keys - finding_id_set)
    missing = sorted(finding_id_set - disposition_keys)
    if unknown:
        hard_errors.append(f"disposition_unknown_ids:{','.join(unknown)}")
    if missing:
        incomplete.append(f"disposition_missing_ids:{','.join(missing)}")
    for fid in finding_ids:
        entry = ctx.dispositions.get(fid)
        if not isinstance(entry, dict):
            continue
        disp = entry.get("disposition")
        rationale = entry.get("rationale")
        if not isinstance(disp, str) or disp not in ALLOWED_DISPOSITIONS:
            hard_errors.append(f"disposition_invalid:{fid}")
        if not isinstance(rationale, str) or not rationale.strip():
            incomplete.append(f"disposition_rationale_empty:{fid}")

    if not incomplete and not proof_failures and not hard_errors:
        return None

    # Prefer incomplete when required runner fields are absent/invalid.
    if incomplete:
        return (
            EXIT_INCOMPLETE,
            "envelope_incomplete:" + ";".join(incomplete + hard_errors + proof_failures),
        )
    # Explicit failed proof / same-family → non-clean actionable (never exit 0).
    if proof_failures:
        return (
            EXIT_ACTIONABLE,
            "envelope_proof_failed:" + ";".join(proof_failures + hard_errors),
        )
    # Unknown disposition ids / invalid enums alone → invalid envelope.
    return EXIT_INVALID, "envelope_invalid:" + ";".join(hard_errors)


def _check_stale(ctx: VerifyContext) -> str | None:
    if ctx.expected_input_sha256 and ctx.expected_input_sha256 != ctx.input_sha256:
        return (
            f"stale_input_hash:expected={ctx.expected_input_sha256} "
            f"actual={ctx.input_sha256}"
        )
    if ctx.expected_head:
        if ctx.target.mode == "local":
            return "stale_head_not_applicable_to_local_mode"
        if not ctx.target.head_sha:
            return "stale_head:target_missing_head"
        if ctx.expected_head != ctx.target.head_sha:
            return (
                f"stale_head:expected={ctx.expected_head} "
                f"actual={ctx.target.head_sha}"
            )
    return None


def finding_supports_approval(finding: Mapping[str, Any]) -> bool:
    disposition = finding.get("disposition")
    rationale = finding.get("disposition_rationale")
    if (
        not isinstance(disposition, str)
        or disposition not in ALLOWED_DISPOSITIONS - {"stop_and_escalate"}
        or not isinstance(rationale, str)
        or not rationale.strip()
    ):
        return False
    outcome = finding.get("outcome")
    return outcome == "verified" or (
        disposition == "follow_up"
        and isinstance(outcome, str)
        and outcome in UNVERIFIED_FOLLOW_UP_OUTCOMES
    )


def unverified_follow_up_notes(findings: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        dict(finding) for finding in findings
        if finding.get("outcome") != "verified" and finding_supports_approval(finding)
    ]


def _classify_exit(
    payload: dict[str, Any],
    validations: list[FindingValidation],
) -> tuple[int, str]:
    """Keep findings actionable, including non-blocking findings on correct code.

    ``correct`` with findings means no finding is blocking under critical-rules
    section 8.4. The findings and their dispositions remain in the receipt;
    lifecycle acceptance checks that approval without reclassifying it as clean.
    """
    outcomes = {v.outcome for v in validations}
    if OUTCOME_MALFORMED in outcomes:
        return EXIT_INVALID, EXIT_NAMES[EXIT_INVALID]
    bad_evidence = outcomes & UNVERIFIED_FOLLOW_UP_OUTCOMES
    approved_follow_ups = payload["overall"]["correctness"] == "correct" and all(
        finding_supports_approval(validation.to_dict()) for validation in validations
    )
    if bad_evidence and not approved_follow_ups:
        return EXIT_UNVERIFIABLE, EXIT_NAMES[EXIT_UNVERIFIABLE]

    overall = payload["overall"]
    correctness = overall["correctness"]
    findings = payload["findings"]
    if correctness == "uncertain" and not findings:
        return EXIT_INCOMPLETE, EXIT_NAMES[EXIT_INCOMPLETE]
    if correctness == "incorrect" or findings:
        return EXIT_ACTIONABLE, EXIT_NAMES[EXIT_ACTIONABLE]
    if correctness == "correct" and not findings:
        return EXIT_CLEAN, EXIT_NAMES[EXIT_CLEAN]
    # Findings remain actionable even when the reviewer judges them non-blocking.
    return EXIT_ACTIONABLE, EXIT_NAMES[EXIT_ACTIONABLE]


def build_receipt(
    ctx: VerifyContext,
    *,
    payload: dict[str, Any] | None,
    validations: list[FindingValidation],
    exit_code: int,
    final_disposition: str,
    error: str | None = None,
) -> dict[str, Any]:
    """Build a runner receipt. Never fabricates routing lineage or identities."""
    target = ctx.target
    receipt: dict[str, Any] = {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "issue_ref": ctx.issue_ref,
        "scope": ctx.scope,
        "author": ctx.author.to_dict(),
        "reviewer": ctx.reviewer.to_dict(),
        "target": {
            "mode": target.mode,
            "base_sha": target.base_sha,
            "head_sha": target.head_sha,
            "changed_paths": list(target.changed_paths),
            "non_test_loc": target.non_test_loc,
            "clean_tree": target.clean_tree,
            "description": target.description,
            # Target-input fingerprint of the validated review surface.
            "input_sha256": ctx.input_sha256,
        },
        "reviewer_output_sha256": ctx.reviewer_output_sha256,
        "findings": [v.to_dict() for v in validations],
        "unverified_follow_up_notes": unverified_follow_up_notes([v.to_dict() for v in validations]),
        "tests": ctx.tests,
        "behavior_proof": _render_behavior_proof(ctx.behavior_proof),
        "final_disposition": final_disposition,
        "exit_code": exit_code,
        "error": error,
        # Explicit runner-supplied lineage only — empty when not provided.
        "routing_lineage": dict(ctx.routing_lineage),
    }
    if payload is not None:
        receipt["reviewer_payload"] = {
            "schema_version": payload.get("schema_version"),
            "overall": payload.get("overall"),
            "finding_ids": [f["id"] for f in payload.get("findings", [])],
        }
    return receipt


def build_ukrainian_behavior_receipt(
    *,
    behavior_proof: dict[str, Any],
    frozen_intended_behavior: str,
    comments: Sequence[Mapping[str, Any]],
    authenticated_login: str,
    head_sha: str,
    author_attributions: Sequence[Mapping[str, str]],
    target: Mapping[str, Any],
    input_sha256: str,
    issue_ref: str,
    scope: Mapping[str, Any],
    tests: Mapping[str, Any],
    isolation_attestation_validator: Callable[[dict[str, Any], ReviewTarget], bool] | None = None,
    review_target: ReviewTarget | None = None,
) -> dict[str, Any]:
    """Receipt for a frozen ukrainian proof carrier.

    Reviewer identity is the recorded seat chunks. Caller reviewer flags and
    code-review findings are not inputs. The singular reviewer key is omitted.
    """
    from lu_machinery.orchestration.integration_sweep import contributing_ukrainian_chunks

    provenance = contributing_ukrainian_chunks(
        comments,
        head_sha,
        authenticated_login,
        learner_content=True,
    )
    if provenance["refused"]:
        raise ContractError(
            f"ukrainian_seat_quorum_refused:{provenance['refused']}",
            exit_code=EXIT_INCOMPLETE,
        )
    by_model: dict[str, str] = {}
    for item in author_attributions:
        model = str(item.get("model") or "")
        harness = str(item.get("harness") or "")
        if not model or not harness or _is_placeholder(model) or _is_placeholder(harness):
            raise ContractError("author_attribution_unresolved", exit_code=EXIT_INCOMPLETE)
        previous = by_model.get(model)
        if previous is not None and previous != harness:
            raise ContractError("author_attribution_conflict", exit_code=EXIT_INCOMPLETE)
        by_model[model] = harness
    if tuple(sorted(by_model)) != tuple(provenance["author_models"]):
        raise ContractError("author_attribution_conflict", exit_code=EXIT_INCOMPLETE)
    incomplete, failures = _tests_envelope_status(dict(tests))
    if incomplete or failures:
        raise ContractError("tests_envelope_invalid", exit_code=EXIT_INCOMPLETE)
    proof_target = review_target or ReviewTarget(
        mode=str(target.get("mode") or "local"),
        base_sha=target.get("base_sha"),
        head_sha=target.get("head_sha"),
        changed_paths=tuple(target.get("changed_paths") or ()),
        non_test_loc=int(target.get("non_test_loc") or 0),
        clean_tree=bool(target.get("clean_tree")),
        description=str(target.get("description") or "ukrainian behavior proof"),
    )
    proof_incomplete, proof_failures = _behavior_proof_envelope_status(
        behavior_proof,
        target_input_sha256=input_sha256,
        frozen_intended_behavior=frozen_intended_behavior,
        isolation_attestation_validator=isolation_attestation_validator,
        target=proof_target,
    )
    if proof_incomplete or proof_failures:
        raise ContractError(
            "behavior_proof_invalid:" + ",".join([*proof_incomplete, *proof_failures]),
            exit_code=EXIT_INCOMPLETE,
        )
    author_models = list(provenance["author_models"])
    author_families = list(provenance["author_families"])
    harnesses = sorted(set(by_model.values()))
    author: dict[str, Any] = {
        "models": author_models,
        "families": author_families,
        "harnesses": harnesses,
        "selection_reason": "implementation-author",
        "selection_reason_source": "commit-x-agent",
    }
    if len(author_models) == 1 and len(author_families) == 1 and len(harnesses) == 1:
        author["model"] = author_models[0]
        author["family"] = author_families[0]
        author["harness"] = harnesses[0]
    seats = [dict(seat) for seat in provenance["seats"]]
    seat_names = [f"{seat['family']}:{chunk['model']}" for seat in seats for chunk in seat["chunks"]]
    return {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "review_profile": "ukrainian",
        "issue_ref": issue_ref,
        "scope": dict(scope),
        "author": author,
        "ukrainian_seat_verdicts": seats,
        "target": {
            "mode": proof_target.mode,
            "base_sha": proof_target.base_sha,
            "head_sha": head_sha,
            "changed_paths": list(proof_target.changed_paths),
            "non_test_loc": proof_target.non_test_loc,
            "clean_tree": proof_target.clean_tree,
            "description": proof_target.description,
            "input_sha256": input_sha256,
        },
        "tests": dict(tests),
        "behavior_proof": _render_behavior_proof(behavior_proof),
        "final_disposition": "clean",
        "exit_code": EXIT_CLEAN,
        "error": None,
        "routing_lineage": {
            "implementation_agents": ",".join(author_models),
            "accountable_seats": ",".join(seat_names),
        },
    }

def _render_behavior_proof(behavior_proof: dict[str, Any]) -> dict[str, Any]:
    """Make declared-but-unenforced source-blind proof explicit in receipts."""
    rendered = deepcopy(behavior_proof)
    source_blind = rendered.get("source_blind")
    if isinstance(source_blind, dict) and source_blind.get("blind_enforced") is False:
        source_blind["blind_enforcement"] = "declared-blind/unenforced"
    return rendered


def verify_review(
    raw_input: str,
    ctx: VerifyContext,
    *,
    schema: dict[str, Any] | None = None,
) -> VerifyResult:
    """Full pipeline: target fingerprint → parse → schema → evidence → receipt."""
    reviewer_output_sha = sha256_text(raw_input)
    ctx.reviewer_output_sha256 = reviewer_output_sha

    try:
        target_fp = compute_target_input_fingerprint(ctx.repo_root, ctx.target)
    except EvidenceError as exc:
        err = f"target_fingerprint_unavailable:{exc}"
        ctx.input_sha256 = ""
        receipt = build_receipt(
            ctx,
            payload=None,
            validations=[],
            exit_code=EXIT_UNVERIFIABLE,
            final_disposition=EXIT_NAMES[EXIT_UNVERIFIABLE],
            error=err,
        )
        return VerifyResult(
            exit_code=EXIT_UNVERIFIABLE,
            final_disposition=EXIT_NAMES[EXIT_UNVERIFIABLE],
            payload=None,
            validations=[],
            receipt=receipt,
            error=err,
        )

    ctx.input_sha256 = target_fp

    stale = _check_stale(ctx)
    if stale:
        receipt = build_receipt(
            ctx,
            payload=None,
            validations=[],
            exit_code=EXIT_STALE,
            final_disposition=EXIT_NAMES[EXIT_STALE],
            error=stale,
        )
        return VerifyResult(
            exit_code=EXIT_STALE,
            final_disposition=EXIT_NAMES[EXIT_STALE],
            payload=None,
            validations=[],
            receipt=receipt,
            error=stale,
        )

    try:
        payload = parse_reviewer_json(raw_input)
        payload = validate_reviewer_payload(payload, schema=schema)
    except ContractError as exc:
        receipt = build_receipt(
            ctx,
            payload=None,
            validations=[],
            exit_code=exc.exit_code,
            final_disposition=EXIT_NAMES.get(exc.exit_code, "invalid"),
            error=str(exc),
        )
        return VerifyResult(
            exit_code=exc.exit_code,
            final_disposition=EXIT_NAMES.get(exc.exit_code, "invalid"),
            payload=None,
            validations=[],
            receipt=receipt,
            error=str(exc),
        )

    findings = sort_findings_deterministically(list(payload["findings"]))
    payload = {**payload, "findings": findings}

    try:
        line_map = changed_lines_map(ctx.repo_root, ctx.target)
    except Exception as exc:  # fail closed
        err = f"changed_lines_unavailable:{exc}"
        receipt = build_receipt(
            ctx,
            payload=payload,
            validations=[],
            exit_code=EXIT_UNVERIFIABLE,
            final_disposition=EXIT_NAMES[EXIT_UNVERIFIABLE],
            error=err,
        )
        return VerifyResult(
            exit_code=EXIT_UNVERIFIABLE,
            final_disposition=EXIT_NAMES[EXIT_UNVERIFIABLE],
            payload=payload,
            validations=[],
            receipt=receipt,
            error=err,
        )

    validations: list[FindingValidation] = []
    for finding in findings:
        disp = ctx.dispositions.get(finding["id"], {})
        rationale = disp.get("rationale") if isinstance(disp, dict) else None
        check: EvidenceCheckResult = verify_finding_evidence(
            finding,
            repo_root=ctx.repo_root,
            target=ctx.target,
            changed_lines=line_map,
            allow_unchanged_follow_up=(
                isinstance(disp, dict)
                and disp.get("disposition") == "follow_up"
                and isinstance(rationale, str)
                and bool(rationale.strip())
            ),
        )
        validations.append(
            FindingValidation(
                id=finding["id"],
                outcome=check.outcome,
                matched_line=check.matched_line,
                matched_text=check.matched_text,
                detail=check.detail,
                disposition=disp.get("disposition") if isinstance(disp, dict) else None,
                disposition_rationale=disp.get("rationale") if isinstance(disp, dict) else None,
            )
        )

    exit_code, final_disposition = _classify_exit(payload, validations)
    error: str | None = None

    # Clean/actionable require complete provenance + expected target fingerprint.
    if exit_code in (EXIT_CLEAN, EXIT_ACTIONABLE):
        envelope = validate_closeout_envelope(
            ctx,
            finding_ids=[f["id"] for f in findings],
        )
        if envelope is not None:
            exit_code, error = envelope
            final_disposition = EXIT_NAMES[exit_code]

    receipt = build_receipt(
        ctx,
        payload=payload,
        validations=validations,
        exit_code=exit_code,
        final_disposition=final_disposition,
        error=error,
    )
    return VerifyResult(
        exit_code=exit_code,
        final_disposition=final_disposition,
        payload=payload,
        validations=validations,
        receipt=receipt,
        error=error,
    )


# A chunked Ukrainian review. The tool builds the packet; the reviewer returns judgments only.
PACKET_SCHEMA = "ukrainian-item-packet.v1"
JUDGMENT_SCHEMA = "ukrainian-item-judgments.v1"
JUDGMENT_FENCE = "ukrainian-item-judgments"
MAX_CHUNK_ROWS = 250
_JUDGMENT_KEYS = frozenset({"id", "verdict", "finding", "sources"})
_UKRAINIAN_JUDGMENT_KEYS = frozenset({"id", "verdict", "finding", "sources", "evidence", "_approval_void"})
_QUOTE_KEYS = frozenset({"quote", "quotes"})
_JUDGMENT_VERDICT = {
    "APPROVE": "APPROVED",
    "APPROVED": "APPROVED",
    "REQUEST_CHANGES": "CHANGES_REQUESTED",
    "CHANGES_REQUESTED": "CHANGES_REQUESTED",
    "BLOCKED": "BLOCKED",
    "unknown": "UNKNOWN",
    "UNKNOWN": "UNKNOWN",
}


@dataclass(frozen=True)
class ClaimsValidationResult:
    claims_total: int
    claims_unsupported: int
    unknown_items: int
    dropped_claims: tuple[dict[str, Any], ...]


# A Sources tool name cites a source; any other identifier with a tool-like prefix (a file or function name
# such as ``verify_pilot``) does not. Names come from the server's declarations, and a ``_``-separated
# extension of one (``verify_stress_result``) still cites it.
_TOOL_NAME_PREFIX = re.compile(r"(?:verify|query|search|inspect|check|translate|vet|get)_\w+")

def _cited_fact() -> re.Pattern[str]:
    """The cited-fact pattern for the configured product checkout's Sources server (C-4843).

    ``sources_tool_sets`` resolves the product-owned server at the call; an unselectable product
    root raises ``ProductRootError`` and an unreadable declaration propagates.
    """
    return _cited_fact_for(*sources_tool_sets())


# Linear-time Ukrainian gloss scanner (LU #13731): find each maximal Cyrillic token once
# (including combining stress marks U+0300/U+0301 and typographic hyphens U+2010/U+2011)
# and inspect only bounded context around its edges, avoiding quadratic backtracking.
_UKR_LETTER = r"[\u0400-\u04ff][\u0300\u0301]*"
_UKR_TOKEN_RE = re.compile(rf"(?:{_UKR_LETTER})+(?:['’ʼ\-\u2010\u2011](?:{_UKR_LETTER})+)*")
_GLOSS_BEFORE_RE = re.compile(
    r"\b(?:gloss(?:ed|es)?|translation|meaning|definition|значенн\w*|переклад\w*)\b[^.!?;,\n]*\Z",
    re.IGNORECASE,
)
_GLOSS_AFTER_RE = re.compile(
    r"\A(?:(?:(?:[^.!?;,\n]{0,19}[^.!?;,\n\s])?|,\s*which)\s+"
    r"(?:means|mean|(?:is\s+)?glossed\s+as|translates?\s+(?:as|to|into)|(?:is\s+)?defined\s+as|означає|перекладається)\b|"
    r"[\"'»”’`*_]*\s*(?:"
    # Each parenthetical body ends on a non-whitespace character, so the single ``\s*`` before
    # ``)`` owns every trailing space, tab, newline or no-break space without overlapping it.
    r"\(\s*(?:"
    r"['\"«„‘][^'\"»”’\n]{1,60}['\"»”’]|"
    r"[A-Za-z][a-z](?:[A-Za-z ,'-]{0,39}[A-Za-z,'-])?|"
    r"[\u0400-\u04ff](?:[\u0400-\u04ff\u0300\u0301 ,’ʼ'\-\u2010\u2011]{0,47}"
    r"[\u0400-\u04ff\u0300\u0301,’ʼ'\-\u2010\u2011])?"
    r")\s*\)|"
    r"[—–=:]\s*['\"«„‘][^'\"»”’\n]{1,60}['\"»”’]|"
    r"[—–=]\s*(?:[A-Za-z][a-z][A-Za-z ,'-]{0,40}|[\u0400-\u04ff][\u0400-\u04ff\u0300\u0301 ,’ʼ'\-\u2010\u2011]{0,48})))",
    re.IGNORECASE,
)
_GLOSS_LEFT_WINDOW = 40
_GLOSS_RIGHT_WINDOW = 80
# Lowercase authority names passed as a CLI flag value (e.g. ``--not-checked-when-unavailable vesum``)
# are command arguments, not source citations; explicit attribution in prose stays case-insensitive.
# Matched in a single non-overlapping linear pass so repeated hyphen runs cannot backtrack quadratically.
_CLI_FLAG_TOKEN_RE = re.compile(r"--[a-z0-9][a-z0-9-]*")
_CLI_FLAG_AUTHORITY_VALUES = ("vesum", "ulif", "puls", "esum", "grac", "cefr")
_WORD_CHAR_RE = re.compile(r"\w")


def _scrub_cli_flag_authorities(text: str) -> str:
    """Blank ``--flag vesum`` / ``--flag=vesum`` CLI arguments in linear time, keeping every offset."""
    length = len(text)
    parts: list[str] = []
    last_end = 0
    for match in _CLI_FLAG_TOKEN_RE.finditer(text):
        start, end = match.span()
        if start < last_end:
            continue
        if start > 0 and (text[start - 1] == "-" or _WORD_CHAR_RE.match(text[start - 1])):
            continue
        pos = end
        if pos < length and text[pos] == "=":
            pos += 1
        elif pos < length and text[pos] in " \t":
            while pos < length and text[pos] in " \t":
                pos += 1
        else:
            continue
        for name in _CLI_FLAG_AUTHORITY_VALUES:
            name_end = pos + len(name)
            if text.startswith(name, pos) and (
                name_end == length or not _WORD_CHAR_RE.match(text[name_end])
            ):
                parts.append(text[last_end:start])
                parts.append(" " * (name_end - start))
                last_end = name_end
                break
    if last_end == 0:
        return text
    parts.append(text[last_end:])
    return "".join(parts)


def _ukrainian_gloss_spans(text: str) -> Iterator[tuple[int, int]]:
    """Spans pairing a Cyrillic word with a gloss within a bounded local window."""
    length = len(text)
    for match in _UKR_TOKEN_RE.finditer(text):
        start, end = match.span()
        window = max(0, start - _GLOSS_LEFT_WINDOW)
        if before := _GLOSS_BEFORE_RE.search(text[window:start]):
            yield window + before.start(), end
        if after := _GLOSS_AFTER_RE.search(text[end : min(length, end + _GLOSS_RIGHT_WINDOW)]):
            yield start, end + after.end()


def _has_ukrainian_gloss(text: str) -> bool:
    """Whether ``text`` pairs a Cyrillic word with a gloss within a bounded local window."""
    return next(_ukrainian_gloss_spans(text), None) is not None


def _has_cited_fact(text: str) -> bool:
    """Whether ``text`` names a source authority/tool/citation or pairs a Ukrainian word with a gloss."""
    scrubbed = _scrub_cli_flag_authorities(text)
    return bool(_cited_fact().search(scrubbed)) or _has_ukrainian_gloss(text)


def _cited_fact_spans(text: str) -> list[tuple[int, int]]:
    """Every source citation and word-gloss pairing in ``text``, by offset, in start order."""
    scrubbed = _scrub_cli_flag_authorities(text)
    return sorted([match.span() for match in _cited_fact().finditer(scrubbed)] + list(_ukrainian_gloss_spans(text)))


@lru_cache(maxsize=1)
def _cited_fact_for(readers: tuple[str, ...], writers: tuple[str, ...]) -> re.Pattern[str]:
    """Compile once per tool partition, so a different server gives its own pattern."""
    tools = sorted((name for name in (*readers, *writers) if _TOOL_NAME_PREFIX.fullmatch(name)), key=lambda n: (-len(n), n))
    if not tools:
        raise ValueError("sources_tool_names_empty")
    return re.compile(
        r"\b(?:VESUM|ULIF|PULS|SUM-\d+|ESUM|GRAC|CEFR|Pravopys|Zabolotnyi|Bolshakova|Prystinska|"
        r"Antonenko|Grinchenko|Wikipedia|slovnyk|"
        r"(?:" + "|".join(map(re.escape, tools)) + r")(?:_\w*)?|rule\s+\d+|"
        r"(?:noun|adj|verb|adv|numr|pron|prep|conj|part|intj|predic|insert|onomat|noninfl)(?::\w+)+|"
        r"(?:sources?|citations?|references?)\s*[:=]\s*\S|mcp\w*sources\w*|pages?\s+\d+|"
        r"soft[ -]group|hard[ -]group)\b|(?<![\w/-])pp?\.\s*\d+\b|§\s*\d+\b|"
        r"\b(?:правопис\w*|ВЕСУМ|УЛІФ|(?-i:СУМ)(?:-\d+)?|сум-\d+|ЕСУМ|ВТС|Вікіпеді\w*|"
        r"Грінченк\w*|Антоненк\w*|Заболотн\w*|Большаков\w*|Пристінськ\w*|"
        r"Горох\w*|Караванськ\w*|словник\w*|сторінк\w*|правил(?:о|а|у|і|ом|ам|ах|ами)?|тег\w*|(?:с|стор)\.\s*\d+)\b",
        re.IGNORECASE,
    )


# A claim unit in prose ends at a blank line or before a new list item (``- ``, ``* ``, ``(2) ``, ``3. ``).
# Both start at a line break, and a sentence end starts at its stop, so each scan is linear.
_UNIT_BREAK = re.compile(r"\n[ \t\r]*(?:\n[ \t\r\n]*|(?=(?:[-*\u2022]|\(?\d{1,3}[.)])[ \t]))")
_SENTENCE_END = re.compile(r"[.!?][\"'»”’)\]]*[ \t\r\n]+")


def _split_outside_citations(text: str, boundary: re.Pattern[str]) -> Iterator[str]:
    """Split ``text`` after each ``boundary`` match that falls outside every citation and word-gloss span."""
    spans = _cited_fact_spans(text)
    covered = 0  # The furthest span end among spans starting before the current boundary.
    index = 0
    start = 0
    for match in boundary.finditer(text):
        while index < len(spans) and spans[index][0] < match.end():
            covered = max(covered, spans[index][1])
            index += 1
        if covered > match.start():
            continue
        yield text[start:match.end()]
        start = match.end()
    yield text[start:]


# A note on code, CI or tests starts its paragraph or list item with one of these labels (#3003).
_NOTE_LABEL = re.compile(r"(?:Code|CI|Tests):[ \t]")
# The bullet is escaped: with a literal U+2022 here the pinned Semgrep cannot parse this file.
_LIST_MARKER = re.compile(r"[ \t\r\n]*(?:[-*\u2022]|\(?\d{1,3}[.)])[ \t]+")
# Any Cyrillic letter, which every Ukrainian word token holds.
_CYRILLIC_LETTER = re.compile(r"[\u0400-\u04ff]")


def _unit_body(unit: str) -> str:
    """A paragraph or list item without its leading list marker."""
    marker = _LIST_MARKER.match(unit)
    return unit[marker.end():] if marker else unit


# The operational facts a note may state, and nothing else (#3003 review F8): counts of tests, asserts,
# commits or files in a state, or the status of a code span, run, job, CI Gate, head or commit.
_NOTE_SHA = r"`?[0-9a-f]{7,40}`?"
_NOTE_COUNT = (
    r"\d+(?:[ ](?:tests?|asserts?|assertions?|commits?|files?|lines?|checks?|jobs?|cases?|findings?))?"
    r"[ ](?:passed|failed|skipped|errored|added|removed|changed|unchanged)"
)
_NOTE_SUBJECT = (
    rf"(?:`[^`\s]+`|(?:[Mm]erge-group[ ])?(?:[Rr]un|[Jj]ob)[ ]\d+|(?:[Tt]he[ ])?CI(?:[ ]Gate)?"
    rf"|(?:[Hh]ead|[Cc]ommit)[ ]{_NOTE_SHA})"
)
_NOTE_STATUS = r"(?:passed|failed|succeeded|is[ ](?:green|red|pending|unchanged)|was[ ](?:cancelled|added|removed|changed))"
_NOTE_FACT = re.compile(rf"(?:{_NOTE_COUNT}|{_NOTE_SUBJECT}[ ]{_NOTE_STATUS})(?:[ ](?:on|at|since)[ ]{_NOTE_SHA})?")
# Facts end at a period or semicolon, or are listed with commas and "and".
_NOTE_FACT_END = re.compile(r"[.;](?:[ ]|\Z)|,[ ](?:and[ ])?|[ ]and[ ]")


def _labelled_note(unit: str) -> bool:
    """A note on code, CI or tests: it starts with a label, names no source term, holds no Ukrainian word, and
    each of its sentences states one operational fact form (#3003 review F8). Other labelled text is prose.
    """
    body = _unit_body(unit).lstrip()
    label = _NOTE_LABEL.match(body)
    if label is None or _has_cited_fact(unit) or _CYRILLIC_LETTER.search(unit):
        return False
    facts = [fact for fact in _NOTE_FACT_END.split(" ".join(body[label.end():].split())) if fact]
    return bool(facts) and all(_NOTE_FACT.fullmatch(fact) for fact in facts)


def _cited_fact_clauses(text: str, *, sources: bool) -> list[tuple[str, tuple[str, ...]]]:
    """Uncited pedagogy is free prose; cited facts must be extractive, never inferred.

    Returns each cited clause with its claim parts. A ``sources`` value is a list of semicolon-separated
    excerpts, each its own part. Other prose first drops each labelled note on code, CI or tests (#3003);
    a semicolon clause that cites a source is then one claim whose parts are its paragraphs, list items
    (without their markers) and sentences. Only these later splits avoid citations and word-gloss pairings.
    """
    def kept_part(part: str) -> bool:
        return part.strip().casefold() not in {"", "none", "n/a", "no sources"}

    if sources:
        return [(clause.strip(), (clause.strip(),)) for clause in text.split(";") if kept_part(clause)]
    kept = "".join(unit for unit in _split_outside_citations(text, _UNIT_BREAK) if not _labelled_note(unit))
    groups = []
    for clause in kept.split(";"):
        if not _has_cited_fact(clause):
            continue
        parts = tuple(
            part.strip()
            for unit in _split_outside_citations(clause, _UNIT_BREAK)
            for part in _split_outside_citations(_unit_body(unit), _SENTENCE_END)
            if kept_part(part)
        )
        if parts:
            groups.append((clause.strip(), parts))
    return groups


# A raw line break with the spaces and tabs around it (a wrapped line, JSON indentation) counts as one space.
_LINE_BREAK = re.compile(r"(?<![ \t])[ \t]*(?:\r\n|\r|\n)[ \t\r\n]*")
# Valid JSON string literal (linear-time, disjoint branches).
_JSON_STRING_LITERAL_RE = re.compile(r'"(?:[^"\\\r\n]|\\.)*"')
# A claim containing a JSON member key and colon (``"pos":``, ``"pos": "noun"``, ``"вода": []``,
# ``"":``, or line-wrapped ``"pos":\n  "noun"``) must match actual JSON structure (raw or
# Unicode-unescaped), never text hidden inside a decoded JSON string value (#1867, #3003 F4).
_JSON_MEMBER_FRAGMENT_RE = re.compile(r'"(?:[^"\\\r\n]|\\.)*"[ \t\r\n]*:')


def _decode_json_unicode_escapes(text: str) -> str | None:
    """Decode ``\\uXXXX`` escapes inside JSON string literals while keeping JSON syntax escapes intact.

    ``\\"``, ``\\\\``, ``\\n``, ``\\t`` and control escapes stay escaped (including ``\\u0022`` -> ``\\"``),
    so a decoded string literal can never forge a JSON field boundary or alter surrounding spacing.
    Returns ``None`` when ``text`` contains no decodable ``\\u`` escape.
    """
    if "\\u" not in text:
        return None
    changed = False

    def _replace(match: re.Match[str]) -> str:
        nonlocal changed
        raw = match.group(0)
        if "\\u" not in raw:
            return raw
        try:
            decoded = json_depth.loads(raw, max_depth=_JSON_MAX_DEPTH)
        except (ValueError, RecursionError):
            return raw
        if not isinstance(decoded, str):
            return raw
        try:
            decoded.encode("utf-8")
        except UnicodeEncodeError:
            return raw
        rendered = json.dumps(decoded, ensure_ascii=False)
        if rendered != raw:
            changed = True
        return rendered

    updated = _JSON_STRING_LITERAL_RE.sub(_replace, text)
    return updated if changed else None


class _ClaimMatcher:
    """Whether captured output supports an excerpt (#1867, #3003). Cached views live for one validation only.

    The excerpt must occur in the output as written, except that a raw line break and the indentation around it
    count as one space on either side. For JSON-serialized captured output, ``\\uXXXX`` escapes inside JSON
    string literals are decoded while preserving JSON structure and spacing, and non-member excerpts may also
    match inside a single decoded JSON string value (unescaping ``\\"`` and ``\\\\``) without joining across
    fields or calls. A cited excerpt, as written or folded, needs no word character on either side of the
    match. A number at either end of the excerpt must be a whole number in the output.
    """

    def __init__(self) -> None:
        self._folded: dict[str, str] = {}
        self._unicode_views: dict[str, str | None] = {}
        self._json_values: dict[str, tuple[str, ...]] = {}

    def _fold(self, text: str) -> str:
        if text not in self._folded:
            self._folded[text] = _LINE_BREAK.sub(" ", text)
        return self._folded[text]

    def _unicode_view(self, text: str) -> str | None:
        if text not in self._unicode_views:
            self._unicode_views[text] = _decode_json_unicode_escapes(text)
        return self._unicode_views[text]

    def _json_string_values(self, text: str) -> tuple[str, ...]:
        if text not in self._json_values:
            self._json_values[text] = tuple(dict.fromkeys(_json_text_block_values(text)))
        return self._json_values[text]

    def _matches_one(self, claim: str, output: str, *, cited: bool) -> bool:
        for needle, haystack in ((claim, output), (_LINE_BREAK.sub(" ", claim), self._fold(output))):
            if not needle.strip():
                continue
            pattern = re.escape(needle)
            if cited or _has_cited_fact(needle):
                pattern = r"(?<!\w)" + pattern + r"(?!\w)"
            if needle[0].isdigit():
                pattern = r"(?<!\d)(?<!\d[.,])" + pattern
            if needle[-1].isdigit():
                pattern += r"(?![.,]?\d)"
            # A quote may include the input if it also quotes the answer; a bare number is
            # no answer. Keep offsets identical across the original and the masked text.
            parts = haystack.split(_ECHO_MARK)
            visible = "".join(part if i % 2 == 0 else _ECHO_MARK * len(part) for i, part in enumerate(parts))
            for match in re.finditer(pattern, "".join(parts)):
                excerpt = visible[match.start():match.end()]
                if _ECHO_MARK not in excerpt or set(re.findall(r"\b[^\W\d]\w*", excerpt.casefold())) - _INPUT_LABELS:
                    return True
        return False

    def __call__(self, claim: str, output: str, *, always_bounded: bool = True) -> bool:
        if _ECHO_MARK in claim:
            return False
        cited = always_bounded or _has_cited_fact(claim)
        if self._matches_one(claim, output, cited=cited):
            return True
        unicode_view = self._unicode_view(output)
        if unicode_view is not None and self._matches_one(claim, unicode_view, cited=cited):
            return True
        if _JSON_MEMBER_FRAGMENT_RE.search(claim) is None:
            for value in self._json_string_values(output):
                if self._matches_one(claim, value, cited=cited):
                    return True
        return False


# A prose sentence that reports a Sources result in its own words (#3003). It is supported only when the
# whole sentence parses as one or more of these tool segments and each segment's outcome holds in the
# successful calls of that tool, read from each call's own JSON result. Anything else needs an excerpt.
_RESULT_WORD = r"(?:[\u0400-\u04ff][\u0300\u0301]*)+(?:['’ʼ\-\u2010\u2011](?:[\u0400-\u04ff][\u0300\u0301]*)+)*"
_RESULT_WORDS = rf"{_RESULT_WORD}(?:(?:,[ \t]+|,?[ \t]+and[ \t]+){_RESULT_WORD})*"
_RESULT_TOOL = re.compile(r"\b(?:verify|query|search|inspect|check|translate|vet|get)_\w+")
_RESULT_THEM = r"(?:any|all|each)[ \t]+of[ \t]+them"
_RESULT_GRAMMAR = {
    "verify_words": re.compile(rf"verify_words[ \t]+found[ \t]+(?P<words>{_RESULT_WORDS})"),
    "check_russian_shadow": re.compile(
        rf"check_russian_shadow[ \t]+returned[ \t]+no[ \t]+(?:Russian[ \t]+)?match(?:es)?[ \t]+for[ \t]+"
        rf"(?:(?P<words>{_RESULT_WORDS})|(?P<them>{_RESULT_THEM}))"
    ),
    # The claim covers every check_text call and takes no scope: a phrase or quote after it needs an excerpt.
    "check_text": re.compile(r"check_text[ \t]+returned[ \t]+no[ \t]+problems(?P<suspicions>[ \t]+or[ \t]+suspicions)?"),
}
_RESULT_SEGMENT_END = re.compile(r"(?:,[ \t]+and|,)[ \t]*\Z")


def _result_word_key(word: str) -> str:
    """One spelling of a Ukrainian word for lookup: no stress marks, NFC, one apostrophe, casefolded.

    Stress marks are removed after decomposition: under NFC a stressed ``г`` or ``к`` composes into
    another letter (U+0453, U+045C) that no longer carries a mark to remove.
    """
    folded = unicodedata.normalize("NFD", word).replace("\u0301", "").replace("\u0300", "")
    return unicodedata.normalize("NFC", folded).replace("’", "'").replace("ʼ", "'").casefold()


def _result_views(event: Mapping[str, Any], key: str) -> list[Mapping[str, Any]]:
    """The JSON objects of this one call that carry ``key``, at the top level or in its ``result``.

    A relay event keeps the call's top-level JSON text blocks and ``structuredContent`` apart from the
    flattened excerpts; a single text result is read as JSON once. A JSON string nested inside a result is
    never read as another result.
    """
    views = event.get("structured")
    if views is None:
        text = event.get("result")
        views = ()
        if isinstance(text, str) and text.lstrip(" \t\r\n").startswith("{"):
            try:
                views = (json_depth.loads(text, max_depth=_JSON_MAX_DEPTH),)
            except (ValueError, RecursionError):
                views = ()
    found = []
    for view in views if isinstance(views, (list, tuple)) else ():
        if not isinstance(view, Mapping):
            continue
        nested = view.get("result")
        holder = view if key in view else nested if isinstance(nested, Mapping) and key in nested else None
        if holder is not None:
            found.append(holder)
    return found


# The text of a verify_words answer. AGY keeps only this text of a call, without the structured result.
_VERIFY_WORDS_TEXT = re.compile(
    r"\s*(?:\d+ analys[ie]s [^\n]*\n+)?(?:Batch verification: \d+ words\n+)?Found: \d+/\d+\n+(?P<lines>.+)", re.DOTALL,
)
_VERIFY_WORDS_LINE = re.compile(r"- \*\*(?P<word>[^*\n]+)\*\* — (?P<found>FOUND|NOT FOUND)(?: \([^\n]*)?")


def _verify_words_views(call: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """A verify_words call's word results: its JSON, or else the word list in its text (#3003).

    The text repeats each word that was sent, so a word written to look like a result line could add one. The list
    counts only when its words are exactly the words of the call; otherwise the view is unreadable and refuses.
    """
    views = _result_views(call, "matches")
    if views:
        return views
    raw = call.get("result")
    texts = (raw,) if isinstance(raw, str) else raw if isinstance(raw, tuple) else ()
    text = next((part for part in texts if isinstance(part, str) and _VERIFY_WORDS_TEXT.fullmatch(part)), None)
    answer = _VERIFY_WORDS_TEXT.fullmatch(text) if text is not None else None
    if answer is None or text is None:
        return views
    rows = [_VERIFY_WORDS_LINE.fullmatch(line) for line in answer["lines"].rstrip().split("\n")]
    args = _result_arguments(call.get("arguments"))
    sent = args.get("words") if isinstance(args, Mapping) else None
    listed = [(_result_word_key(row["word"].strip()), row["found"] == "FOUND") for row in rows if row]
    if len(listed) != len(rows) or not isinstance(sent, list) or {word for word, _ in listed} != {
        _result_word_key(str(word).strip()) for word in sent
    }:
        return [{"matches": None}]
    return [{"words": [word], "matches": {word: [text] if found else []}} for word, found in listed]


def _result_segment_holds(
    tool: str, match: re.Match[str], cited: list[str], calls: Sequence[Mapping[str, Any]],
) -> bool:
    # A truncated or unreadable offloaded call of this tool can hide a miss or problem: fail closed (#3003).
    if any(call.get("output_truncated_or_offloaded") for call in calls):
        return False
    groups = match.groupdict()
    keys = [_result_word_key(word) for word in re.findall(_RESULT_WORD, groups.get("words") or "")]
    if tool == "verify_words":
        for key in keys:
            outcomes = []
            for call in calls:
                for view in _verify_words_views(call):
                    matches = view["matches"]
                    # The result lists every word it checked; a provider stream can cut the arguments (review F15).
                    args = _result_arguments(call.get("arguments"))
                    fallback_words = args.get("words") if isinstance(args, Mapping) else None
                    words = view.get("words", fallback_words)
                    if not isinstance(matches, Mapping) or not isinstance(words, list) or not all(
                        isinstance(word, str) for word in words
                    ):
                        return False
                    asked = any(_result_word_key(word) == key for word in words)
                    analyses = [value for name, value in matches.items() if _result_word_key(str(name)) == key]
                    if analyses or asked:
                        outcomes.append(any(isinstance(value, list) and value for value in analyses))
            # Found by at least one call, and no call that checked it failed to find it.
            if not outcomes or not all(outcomes):
                return False
        cited.extend(keys)
        return bool(keys)
    if tool == "check_russian_shadow":
        if groups.get("them"):
            keys = list(cited)
        if not keys:
            return False
        for key in keys:
            verdicts = [
                view["matches_russian"]
                for call in calls
                if isinstance((args := _result_arguments(call.get("arguments"))), Mapping)
                and isinstance(args.get("word"), str)
                and _result_word_key(args["word"]) == key
                for view in _result_views(call, "matches_russian")
            ]
            if not verdicts or any(verdict is not False for verdict in verdicts):
                return False
        cited.extend(key for key in keys if key not in cited)
        return True
    if tool == "check_text":
        fields = ("problems", "suspicions") if groups.get("suspicions") else ("problems",)
        checked = 0
        for call in calls:
            for field in fields:
                views = _result_views(call, field)
                if not views or any(view[field] != [] or not _check_text_count_zero(view, field) for view in views):
                    return False
            checked += 1
        return checked > 0
    return False


def _check_text_count_zero(view: Mapping[str, Any], field: str) -> bool:
    """Whether a check_text result's uncapped summary counts no ``field`` (#3003 review F13).

    Sources caps problems and suspicions together, so an empty list alone can hide a counted finding; a result
    without these counts cannot show its list is whole.
    """
    summary = view.get("summary")
    if not isinstance(summary, Mapping):
        return False
    if field == "problems":
        counts = summary.get("problems_per_check")
        return isinstance(counts, Mapping) and all(type(count) is int and count == 0 for count in counts.values())
    count = summary.get("suspicions_count")
    return type(count) is int and count == 0


def _tool_result_claim_supported(claim: str, events: Sequence[Mapping[str, Any]]) -> bool:
    """Whether a sentence reporting Sources results in its own words holds in the captured results (#3003).

    The sentence, already without its list marker, must consist only of known tool segments. Each segment is
    checked against the successful captured calls of the tool it names.
    """
    # Composed, so a letter written with a combining mark (``ї`` as ``і`` and U+0308) reads as one letter.
    text = re.sub(r"[.!]\Z", "", unicodedata.normalize("NFC", claim).strip())
    starts = [name.start() for name in _RESULT_TOOL.finditer(text)]
    if not starts or starts[0] != 0:
        return False
    cited: list[str] = []
    for start, end in zip(starts, [*starts[1:], len(text)], strict=True):
        segment = _RESULT_SEGMENT_END.sub("", text[start:end].rstrip()) if end < len(text) else text[start:end]
        named = _RESULT_TOOL.match(segment)
        tool = named.group(0) if named else ""
        grammar = _RESULT_GRAMMAR.get(tool)
        match = grammar.fullmatch(segment) if grammar else None
        if match is None:
            return False
        calls = [
            event for event in events
            if event.get("tool") == tool
            and event.get("status", "ok") == "ok"
        ]
        if not _result_segment_holds(tool, match, cited, calls):
            return False
    return True


def _result_arguments(value: Any) -> Any:
    """Decode JSON-text tool arguments (as AGY retains them) for result-form matching only (#3003 review F17, F20)."""
    if isinstance(value, Mapping):
        return value
    if isinstance(value, str):
        decoded = next(_json_text_block_object(value), None)
        if decoded is not None:
            return decoded
    return value


# Bounded size limits for safely reading offloaded/exported Sources outputs within the task's capture roots.
_MAX_OFFLOADED_SOURCES_BYTES = 2 * 1024 * 1024  # not-a-parameter: safety cap on per-task offloaded Sources file read
_MAX_SAVED_TOOL_RESULTS_BYTES = 16 * 1024 * 1024  # not-a-parameter: safety cap on per-task tool-results export read
_SAVED_STEP_HEADER_RE = re.compile(r"\ACreated At: [^\n]*\nCompleted At: [^\n]*(?:\n|\Z)")
_OFFLOAD_NOTICE_RE = re.compile(
    r"The output was large and was saved to:|"
    r"The tool's output was truncated due to being too long\.|"
    r"Full output saved to:",
    re.IGNORECASE,
)
_AGY_SAVED_POINTER_RE = re.compile(
    r"(?:The output was large and was saved to:|"
    r"You can find the full output in a file at)[ \t\r\n]+(?P<target>file://[^\s<>)\r\n]+)",
    re.IGNORECASE,
)
_PERSISTED_SAVED_POINTER_RE = re.compile(
    r"Full output saved to:[ \t\r\n]*(?P<target>(?:file://)?/[^\s<>)\r\n]+)",
    re.IGNORECASE,
)
_TRUNCATED_OUTPUT_MARKER_RE = re.compile(
    r"\[agy tool result truncated at \d+ bytes\]|"
    r"<truncated \d+ of \d+ bytes from the middle of the output>|"
    r"<persisted-output>",
    re.IGNORECASE,
)


def _offloaded_output_pointer(text: str) -> str | None:
    """Extract a provider-written saved-output path/URI from a shortened tool reply, else None."""
    folded = text.casefold()
    if (
        "the output was large and was saved to:" in folded
        or "the tool's output was truncated due to being too long." in folded
    ):
        match = _AGY_SAVED_POINTER_RE.search(text)
        if match is not None:
            target = match.group("target")
            if "you can find the full output in a file at" in match.group(0).casefold() and target.endswith("."):
                target = target[:-1]
            return target
    if "<persisted-output>" in folded or "output too large" in folded or "full output saved to:" in folded:
        match = _PERSISTED_SAVED_POINTER_RE.search(text)
        if match is not None:
            target = match.group("target")
            if target.endswith(".") and not target.endswith(".."):
                target = target[:-1]
            return target
    return None


def _is_truncated_or_offloaded_text(text: str) -> bool:
    """Whether ``text`` is a provider truncation/offload notice rather than a full Sources reply."""
    return (
        _OFFLOAD_NOTICE_RE.search(text) is not None
        or _TRUNCATED_OUTPUT_MARKER_RE.search(text) is not None
    )


def _map_output_missing_reason(reason: Any) -> str:
    if reason == "file_removed":
        return "offloaded_file_missing"
    if reason == "outside_allowed_roots":
        return "offloaded_outside_allowed_roots"
    if reason == "too_large":
        return "offloaded_file_too_large"
    if reason == "truncated":
        return "captured_output_truncated"
    return "offloaded_file_unreadable"


def _parse_offloaded_target_path(target: str) -> PurePosixPath | None:
    """Parse an offloaded ``file://`` URI or absolute POSIX path without touching the filesystem."""
    if not target or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in target):
        return None
    if "://" in target:
        try:
            parsed = urllib.parse.urlparse(target)
        except ValueError:
            return None
        if parsed.scheme.casefold() != "file" or parsed.netloc != "" or not parsed.path:
            return None
        raw_path = urllib.parse.unquote(parsed.path)
    elif target.startswith("/"):
        raw_path = target
    else:
        return None
    if not raw_path.startswith("/") or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_path):
        return None
    candidate = PurePosixPath(raw_path)
    if ".." in candidate.parts:
        return None
    return candidate


def _relative_parts_within_root(candidate: PurePosixPath, root: Path) -> tuple[Path, tuple[str, ...]] | None:
    """Return ``(anchor_root, relative_parts)`` if ``candidate`` is lexically inside ``root``."""
    anchors: list[Path] = [root]
    try:
        resolved = root.resolve(strict=False)
        if resolved != root:
            anchors.append(resolved)
    except OSError:
        pass
    for anchor in anchors:
        try:
            rel = candidate.relative_to(PurePosixPath(anchor.as_posix()))
        except ValueError:
            continue
        parts = tuple(part for part in rel.parts if part not in ("", "."))
        if parts and ".." not in parts:
            return anchor, parts
    return None


def _safe_read_offloaded_output(
    target: str,
    *,
    allowed_roots: Sequence[Path],
    max_bytes: int = _MAX_OFFLOADED_SOURCES_BYTES,
) -> tuple[str | None, str | None]:
    """Read an offloaded Sources output file strictly within ``allowed_roots``, with no symlink escape.

    Returns ``(text, None)`` on success or ``(None, reason_code)`` on refusal.
    """
    candidate = _parse_offloaded_target_path(target)
    if candidate is None or not allowed_roots:
        return None, "offloaded_outside_allowed_roots"
    matched: tuple[Path, tuple[str, ...]] | None = None
    for root in allowed_roots:
        if not root.is_absolute():
            continue
        matched = _relative_parts_within_root(candidate, root)
        if matched is not None:
            break
    if matched is None:
        return None, "offloaded_outside_allowed_roots"
    anchor, rel_parts = matched
    uid = os.geteuid()
    cur_fd: int | None = None
    try:
        cur_fd = os.open(anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        if os.fstat(cur_fd).st_uid != uid:
            return None, "offloaded_file_unreadable"
        for part in rel_parts[:-1]:
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=cur_fd)
            os.close(cur_fd)
            cur_fd = next_fd
            if os.fstat(cur_fd).st_uid != uid:
                return None, "offloaded_file_unreadable"
        file_fd = safe_open_below(cur_fd, rel_parts[-1], os.O_RDONLY)
        with os.fdopen(file_fd, "rb") as handle:
            raw = handle.read(max_bytes + 1)
    except FileNotFoundError:
        return None, "offloaded_file_missing"
    except (UnsafeEntryError, OSError):
        return None, "offloaded_file_unreadable"
    finally:
        if cur_fd is not None:
            os.close(cur_fd)
    if len(raw) > max_bytes:
        return None, "offloaded_file_too_large"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, "offloaded_file_unreadable"
    text = _SAVED_STEP_HEADER_RE.sub("", text, count=1)
    if not text.strip():
        return None, "offloaded_file_unreadable"
    if _is_truncated_or_offloaded_text(text):
        return None, "captured_output_truncated"
    return text, None


def _raw_object_member_slices(text: str, keys: tuple[str, ...]) -> dict[str, str]:
    """Extract exact raw JSON substrings for top-level mapping members named in ``keys`` (#3003 F7)."""
    length = len(text)
    pos = 0
    while pos < length and text[pos] in " \t\r\n":
        pos += 1
    if pos >= length or text[pos] != "{":
        return {}
    pos += 1
    slices: dict[str, str] = {}
    try:
        while pos < length:
            while pos < length and text[pos] in " \t\r\n":
                pos += 1
            if pos >= length or text[pos] == "}":
                break
            key, pos = json_depth.raw_decode(text, pos, max_depth=_JSON_MAX_DEPTH)
            while pos < length and text[pos] in " \t\r\n":
                pos += 1
            if pos >= length or text[pos] != ":":
                return {}
            pos += 1
            while pos < length and text[pos] in " \t\r\n":
                pos += 1
            val_start = pos
            val, val_end = json_depth.raw_decode(text, val_start, max_depth=_JSON_MAX_DEPTH)
            if isinstance(key, str) and key in keys and isinstance(val, Mapping):
                slices[key] = text[val_start:val_end]
            pos = val_end
            while pos < length and text[pos] in " \t\r\n":
                pos += 1
            if pos < length and text[pos] == ",":
                pos += 1
            elif pos < length and text[pos] == "}":
                break
            else:
                return {}
    except (ValueError, RecursionError):
        return {}
    return slices


def _captured_output_parts(value: Any, *, envelope_text: bool = True) -> tuple[str, ...]:
    """Extract captured Sources output keeping separate MCP text blocks and structured results apart (#3003 F6, F7)."""
    from lu_machinery.agent_runtime.tool_calls import tool_output_failed

    # An MCP error result, as a mapping or as its JSON text, is error text, never Sources output.
    if tool_output_failed(value) or (isinstance(value, Mapping) and set(value) == {"Err"}):
        return ()
    if isinstance(value, str):
        if envelope_text:
            decoded = next(_json_text_block_object(value), None)
            if decoded is not None and _mcp_result_envelope(decoded):
                raw_slices = _raw_object_member_slices(value, _STRUCTURED_KEYS)
                parts: list[str] = []
                if "content" in decoded:
                    parts.extend(_captured_output_parts(decoded["content"], envelope_text=False))
                for key in _STRUCTURED_KEYS:
                    if key in raw_slices:
                        parts.append(raw_slices[key])
                    elif isinstance(decoded.get(key), Mapping):
                        parts.append(json.dumps(decoded[key], ensure_ascii=False, separators=(",", ":")))
                if parts:
                    return tuple(parts)
        return (value,) if value else ()
    if isinstance(value, Mapping):
        if set(value) == {"Ok"}:
            return _captured_output_parts(value["Ok"], envelope_text=envelope_text)
        if "content" in value or any(isinstance(value.get(key), Mapping) for key in _STRUCTURED_KEYS):
            parts = []
            if "content" in value:
                parts.extend(_captured_output_parts(value["content"], envelope_text=False))
            for key in _STRUCTURED_KEYS:
                if isinstance(value.get(key), Mapping):
                    parts.append(json.dumps(value[key], ensure_ascii=False, separators=(",", ":")))
            return tuple(parts)
        return (json.dumps(value, ensure_ascii=False),)
    if isinstance(value, list):
        return tuple(
            part["text"] for part in value
            if isinstance(part, Mapping) and isinstance(part.get("text"), str) and part["text"]
        )
    return ()


def _pack_output_parts(parts: Sequence[str]) -> str | tuple[str, ...] | None:
    unique = tuple(dict.fromkeys(part for part in parts if part))
    if not unique:
        return None
    return unique[0] if len(unique) == 1 else unique


def _captured_output(value: Any, *, envelope_text: bool = True) -> str | tuple[str, ...] | None:
    return _pack_output_parts(_captured_output_parts(value, envelope_text=envelope_text))


def _resolve_captured_tool_output(
    raw_output: Any,
    *,
    allowed_output_roots: Sequence[Path] = (),
    saved_entry: Mapping[str, Any] | None = None,
    output_missing: Any = None,
) -> tuple[str | tuple[str, ...] | None, tuple[dict[str, Any], ...], str | None]:
    """Resolve one captured Sources tool output, recovering safe offloaded payloads or failing closed."""
    saved_text = saved_entry.get("output") if isinstance(saved_entry, Mapping) else None
    saved_str = saved_text if isinstance(saved_text, str) and saved_text.strip() else None
    saved_truncated = saved_str is not None and _is_truncated_or_offloaded_text(saved_str)
    saved_valid = saved_str if saved_str is not None and not saved_truncated else None
    saved_missing = saved_entry.get("output_missing") if isinstance(saved_entry, Mapping) else None

    parts = _captured_output_parts(raw_output) if raw_output is not None else ()
    if not parts:
        if saved_valid is not None:
            saved_parts = _captured_output_parts(saved_valid)
            if any(_is_truncated_or_offloaded_text(part) for part in saved_parts):
                return None, (), "captured_output_truncated"
            return _pack_output_parts(saved_parts), _structured_result_views(saved_valid), None
        if saved_truncated:
            return None, (), "captured_output_truncated"
        if saved_missing:
            return None, (), _map_output_missing_reason(saved_missing)
        if output_missing:
            return None, (), _map_output_missing_reason(output_missing)
        return None, (), None

    if any(_is_truncated_or_offloaded_text(part) for part in parts):
        if saved_valid is not None:
            saved_parts = _captured_output_parts(saved_valid)
            if any(_is_truncated_or_offloaded_text(part) for part in saved_parts):
                return None, (), "captured_output_truncated"
            return _pack_output_parts(saved_parts), _structured_result_views(saved_valid), None
        resolved_parts: list[str] = []
        resolved_views: list[dict[str, Any]] = []
        for part in parts:
            if not _is_truncated_or_offloaded_text(part):
                resolved_parts.append(part)
                resolved_views.extend(_structured_result_views(part))
                continue
            pointer = _offloaded_output_pointer(part)
            if pointer is None:
                if saved_missing:
                    return None, (), _map_output_missing_reason(saved_missing)
                return None, (), "captured_output_truncated"
            resolved, reason = _safe_read_offloaded_output(pointer, allowed_roots=allowed_output_roots)
            if resolved is None:
                if saved_truncated:
                    return None, (), "captured_output_truncated"
                if saved_missing:
                    return None, (), _map_output_missing_reason(saved_missing)
                return None, (), reason
            unpacked = _captured_output_parts(resolved)
            if any(_is_truncated_or_offloaded_text(sub) for sub in unpacked):
                return None, (), "captured_output_truncated"
            resolved_parts.extend(unpacked)
            resolved_views.extend(_structured_result_views(resolved))
        return _pack_output_parts(resolved_parts), tuple(resolved_views), None

    return _pack_output_parts(parts), _structured_result_views(raw_output), None


def _structured_source_texts(value: Any) -> Iterator[str]:
    """Keep distinct JSON string values separate, with their original characters."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for child in value.values() if isinstance(value, dict) else value:
            yield from _structured_source_texts(child)


# Mark submitted text through each matcher view. A quote must carry
# something beyond the input and its field labels (#3295 F14).
_ECHO_MARK = "\uffff"
_REQUEST_FIELDS = {
    "query", "search_normalized", "normalized", "normalized_query", "input", "lookup_key", "key",
    "locations", "diagnostics", "hint", "error", "message", "pos_filter",
}
_INPUT_LABELS = _REQUEST_FIELDS | {
    "word", "words", "lemma", "for", "search", "null", "true", "false",
}
_JSON_TOKENS = re.compile(rf'({_JSON_STRING_LITERAL_RE.pattern})(\s*:)?|[{{}}\[\]]')
# Prose repeats inputs in the opening heading, a miss, or a batch row label.
_LABEL = (
    r"""\A(?:\d+ analys[ie]s [^\n]*\n+)?(?:Lemma )?['"]"""
    r"""|\A[^\n]*?\b(?:for|search|not found|spelling|sections of|in|the|of|decide|slug):? ['"]"""
    r"""|^(?:Chunk `|No context found for chunk: |(?:Found |No results in )[^\n]*?for: ["'])"""
)


def _answer_texts(outputs: tuple[str, ...], arguments: Any) -> tuple[str, ...]:
    """Mark only input positions. The same words in a hit remain verbatim (#3295 F14)."""
    def key(text: str) -> str:
        return _result_word_key(" ".join(text.split()))

    def spelling(item: str) -> str:
        """The whole input as any reply spells it: spacing, stress marks, apostrophes and table escapes."""
        forms = {"'": "['’ʼ]", "\\": r"\\{1,2}", "|": r"\\?\|", "`": r"\\?`", " ": r"\s+"}
        return "".join(forms.get(c, re.escape(c)) + "[\u0300\u0301]*" * (c.lower() in "аеєиіїоуюя") for c in item)

    sent = {" ".join(item.split()) for item in _structured_source_texts(_result_arguments(arguments))} - {""}
    keys = set(map(key, sent))
    terms = "|".join(map(spelling, sorted(sent | keys, key=len, reverse=True)))

    def prose(text: str) -> str:
        if re.search(r"^invalid_input:", text, re.M):
            return ""
        if sent:
            text = re.sub(
                rf"({_LABEL})\s*(?:{terms})\s*|\A\s*(?:{terms})\s*(?= — )"
                rf"|^- \*\*\s*(?:{terms})\s*(?=\*\* [—|])|^'\s*(?:{terms})\s*(?=' is an inflected form of:)",
                lambda m: (m[1] or "") + _ECHO_MARK + m[0][len(m[1] or ""):] + _ECHO_MARK, text, flags=re.I | re.M,
            )
        # Reports append whole JSON objects. Read them outside the echoes: no input is marked twice.
        parts = text.split(_ECHO_MARK)
        for i in range(0, len(parts), 2):
            part, done, end = parts[i], "", 0
            for start in re.finditer(r'(?:Raw payload:\s*|\n)(?=\{\s*["}])', part):
                if start.end() >= end:
                    try:
                        _, stop = json_depth.raw_decode(part, start.end(), max_depth=_JSON_MAX_DEPTH)
                    except ValueError:
                        continue
                    done, end = done + part[end:start.end()] + payload(part[start.end():stop]), stop
            parts[i] = done + part[end:]
        return _ECHO_MARK.join(parts)

    def payload(text: str) -> str:
        # Keep spacing and escapes intact, tracking batch maps keyed by input.
        path: list[str] = []
        field = ""

        def token(match: re.Match[str]) -> str:
            nonlocal field
            literal, colon = match.groups()
            if literal is None:
                if match[0] in "[{":
                    path.append(field)
                elif path:
                    path.pop()
                field = path[-1] if path else ""
                return match[0]
            value = json_depth.loads(literal, max_depth=_JSON_MAX_DEPTH) if "\\" in literal else literal[1:-1]
            asked = _REQUEST_FIELDS.intersection(path)
            if colon:
                field = value
                if asked or (path and path[-1] in {"words", "matches"} and key(value) in keys):
                    return f'"{_ECHO_MARK}{literal[1:-1]}{_ECHO_MARK}"{colon}'
                return match[0]
            label = field in {"word", "words", "lemma"} and key(value) in keys
            found = {"hits", "matches", "entries", "clean_analyses", "marked_analyses"}.intersection(path)
            if asked or field in _REQUEST_FIELDS or (label and not found):
                return f'"{_ECHO_MARK}{literal[1:-1]}{_ECHO_MARK}"'
            if field in {"summary_prose", "response", "completeness_note"}:
                cleaned = prose(value)
                return match[0] if value == cleaned else json.dumps(cleaned, ensure_ascii=False)
            return match[0]

        return _JSON_TOKENS.sub(token, text)

    def answer(text: str) -> str:
        if re.search(r"\uffff|\\uffff", text, re.I):
            return ""
        try:
            echoed = key(text).startswith(tuple(item + " — " for item in keys))
            return prose(text) if echoed or not text.lstrip().startswith(("{", "[")) else payload(text)
        except (ValueError, RecursionError):
            return ""

    return tuple(map(answer, outputs))


def _json_text_block_values(text: str) -> Iterator[str]:
    """Decoded non-empty string values from a JSON text block, kept separate."""
    stripped = text.lstrip(" \t\n\r")
    if not stripped or stripped[0] not in '{["':
        return
    try:
        decoded = json_depth.loads(text, max_depth=_JSON_MAX_DEPTH)
    except (ValueError, RecursionError):
        return
    for value in _structured_source_texts(decoded):
        if value.strip():
            yield value


def _json_text_block_object(text: str) -> Iterator[dict[str, Any]]:
    """A JSON text block that is one object, decoded once."""
    if not text.lstrip(" \t\n\r").startswith("{"):
        return
    try:
        decoded = json_depth.loads(text, max_depth=_JSON_MAX_DEPTH)
    except (ValueError, RecursionError):
        return
    if isinstance(decoded, dict):
        yield decoded


# The structured result field of an MCP result: ``structuredContent`` as sent, ``structured_content`` in a
# ``codex exec --json`` item (#3003 review F6).
_STRUCTURED_KEYS = ("structuredContent", "structured_content")


def _mcp_result_envelope(value: Any) -> bool:
    """Whether a decoded object is a whole MCP call result rather than a tool's own JSON result."""
    return isinstance(value, Mapping) and (
        isinstance(value.get("content"), list) or any(isinstance(value.get(key), dict) for key in _STRUCTURED_KEYS)
    )


def _structured_result_views(value: Any, *, envelope_text: bool = True) -> tuple[dict[str, Any], ...]:
    """A provider-reported call result's own JSON objects, for result forms (#3003).

    That is an MCP result's structured content and its text blocks that are one JSON object, inside a Codex
    rollout ``{"Ok": ...}`` envelope or not, or a result that is itself one JSON object or JSON text. A result
    text that is a whole MCP result (AGY keeps one as text) is read as that result, once. A failed result has
    none, and a JSON string nested inside a result is never decoded.
    """
    from lu_machinery.agent_runtime.tool_calls import tool_output_failed

    if tool_output_failed(value) or (isinstance(value, Mapping) and "Err" in value):
        return ()
    if isinstance(value, Mapping) and set(value) == {"Ok"}:
        return _structured_result_views(value["Ok"], envelope_text=envelope_text)

    def text_views(text: str) -> list[dict[str, Any]]:
        decoded = list(_json_text_block_object(text))
        if envelope_text and len(decoded) == 1 and _mcp_result_envelope(decoded[0]):
            return list(_structured_result_views(decoded[0], envelope_text=False))
        return decoded

    if isinstance(value, str):
        return tuple(text_views(value))
    if isinstance(value, Mapping) and not ({"content", *_STRUCTURED_KEYS} & set(value)):
        return (dict(value),)
    blocks = value.get("content") if isinstance(value, Mapping) else value
    views: list[dict[str, Any]] = []
    if isinstance(blocks, str):
        views.extend(_json_text_block_object(blocks))
    elif isinstance(blocks, list):
        whole = len(blocks) == 1 and not isinstance(value, Mapping)
        for block in blocks:
            if isinstance(block, Mapping) and isinstance(block.get("text"), str):
                views.extend(text_views(block["text"]) if whole else _json_text_block_object(block["text"]))
    if isinstance(value, Mapping):
        for key in _STRUCTURED_KEYS:
            if isinstance(value.get(key), dict):
                views.append(value[key])
    return tuple(views)


def _captured_relay_sources_events(trace: str) -> tuple[dict[str, Any], ...]:
    """Decode a hash-verified trace produced outside the reviewer boundary."""
    from lu_machinery.agent_runtime.tool_calls import tool_output_failed

    captured = []
    for index, line in enumerate(jsonl_lines(trace)):
        if not line:
            continue
        try:
            event = json_depth.loads(line, max_depth=_JSON_MAX_DEPTH)
        except (ValueError, RecursionError):
            raise ContractError("invalid retained Sources response") from None
        if (
            not isinstance(event, dict)
            or not isinstance(event.get("tool"), str) or not event["tool"]
            or not isinstance(event.get("arguments"), dict)
            or not isinstance(event.get("result"), dict)
            or not isinstance(event["result"].get("content"), list)
        ):
            raise ContractError("invalid retained Sources response")
        result = event["result"]
        texts: tuple[str, ...] = ()
        # The call's own JSON objects, for tool-result claims; nested strings are never decoded as results.
        views: list[dict[str, Any]] = []
        if not tool_output_failed(result):
            candidates: list[str] = []
            for block in result["content"]:
                if (
                    isinstance(block, dict) and block.get("type") == "text"
                    and isinstance(block.get("text"), str) and block["text"].strip()
                ):
                    text = block["text"]
                    candidates.append(text)
                    views.extend(_json_text_block_object(text))
            structured = result.get("structuredContent")
            if isinstance(structured, dict):
                candidates.append(json.dumps(structured, ensure_ascii=False, separators=(",", ":")))
                views.append(structured)
            texts = tuple(dict.fromkeys(candidates))
        captured.append({
            "receipt_id": f"relay-{index}", "tool": event["tool"], "arguments": event["arguments"], "result": texts,
            "structured": tuple(views),
        })
    return tuple(captured)


def _saved_step_index(
    saved_step_outputs: Sequence[Mapping[str, Any]],
) -> dict[tuple[str, int], Mapping[str, Any]]:
    indexed: dict[tuple[str, int], Mapping[str, Any]] = {}
    for item in saved_step_outputs:
        if not isinstance(item, Mapping):
            continue
        conversation = item.get("conversation_id")
        step_index = item.get("step_index")
        if isinstance(conversation, str) and isinstance(step_index, int) and not isinstance(step_index, bool):
            indexed[(conversation, step_index)] = item
    return indexed


def captured_sources_events(
    trace: str,
    *,
    trusted_relay: bool = False,
    allowed_output_roots: Sequence[Path] = (),
    saved_step_outputs: Sequence[Mapping[str, Any]] = (),
) -> tuple[dict[str, Any], ...]:
    """Sources results from a verified relay trace or a historical provider stream."""
    if trusted_relay:
        return _captured_relay_sources_events(trace)

    from lu_machinery.agent_runtime.tool_calls import normalize_tool_calls, tool_call_failed

    saved_by_step = _saved_step_index(saved_step_outputs)
    events = []
    agy_entries: list[tuple[Any, Any, dict[str, Any]]] = []
    step_index_counts: dict[Any, int] = {}
    for line in jsonl_lines(trace):
        try:
            event = json_depth.loads(line, max_depth=_JSON_MAX_DEPTH)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        events.append(event)
        step = event.get("step_update", {})
        if not isinstance(step, dict) or step.get("state") != "DONE":
            continue
        info = step.get("tool_info", {})
        if not isinstance(info, dict) or info.get("name") != "call_mcp_tool":
            continue
        params = info.get("parameters", {})
        if not isinstance(params, dict) or params.get("ServerName") != "sources":
            continue
        # A DONE step that carries an ``error`` did not complete (the AGY provider's own call count agrees).
        failed = tool_call_failed(step) or tool_call_failed(info)
        conv = step.get("conversation_id")
        idx = step.get("step_index")
        if failed:
            result_value: str | tuple[str, ...] | None = None
            structured: tuple[dict[str, Any], ...] = ()
            trunc_reason: str | None = None
        else:
            saved_entry = (
                saved_by_step.get((conv, idx))
                if isinstance(conv, str) and isinstance(idx, int) and not isinstance(idx, bool)
                else None
            )
            result_value, structured, trunc_reason = _resolve_captured_tool_output(
                info.get("output"),
                allowed_output_roots=allowed_output_roots,
                saved_entry=saved_entry,
                output_missing=info.get("output_missing"),
            )
        entry: dict[str, Any] = {
            "receipt_id": f"step-{idx}",
            "tool": params.get("ToolName"),
            "arguments": params.get("Arguments"),
            "result": result_value,
            "structured": structured,
        }
        if trunc_reason is not None:
            entry["output_truncated_or_offloaded"] = trunc_reason
        key_idx = idx if isinstance(idx, (int, str)) and not isinstance(idx, bool) else str(idx)
        step_index_counts[key_idx] = step_index_counts.get(key_idx, 0) + 1
        agy_entries.append((conv, key_idx, entry))

    captured: list[dict[str, Any]] = []
    seen_receipt_ids: dict[str, int] = {}
    for conv, key_idx, entry in agy_entries:
        if step_index_counts.get(key_idx, 0) > 1:
            conv_label = conv if isinstance(conv, str) and conv else "unknown"
            base_rid = f"step-{conv_label}:{key_idx}"
            occ = seen_receipt_ids.get(base_rid, 0)
            seen_receipt_ids[base_rid] = occ + 1
            entry["receipt_id"] = base_rid if occ == 0 else f"{base_rid}#{occ}"
        captured.append(entry)
    # ``codex exec --json`` reports one call as ``item.started`` and then ``item.completed`` with the same item
    # id; only the completion is the call (#3003 review F9). A start that never completes stays, with no result.
    def item_id(event: Mapping[str, Any]) -> str | None:
        item = event.get("item")
        return item["id"] if isinstance(item, dict) and isinstance(item.get("id"), str) else None

    completed = {item_id(event) for event in events if event.get("type") == "item.completed"} - {None}
    events = [
        event for event in events
        if event.get("type") not in {"item.started", "item.updated"} or item_id(event) not in completed
    ]
    for index, call in enumerate(normalize_tool_calls(events)):
        name = call.get("name", "")
        if name.startswith(("mcp__sources__", "mcp_sources_")):
            raw = call.get("result")
            result_text, structured, trunc_reason = _resolve_captured_tool_output(
                raw,
                allowed_output_roots=allowed_output_roots,
                output_missing=call.get("output_missing"),
            )
            entry = {
                "receipt_id": f"runtime-{index}",
                "tool": re.sub(r"^mcp(?:__sources__|_sources_)", "", name),
                "arguments": call.get("arguments"),
                "result": result_text,
                "structured": structured,
            }
            if trunc_reason is not None:
                entry["output_truncated_or_offloaded"] = trunc_reason
            captured.append(entry)
    return tuple(captured)


# Only a container can hide an excerpt; a plain value of another type (YAML reads ``yes`` as true) cannot.
_CONTAINERS = (dict, list, tuple, set)


_EVIDENCE_FIELDS = frozenset({
    "claim", "sources", "quote", "quotes", "evidence", "expected", "broadened_searches",
    "source_conflict", "unsupported_by_source",
})
# A field name as a key: first on its line behind any list or emphasis marks, right after a quote mark or brace, or
# after a comma in an inline mapping. The value ``none`` alone, with no
# indented line that continues it, declares nothing.
_DECLARED_FIELD = re.compile(
    r"(?m)(?:^(?:[^\w\n]|_)*(?:\d+[.)](?:[^\w\n]|_)*)?|[{\"']|[{}][^{}\n]*,[ \t]*)"
    r"(?:" + "|".join(sorted(_EVIDENCE_FIELDS)) + r")(?:[^\w:]|_)*:(?![ \t*_\"'`]*none[ \t*_\"'`.,}]*$(?!\n[ \t]+\S))"
)


def _check_evidence_fields(row: Mapping[str, Any], allowed: set[str]) -> None:
    """Never let an unhandled container present an excerpt that no receipt or frozen item will check."""
    pending: list[Any] = [{key: value for key, value in row.items() if key not in allowed}]
    seen: set[int] = set()
    while pending:
        value = pending.pop()
        if id(value) in seen:  # YAML aliases
            continue
        seen.add(id(value))
        if isinstance(value, dict):
            if misplaced := _EVIDENCE_FIELDS.intersection(value):
                raise ContractError(f"CLAIM_PAYLOAD_MALFORMED: misplaced evidence field {min(misplaced)}")
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, tuple):  # YAML !!omap and !!pairs carry field names as plain values
            raise ContractError("CLAIM_PAYLOAD_MALFORMED: ordered pairs are not review fields")


@dataclass(frozen=True)
class _ReplyPayload:
    """One structured block of a reply, with the text around it."""

    tag: str  # "" for a bare object or a reply that is YAML as a whole
    body: str
    before: str = ""
    after: str = ""

    @property
    def json_body(self) -> bool:
        return self.tag in {JUDGMENT_FENCE, "json"} or (not self.tag and self.body.lstrip().startswith("{"))

    def load(self) -> Any:
        """The parsed value. A repeated key is refused in both formats: its first value would go unread."""
        import yaml

        from lu_machinery.orchestration.preparation_evidence import UniqueKeyLoader
        from lu_machinery.review.verdict_parser import load_findings_json

        try:
            if self.json_body:
                return load_findings_json(self.body)
            loader = UniqueKeyLoader(self.body)
            try:
                return loader.get_single_data()
            finally:
                loader.dispose()
        # YAML scalars can also fail while they are built, for example an impossible date or an empty number.
        except (yaml.YAMLError, ValueError, TypeError, AttributeError, LookupError, ArithmeticError, RecursionError) as exc:
            raise ContractError("CLAIM_PAYLOAD_MALFORMED: review payload is not readable") from exc

    @property
    def judgments(self) -> bool:
        """Whether these are item judgments, by their label or, under another label, by their schema name."""
        if self.tag == JUDGMENT_FENCE:
            return True
        try:
            value = self.load()
        except ContractError:
            return False
        return isinstance(value, dict) and value.get("schema") == JUDGMENT_SCHEMA

    def unread(self) -> str:
        """What the parsed value does not hold: the text around the block, and YAML comments and directives."""
        import yaml

        gaps: list[str] = []
        end = 0
        for token in () if self.json_body else yaml.scan(self.body):
            if isinstance(token, yaml.ScalarToken):
                start = token.start_mark.index
                if token.style in {"|", ">"}:  # a comment can follow the block mark on its own line
                    start = (self.body + "\n").index("\n", start)
                gaps.append(self.body[end:start])
                end = token.end_mark.index
        notes = [] if self.json_body else re.findall(r"(?m)#.*|^%[^#\n]*", "\n".join([*gaps, self.body[end:]]))
        # The parameters of a directive are read as a line of their own.
        return "\n".join([self.before, self.after, *(re.sub(r"^(%\S*)\s", r"\1\n", note) for note in notes)])

    def render(self, value: Any) -> str:
        import yaml

        if self.json_body:
            text = json.dumps(value, ensure_ascii=False, indent=2)
        else:
            text = yaml.safe_dump(value, allow_unicode=True, sort_keys=False).rstrip()
        return self.before + (f"```{self.tag}\n{text}\n```\n" if self.tag else text + "\n") + self.after


def _declares_evidence(value: Any) -> bool:
    try:
        _check_evidence_fields({"": value}, set())
    except ContractError:
        return True
    return False


def _reply_payloads(reply: str) -> list[_ReplyPayload]:
    """The only reader of a reply's structure. Claims, item quotes and item coverage all use what it returns."""
    from markdown_it import MarkdownIt

    text = reply.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    found: list[_ReplyPayload] = []
    for token in MarkdownIt("commonmark").parse(text):
        if token.type != "fence" or token.map is None:
            continue
        before = "".join(line + "\n" for line in lines[:token.map[0]])
        after = "\n".join(lines[token.map[1]:])
        name = (token.info.lower().split() or [""])[0]
        if name in {"markdown", "md"}:
            # A wrapped reply: the block inside is the payload, and the text beside it is still read.
            found.extend(
                _ReplyPayload(inner.tag, inner.body, before + inner.before, inner.after + after)
                for inner in _reply_payloads(token.content) if inner.tag
            )
            continue
        if name not in {JUDGMENT_FENCE, "json", "yaml", "yml"}:
            name = "json" if token.content.lstrip().startswith("{") else "yaml"
            if name == "yaml":
                try:
                    if not _declares_evidence(_ReplyPayload(name, token.content).load()):
                        continue
                except ContractError:
                    continue
        found.append(_ReplyPayload(name, token.content, before, after))
    if found:
        return found
    # A verdict header can precede a bare review object.
    if start := re.search(r"(?m)^[ \t]*\{", text):
        return [_ReplyPayload("", text[start.start():], text[:start.start()])]
    whole = _ReplyPayload("", text)
    try:
        return [whole] if isinstance(whole.load(), dict) else []
    except ContractError:
        # Legacy unstructured replies have a verdict line followed by ordinary Markdown.
        return []


def validate_ukrainian_reply_claims(
    reply: str, *, ledger_path: Path | None = None,
    binding: Mapping[str, Any] | None = None,
    tool_events: Sequence[Mapping[str, Any]] = (),
) -> tuple[str, ClaimsValidationResult]:
    """Check declared evidence at draft, settlement and publication, never infer citations from prose."""
    payloads = _reply_payloads(reply)
    if len(payloads) > 1:
        raise ContractError("CLAIM_PAYLOAD_COUNT: expected one review payload")
    # Fail closed for forms the reader does not know: a field declared as a key must be in the payload it returned.
    payload = payloads[0].load() if payloads else None
    if _DECLARED_FIELD.search(payloads[0].unread() if payloads else reply):
        raise ContractError("CLAIM_PAYLOAD_MALFORMED: an evidence field is declared outside the review payload")
    if not payloads:
        return reply, ClaimsValidationResult(0, 0, 0, ())
    block = payloads[0]
    if not isinstance(payload, dict):
        raise ContractError("CLAIM_PAYLOAD_MALFORMED: expected a review object")
    rows = payload.get("items", [])
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ContractError("CLAIM_PAYLOAD_MALFORMED: items must be a list of mappings")
    # Claims are checked per finding mapping; any other envelope would yield zero claims.
    findings = payload.get("findings", [])
    if not isinstance(findings, list) or not all(isinstance(finding, Mapping) for finding in findings):
        raise ContractError("CLAIM_PAYLOAD_MALFORMED: findings must be a list of mappings")
    _check_evidence_fields(payload, {"claim", "sources", "evidence", "broadened_searches", "items", "findings"})
    for row in rows:
        if isinstance(row, dict):
            _check_evidence_fields(row, {"claim", "sources", "evidence", "quote", "quotes"})
            spans = _quote_spans({key: row[key] for key in _QUOTE_KEYS & set(row) if row[key] is not None})
            if spans is None:
                raise ContractError("CLAIM_PAYLOAD_MALFORMED: quote must be text and quotes a list of text")
            if any(spans) and not block.judgments:
                raise ContractError("CLAIM_PAYLOAD_MALFORMED: an item quote needs the item judgments of a frozen packet")
    for finding in findings:
        _check_evidence_fields(finding, {"claim", "sources", "evidence", "expected", "source_conflict", "unsupported_by_source"})
        for key, allowed in (("source_conflict", {"a", "b"}), ("unsupported_by_source", {"searches"})):
            nested = finding.get(key)
            if isinstance(nested, dict):
                _check_evidence_fields(nested, allowed)
    sanitized, result = validate_item_claims(
        payload, ledger_path=ledger_path, binding=binding, tool_events=tool_events,
    )
    if not result.claims_unsupported:
        return reply, result
    return block.render(sanitized), result


def check_ukrainian_draft(
    reply: str, tool_events: Sequence[Mapping[str, Any]], *, packet: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], ...]:
    """Reviewer-side feedback only. Never publish or persist the reviewer's own copy of an event."""
    from lu_machinery.review.record_cf_verdict import normalize_verdict

    _, checked = validate_ukrainian_reply_claims(reply, tool_events=tool_events)
    if checked.claims_unsupported:
        return checked.dropped_claims
    if packet is not None:
        verdict = item_judgments_verdict(packet, reply)
        chunk = judge_item_reply(packet, reply, stated=verdict, ukrainian=True, source_claims_validated=True)
        if chunk.void:
            raise ContractError(chunk.void)
    else:
        normalize_verdict(reply)
    return ()


def validate_item_claims(
    payload: Mapping[str, Any],
    ledger_path: Path | None = None,
    binding: Mapping[str, Any] | None = None,
    *,
    tool_events: Sequence[Mapping[str, Any]] = (),
) -> tuple[dict[str, Any], ClaimsValidationResult]:
    """Validate item claims against the attempt receipt ledger, dropping unsupported references.

    A claim must cite an existing receipt in this attempt's ledger (matching review_id,
    attempt_id, manifest_sha256) and provide a non-empty quote that occurs in that receipt's
    stored result once both are normalized (``_claim_text``). Unsupported and foreign-attempt citations are dropped,
    recorded with reasons for audit, and counted.
    """
    from lu_machinery.review.product_hooks import attempt_hooks

    if ledger_path is not None or binding is not None:
        ledger = attempt_hooks().ledger()
    indexed: dict[str, dict[str, Any]] = {}
    all_events: list[dict[str, Any]] = []
    ambiguous_receipts: set[str] = set()
    foreign: dict[str, dict[str, Any]] = {}
    if ledger_path is not None and Path(ledger_path).exists():
        try:
            records = ledger.records(Path(ledger_path))
        except Exception:
            records = []
        for record in records:
            rid = record.get("receipt_id")
            if not isinstance(rid, str):
                continue
            if binding is not None:
                record_identity = (
                    record.get("review_id"),
                    record.get("attempt_id"),
                    record.get("manifest_sha256"),
                )
                expected_identity = (
                    binding.get("review_id"),
                    binding.get("attempt_id"),
                    binding.get("manifest_sha256"),
                )
                if record_identity == expected_identity:
                    indexed[rid] = record
                    all_events.append(record)
                else:
                    foreign[rid] = record
            else:
                indexed[rid] = record
                all_events.append(record)

    if binding is None:
        for event in tool_events:
            rid = event.get("receipt_id")
            if isinstance(rid, str):
                copy = dict(event)
                all_events.append(copy)
                if rid in ambiguous_receipts:
                    continue
                if rid in indexed:
                    ambiguous_receipts.add(rid)
                    indexed.pop(rid, None)
                else:
                    indexed[rid] = copy

    if binding is not None:
        try:
            from lu_machinery.dispatcher import store

            root = store.receipts_root()
            if root and root.exists():
                this_path = Path(ledger_path).resolve() if ledger_path else None
                for other_file in root.rglob("*.jsonl"):
                    if this_path and other_file.resolve() == this_path:
                        continue
                    try:
                        other_records = ledger.records(other_file)
                    except Exception:
                        continue
                    for o_rec in other_records:
                        o_rid = o_rec.get("receipt_id")
                        if isinstance(o_rid, str) and o_rid not in indexed:
                            foreign[o_rid] = o_rec
        except Exception:
            pass

    claim_matches = _ClaimMatcher()
    claims_total = 0
    claims_unsupported = 0
    unknown_items = 0
    dropped: list[dict[str, Any]] = []

    answers: dict[int, tuple[str, ...]] = {}

    def result_texts(event: Mapping[str, Any]) -> tuple[str, ...]:
        # Keep the original result intact for the structured outcome checks.
        if id(event) in answers:
            return answers[id(event)]
        value = event.get("result")
        if isinstance(value, str) and value.strip():
            value = (value,)
        answers[id(event)] = _answer_texts(value, event.get("arguments")) if isinstance(value, tuple) else ()
        return answers[id(event)]

    def text_claims(row: Mapping[str, Any]) -> bool:
        """Only explicit fields carry source excerpts or structured result claims."""
        nonlocal claims_total, claims_unsupported
        unsupported = False
        candidates = list(all_events)
        if "evidence" in row:
            references = row["evidence"]
            references = references if isinstance(references, list) else [references]
            receipts = {
                claim.get("receipt") or claim.get("receipt_id") for claim in references
                if _validate_claim(claim, require_quote=False)[0]
            }
            candidates = [event for rid, event in indexed.items() if rid in receipts]
        fields: list[tuple[str, str]] = []
        if "sources" in row:
            excerpts = row["sources"]
            if isinstance(excerpts, str):
                excerpts = [excerpts]
            if not isinstance(excerpts, list) or not all(isinstance(part, str) for part in excerpts):
                raise ContractError("CLAIM_PAYLOAD_MALFORMED: sources must be text or a list of excerpts")
            fields.extend(("sources", part) for part in excerpts)
        if "claim" in row:
            if not isinstance(row["claim"], str):
                raise ContractError("CLAIM_PAYLOAD_MALFORMED: claim must be text")
            fields.append(("claim", row["claim"]))
        for claim_field, text in fields:
            sources = claim_field == "sources"
            for clause, claims in _cited_fact_clauses(text, sources=sources):
                claims_total += len(claims)
                # A cited clause is supported as one excerpt, as on the base, or else part by part through the
                # result forms only (#3003). An excerpt is never matched in parts, so a fragment cannot borrow
                # the output of another word than the one its clause names.
                if any(
                    isinstance(event.get("tool"), str)
                    and isinstance(_result_arguments(event.get("arguments")), Mapping)
                    and event.get("status", "ok") == "ok"
                    and any(claim_matches(clause, text) for text in result_texts(event))
                    for event in candidates
                ):
                    continue
                for claim in claims:
                    # A ``sources`` excerpt stays literal. A result form is read from every captured call, never
                    # only the receipts a reply cites, so a cited clean call cannot hide a contradicting one.
                    if not sources and _tool_result_claim_supported(claim, all_events):
                        continue
                    unsupported = True
                    claims_unsupported += 1
                    named_tools = (
                        set(_RESULT_TOOL.findall(unicodedata.normalize("NFC", claim))) if not sources else set()
                    )
                    trunc_pool = all_events if named_tools else candidates
                    relevant_truncated = [
                        {
                            "receipt_id": event.get("receipt_id"),
                            "tool": event.get("tool"),
                            "reason": event["output_truncated_or_offloaded"],
                        }
                        for event in trunc_pool
                        if event.get("output_truncated_or_offloaded")
                        and (not named_tools or event.get("tool") in named_tools)
                    ]
                    drop_entry: dict[str, Any] = {
                        "item_id": row.get("id"),
                        "claim": {claim_field: claim},
                        "reason": (
                            "captured_output_truncated_or_offloaded"
                            if relevant_truncated
                            else "claim_not_in_captured_output"
                        ),
                        "captured_event_ids": [event.get("receipt_id") for event in candidates],
                        "uncaptured_event_ids": [
                            event.get("receipt_id") for event in all_events
                            if not result_texts(event)
                        ],
                    }
                    if relevant_truncated:
                        drop_entry["truncated_events"] = relevant_truncated
                    dropped.append(drop_entry)
        return unsupported

    def _validate_claim(
        claim: Any,
        item_id: str | None = None,
        *,
        require_quote: bool = True,
    ) -> tuple[bool, str | None]:
        if not isinstance(claim, dict):
            return False, "malformed_claim"
        receipt = claim.get("receipt") or claim.get("receipt_id")
        quote = claim.get("quote")
        metadata = {"category", "outcome"}
        if any(isinstance(claim.get(key), _CONTAINERS) for key in metadata):
            return False, "malformed_claim"
        claim_keys = set(claim) - metadata

        has_quote = "quote" in claim
        allowed = ({"receipt", "quote"}, {"receipt_id", "quote"})
        if not require_quote and not has_quote:
            allowed = ({"receipt"}, {"receipt_id"})
        if claim_keys not in allowed:
            return False, "malformed_claim"
        if not isinstance(receipt, str) or not receipt.strip():
            return False, "malformed_receipt"
        if has_quote and (not isinstance(quote, str) or not quote.strip()):
            return False, "empty_quote"
        if receipt in foreign:
            return False, "foreign_attempt_receipt"
        if receipt in ambiguous_receipts:
            return False, "ambiguous_receipt"
        if receipt not in indexed:
            return False, "receipt_not_found"
        rec = indexed[receipt]
        if rec.get("status", "ok") != "ok":
            return False, "event_not_successful"
        outputs = result_texts(rec)
        if not outputs:
            if rec.get("output_truncated_or_offloaded"):
                return False, "captured_output_truncated_or_offloaded"
            return False, "uncaptured_output"
        if has_quote and not (
            isinstance(quote, str) and any(claim_matches(quote, output, always_bounded=False) for output in outputs)
        ):
            return False, "quote_not_in_result"
        return True, None

    def _validate_reference_boundary(
        value: Any,
        item_id: str | None = None,
        *,
        containers: tuple[type, ...] = (dict, list),
        require_quote: bool = False,
    ) -> tuple[list[dict[str, Any]], bool]:
        nonlocal claims_total, claims_unsupported
        valid = []
        malformed = not isinstance(value, containers)
        claims = value if isinstance(value, list) and not malformed else [value]
        rejected = False
        for claim in claims:
            claims_total += 1
            ok, reason = (False, "malformed_claim") if malformed else _validate_claim(
                claim, item_id, require_quote=require_quote,
            )
            if ok:
                valid.append(claim)
            else:
                rejected = True
                claims_unsupported += 1
                dropped.append({"item_id": item_id, "claim": claim, "reason": reason})
        return valid, rejected

    updated_items = []
    for item in payload.get("items", []):
        if not isinstance(item, dict):
            updated_items.append(item)
            continue
        item_copy = dict(item)
        verdict = _JUDGMENT_VERDICT.get(item_copy.get("verdict"))
        if verdict == "UNKNOWN":
            unknown_items += 1

        if "evidence" in item_copy:
            evidence = item_copy["evidence"]
            was_dict = isinstance(evidence, dict)
            valid_claims, has_dropped = _validate_reference_boundary(
                evidence, item_copy.get("id"), require_quote=True,
            )

            if was_dict:
                if valid_claims:
                    item_copy["evidence"] = valid_claims[0]
                else:
                    item_copy.pop("evidence", None)
            else:
                item_copy["evidence"] = valid_claims

            if has_dropped and verdict == "APPROVED":
                item_copy["_approval_void"] = True

        if text_claims(item_copy) and verdict == "APPROVED":
            item_copy["_approval_void"] = True
        updated_items.append(item_copy)

    updated_evidence = None
    if "evidence" in payload:
        evidence = payload["evidence"]
        was_dict = isinstance(evidence, dict)
        valid_claims, _ = _validate_reference_boundary(evidence)
        updated_evidence = (valid_claims[0] if valid_claims else None) if was_dict else valid_claims

    updated_broadened = None
    if "broadened_searches" in payload:
        updated_broadened, _ = _validate_reference_boundary(
            payload["broadened_searches"], containers=(list,), require_quote=True,
        )

    updated_findings = None
    if "findings" in payload:
        findings = payload["findings"]
        if isinstance(findings, list):
            updated_findings = []
            for finding in findings:
                if not isinstance(finding, dict):
                    updated_findings.append(finding)
                    continue
                f_copy = dict(finding)
                f_id = f_copy.get("id")
                text_claims(f_copy)
                valid_receipt_ids: list[str] = []

                if "evidence" in f_copy:
                    ev = f_copy["evidence"]
                    was_dict = isinstance(ev, dict)
                    valid_ev, _ = _validate_reference_boundary(ev, f_id)
                    valid_receipt_ids.extend(claim.get("receipt") or claim["receipt_id"] for claim in valid_ev)
                    if was_dict:
                        if valid_ev:
                            f_copy["evidence"] = valid_ev[0]
                        else:
                            f_copy.pop("evidence", None)
                    else:
                        f_copy["evidence"] = valid_ev

                if "source_conflict" in f_copy:
                    if isinstance(f_copy["source_conflict"], dict):
                        sc = dict(f_copy["source_conflict"])
                        for side in ("a", "b"):
                            if side in sc:
                                valid_side, _ = _validate_reference_boundary(sc[side], f_id, containers=(dict,))
                                if valid_side:
                                    sc[side] = valid_side[0]
                                    valid_receipt_ids.append(sc[side].get("receipt") or sc[side]["receipt_id"])
                                else:
                                    sc.pop(side)
                        f_copy["source_conflict"] = sc
                    else:
                        _validate_reference_boundary(f_copy.pop("source_conflict"), f_id, containers=())

                if "unsupported_by_source" in f_copy:
                    if isinstance(f_copy["unsupported_by_source"], dict):
                        ubs = dict(f_copy["unsupported_by_source"])
                        if "searches" in ubs:
                            valid_searches, _ = _validate_reference_boundary(ubs["searches"], f_id, containers=(list,))
                            valid_receipt_ids.extend(claim.get("receipt") or claim["receipt_id"] for claim in valid_searches)
                            ubs["searches"] = valid_searches
                        f_copy["unsupported_by_source"] = ubs
                    else:
                        _validate_reference_boundary(f_copy.pop("unsupported_by_source"), f_id, containers=())

                if "expected" in f_copy:
                    expected = f_copy["expected"]
                    claims_total += 1
                    ok = False
                    reason = None
                    if not isinstance(expected, str) or not expected.strip():
                        reason = "empty_quote"
                    else:
                        if not any(
                            claim_matches(expected, output, always_bounded=False)
                            for rid in valid_receipt_ids for output in result_texts(indexed[rid])
                        ):
                            reason = "quote_not_in_result"
                        else:
                            ok = True

                    if not ok:
                        claims_unsupported += 1
                        dropped.append({
                            "item_id": f_id,
                            "claim": {"expected": expected},
                            "reason": reason,
                        })
                        f_copy.pop("expected", None)

                updated_findings.append(f_copy)

    text_claims(payload)
    updated_payload = dict(payload)
    if "items" in payload:
        updated_payload["items"] = updated_items
    if "evidence" in payload:
        if updated_evidence is not None:
            updated_payload["evidence"] = updated_evidence
        else:
            updated_payload.pop("evidence", None)
    if updated_broadened is not None:
        updated_payload["broadened_searches"] = updated_broadened
    if updated_findings is not None:
        updated_payload["findings"] = updated_findings

    try:  # The task record and the recorder's refusal store these as JSON; YAML also yields dates and cycles.
        stored = json_depth.loads(json.dumps(dropped, default=str), max_depth=_JSON_MAX_DEPTH)
    except (TypeError, ValueError, RecursionError):
        raise ContractError("CLAIM_PAYLOAD_MALFORMED: an unsupported claim cannot be stored as JSON") from None
    return updated_payload, ClaimsValidationResult(
        claims_total=claims_total,
        claims_unsupported=claims_unsupported,
        unknown_items=unknown_items,
        dropped_claims=tuple(stored),
    )


@dataclass(frozen=True)
class ItemChunk:
    """The items one chunk verdict covers. ``void`` means that coverage does not count."""

    denominator: tuple[str, ...]
    coverage: tuple[str, ...]
    void: str | None = None


def _fenced(text: str, info: str) -> list[str]:
    return re.findall(rf"^```{re.escape(info)}[ \t]*\n(.*?)\n```[ \t]*$", text, re.M | re.S)


def _item_id(value: object, label: str) -> str:
    if not isinstance(value, str) or ITEM_ID_RE.fullmatch(value) is None:
        raise ContractError(f"{label} is not an item id")
    return value


def _frozen_row(item: Mapping[str, Any]) -> dict[str, str]:
    row = {"id": _item_id(item.get("id"), "item id"), "text": item.get("text")}
    if not isinstance(row["text"], str):
        raise ContractError(f"{row['id']}: frozen item text must be a string")
    activity = item.get("activity")
    if activity is not None:
        if not isinstance(activity, str) or not activity:
            raise ContractError(f"{row['id']}: activity must be a non-empty string")
        row["activity"] = activity
    return row


def split_item_chunks(
    items: Sequence[Mapping[str, Any]], *, limit: int = MAX_CHUNK_ROWS
) -> list[tuple[dict[str, str], ...]]:
    """Split frozen items into chunks of at most ``limit`` rows, never splitting an activity."""
    if limit < 1:
        raise ContractError("chunk limit must be positive")
    rows = [_frozen_row(item) for item in items]
    if len({row["id"] for row in rows}) != len(rows):
        raise ContractError("duplicate item id")
    groups: list[list[dict[str, str]]] = []
    by_activity: dict[str, list[dict[str, str]]] = {}
    for row in sorted(rows, key=lambda item: item["id"]):
        activity = row.get("activity")
        if activity is None:
            groups.append([row])
            continue
        by_activity.setdefault(activity, []).append(row)
    for activity, grouped in by_activity.items():
        if len(grouped) > limit:
            raise ContractError(f"activity {activity!r} has {len(grouped)} items, above the {limit}-row chunk limit")
        groups.append(grouped)
    groups.sort(key=lambda group: group[0]["id"])
    chunks: list[tuple[dict[str, str], ...]] = []
    current: list[dict[str, str]] = []
    for group in groups:
        if current and len(current) + len(group) > limit:
            chunks.append(tuple(current))
            current = []
        current.extend(group)
    if current:
        chunks.append(tuple(current))
    return chunks


def build_item_packet(
    items: Sequence[Mapping[str, Any]], *, denominator: Sequence[str] | None = None
) -> dict[str, Any]:
    """Per-item table, offsets, pointers, counts and coverage for one chunk of frozen items.

    Offsets are into this chunk's own text: the item texts in id order, joined by a newline.
    ``denominator`` is the brief's full item set. It defaults to this chunk's ids.
    """
    rows = [_frozen_row(item) for item in items]
    if len({row["id"] for row in rows}) != len(rows):
        raise ContractError("duplicate item id")
    if not rows:
        raise ContractError("ITEM_PACKET_EMPTY: a packet needs at least one item")
    if len(rows) > MAX_CHUNK_ROWS:
        raise ContractError(f"chunk exceeds {MAX_CHUNK_ROWS} items")
    ordered = sorted(rows, key=lambda row: row["id"])
    ids = [row["id"] for row in ordered]
    declared = [_item_id(item, "denominator id") for item in (ids if denominator is None else denominator)]
    if declared != sorted(set(declared)):
        raise ContractError("denominator must be sorted, unique item ids")
    if not set(ids) <= set(declared):
        raise ContractError("chunk items are outside the denominator")
    table = []
    cursor = 0
    for index, row in enumerate(ordered):
        if index:
            cursor += 1
        text = row["text"]
        table.append(
            {
                "id": row["id"],
                "offset": cursor,
                "end": cursor + len(text),
                "length": len(text),
                "text": text,
                "pointer": f"items/{row['id']}",
                "state": "unreviewed",
            }
        )
        cursor += len(text)
    return {
        "schema": PACKET_SCHEMA,
        "denominator": declared,
        "coverage": ids,
        "counts": {"items": len(table), "unreviewed": len(table)},
        "items": table,
    }


def render_item_packet(packet: Mapping[str, Any]) -> str:
    """The fence the review brief hands to the reviewer. The reviewer does not rebuild it."""
    body = json.dumps(packet, ensure_ascii=False, indent=2)
    return f"```ukrainian-item-packet\n{body}\n```\n"


def parse_item_packet(text: str) -> dict[str, Any]:
    """The one tool-built packet in ``text``. A hand-edited offset, count or pointer is refused."""
    bodies = _fenced(text, "ukrainian-item-packet")
    if len(bodies) != 1:
        raise ContractError("ITEM_PACKET_COUNT: the brief must contain one item packet")
    try:
        payload = json_depth.loads(bodies[0], max_depth=_JSON_MAX_DEPTH)
    except json.JSONDecodeError as exc:
        raise ContractError(f"ITEM_PACKET_MALFORMED: {exc.msg}") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise ContractError("ITEM_PACKET_MALFORMED: packet items are required")
    if not isinstance(payload.get("denominator"), list):
        raise ContractError("ITEM_PACKET_MALFORMED: packet denominator is required")
    frozen = []
    for row in payload["items"]:
        if not isinstance(row, dict):
            raise ContractError("ITEM_PACKET_MALFORMED: each item must be an object")
        frozen.append({"id": row.get("id"), "text": row.get("text")})
    expected = build_item_packet(frozen, denominator=payload["denominator"])
    if payload != expected:
        raise ContractError(
            "PACKET_NOT_TOOL_BUILT: offsets, counts, pointers or coverage do not match the frozen items"
        )
    return expected


def load_frozen_item_packet(task: Mapping[str, Any]) -> dict[str, Any] | None:
    """The packet frozen in the task's brief, or None when that brief declares no denominator.

    A task that names a brief must still be readable, and a stored prompt digest must
    match the bytes on disk, before the absence of a packet means there is no
    denominator. A missing, unreadable or drifted brief is not an unchunked review.
    """
    path = task.get("prompt_file")
    if not isinstance(path, str) or not path:
        return None
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise ContractError("FROZEN_BRIEF_UNREADABLE: the frozen review brief cannot be read") from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeError as exc:
        raise ContractError("FROZEN_BRIEF_UNREADABLE: review brief is not utf-8") from exc
    digest = task.get("prompt_sha256")
    if isinstance(digest, str) and digest and hashlib.sha256(raw).hexdigest() != digest:
        raise ContractError("FROZEN_BRIEF_MISMATCH: the item packet is not the brief the task froze")
    if "```ukrainian-item-packet" not in text:
        return None
    if not (isinstance(digest, str) and digest):
        raise ContractError("FROZEN_BRIEF_MISMATCH: the item packet is not the brief the task froze")
    return parse_item_packet(text)


def reply_has_item_judgments(reply: str) -> bool:
    return any(block.judgments for block in _reply_payloads(reply))


# Opener to the marks that can close it. An apostrophe between two letters is part of
# the word (м'ясо, п’ять), not a boundary, so a pair can contain one.
_QUOTE_CLOSERS = {
    "«": ("»",),
    "„": ("“", "”", '"'),
    "“": ("”",),
    '"': ('"',),
    "‘": ("’",),
    "'": ("'",),
    "`": ("`",),
}
_APOSTROPHES = frozenset({"'", "’"})


def _presented_quotes(text: str) -> list[str]:
    """Complete paired quotations in ``text``. An interior word apostrophe stays inside the pair."""
    spans: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        mark = text[index]
        closers = _QUOTE_CLOSERS.get(mark)
        if closers is None or _interior_apostrophe(text, index):
            index += 1
            continue
        end = index + 1
        while end < length:
            if text[end] in closers and not _interior_apostrophe(text, end):
                span = text[index + 1 : end]
                if span:
                    spans.append(span)
                index = end
                break
            end += 1
        index += 1
    return spans


def _interior_apostrophe(text: str, index: int) -> bool:
    mark = text[index]
    if mark not in _APOSTROPHES or index == 0 or index + 1 == len(text):
        return False
    return text[index - 1].isalpha() and text[index + 1].isalpha()


def _quote_spans(row: Mapping[str, Any]) -> list[str] | None:
    """Spans the judgment presents as quotes of the frozen item, or None when one is not text."""
    spans: list[str] = []
    if "quote" in row:
        quote = row["quote"]
        if not isinstance(quote, str):
            return None
        spans.append(quote)
    if "quotes" in row:
        quotes = row["quotes"]
        if not isinstance(quotes, list) or not all(isinstance(item, str) for item in quotes):
            return None
        spans.extend(quotes)
    return spans


def _rollup(verdicts: Sequence[str]) -> str:
    if any(item == "BLOCKED" for item in verdicts):
        return "BLOCKED"
    if any(item == "CHANGES_REQUESTED" for item in verdicts):
        return "CHANGES_REQUESTED"
    return "APPROVED"


def judge_item_reply(
    packet: Mapping[str, Any], reply: str, *, stated: str, ukrainian: bool = False,
    source_claims_validated: bool = False,
) -> ItemChunk:
    """Coverage of one chunk. A quote that is not a literal substring of its item voids the chunk.

    The reply's only payload is per-item verdict, finding and Sources evidence, keyed by the
    packet's item id. Offsets, counts, pointers, tables and a coverage set void it as
    reviewer bookkeeping and do not count. A quote of the frozen item, in the quote fields
    or as a quoted span in the finding, the Sources evidence or the reply, must be
    a literal substring. On an approval that mismatch voids the chunk. It does not erase a
    rejection verdict.
    """
    blocks = [block for block in _reply_payloads(reply) if block.judgments]
    if len(blocks) != 1:
        raise ContractError("ITEM_JUDGMENTS_MISSING: a declared item denominator needs one judgment block")
    try:
        payload = blocks[0].load()
    except ContractError:
        raise ContractError("ITEM_JUDGMENTS_MALFORMED: the judgment block is not readable") from None
    if not isinstance(payload, dict) or payload.get("schema") != JUDGMENT_SCHEMA:
        raise ContractError("ITEM_JUDGMENTS_MALFORMED: judgments schema is required")
    rows = payload.get("items")
    if not isinstance(rows, list) or not rows:
        raise ContractError("ITEM_JUDGMENTS_MALFORMED: judgments need at least one item")
    frozen = {row["id"]: row["text"] for row in packet["items"]}
    allowed = set(packet["coverage"])
    bookkeeping = bool(set(payload) - {"schema", "items"})
    quote_bad = False
    seen_ids: set[str] = set()
    judged: list[str] = []
    verdicts: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            raise ContractError("ITEM_JUDGMENTS_MALFORMED: each judgment must be an object")
        item_id = row.get("id")
        if not isinstance(item_id, str) or item_id not in allowed:
            raise ContractError("ITEM_OUTSIDE_CHUNK: a judgment names an item this chunk was not given")
        if item_id in seen_ids:
            raise ContractError(f"ITEM_JUDGMENTS_MALFORMED: duplicate judgment {item_id}")
        seen_ids.add(item_id)
        raw_verdict = row.get("verdict")
        verdict = _JUDGMENT_VERDICT.get(raw_verdict) if isinstance(raw_verdict, str) else None
        finding = row.get("finding")
        sources = row.get("sources")
        if verdict is None or not isinstance(finding, str) or not isinstance(sources, str):
            raise ContractError(f"ITEM_JUDGMENTS_MALFORMED: {item_id} needs a verdict, finding and sources")
        allowed_keys = _UKRAINIAN_JUDGMENT_KEYS if ukrainian else _JUDGMENT_KEYS
        if set(row) - allowed_keys - _QUOTE_KEYS:
            bookkeeping = True
        spans = _quote_spans(row)
        item_text = frozen[item_id]
        # Ukrainian Sources excerpts quote tool output, not the frozen learner item.
        # Publication checks those excerpts against the captured event separately.
        presented = _presented_quotes(finding)
        if not (ukrainian and source_claims_validated):
            presented += _presented_quotes(sources)
        if spans is None or any(not span or span not in item_text for span in spans):
            quote_bad = True
        if any(span not in item_text for span in presented):
            quote_bad = True
        if verdict != "UNKNOWN" and not row.get("_approval_void"):
            judged.append(item_id)
        verdicts.append(verdict)
    outside = blocks[0].before + "\n" + blocks[0].after
    item_texts = tuple(frozen.values())
    if any(all(span not in text for text in item_texts) for span in _presented_quotes(outside)):
        quote_bad = True
    rollup = _rollup(verdicts)
    if rollup != stated:
        raise ContractError("VERDICT_ITEM_MISMATCH: the verdict line does not match the item judgments")
    # A mismatched quote drops an approval's coverage. It must not hide a rejection.
    if quote_bad and rollup == "APPROVED":
        void: str | None = VOID_QUOTE_MISMATCH
    elif bookkeeping:
        void = VOID_REVIEWER_BOOKKEEPING
    else:
        void = None
    covered = () if void else tuple(sorted(judged))
    return ItemChunk(tuple(packet["denominator"]), covered, void)


def item_judgments_verdict(packet: Mapping[str, Any], reply: str) -> str:
    """The verdict a reply's valid Ukrainian judgment block carries for ``packet``.

    The contract with an item denominator has the reviewer return only the block, so
    its item rollup is the reply's verdict. An invalid block raises its ContractError.
    """
    for stated in ("APPROVED", "CHANGES_REQUESTED", "BLOCKED"):
        try:
            judge_item_reply(packet, reply, stated=stated, ukrainian=True)
        except ContractError as exc:
            if not str(exc).startswith("VERDICT_ITEM_MISMATCH"):
                raise
            continue
        return stated
    raise ContractError("ITEM_JUDGMENTS_MALFORMED: the item judgments carry no verdict")

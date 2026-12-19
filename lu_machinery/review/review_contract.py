"""Strict structured code-review contract: schema validation, exits, receipts.

Canonical format is versioned JSON (``code-review-findings.v1``). Legacy
``FINDING:`` text blocks are **removed** as a dual source of truth — they fail
closed as invalid input (issue #5284 compatibility decision).
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from importlib.resources import (  # nosemgrep: python.lang.compatibility.python37-compatibility-importlib2
    files as _package_files,
)
from pathlib import Path
from typing import Any

from lu_machinery.agent_runtime.sources_read_only import sources_tool_sets
from lu_machinery.common import json_depth
from lu_machinery.common.jsonl import jsonl_lines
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
    normalize_line_endings,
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


def validate_reviewer_payload(
    payload: dict[str, Any],
    *,
    schema: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Strict JSON Schema validation (Draft 2020-12). Unknown fields fail."""
    try:
        from jsonschema import Draft202012Validator
        from jsonschema.exceptions import SchemaError
    except ImportError as exc:  # pragma: no cover - venv always has jsonschema
        raise ContractError("jsonschema_unavailable", exit_code=EXIT_INVALID) from exc

    sch = schema if schema is not None else load_schema()
    try:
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


def normalize_for_hash(raw: str) -> str:
    """Expose line-ending-only normalization for callers that need it."""
    return normalize_line_endings(raw)


# A chunked Ukrainian review. The tool builds the packet; the reviewer returns judgments only.
PACKET_SCHEMA = "ukrainian-item-packet.v1"
JUDGMENT_SCHEMA = "ukrainian-item-judgments.v1"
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
    """Replace ``--flag vesum`` / ``--flag=vesum`` CLI arguments with a space in linear time."""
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
                parts.append(" ")
                last_end = name_end
                break
    if last_end == 0:
        return text
    parts.append(text[last_end:])
    return "".join(parts)


_CODE_PATH_RE = re.compile(
    r"(?<![\w/])(?:[A-Za-z0-9_.-]*[A-Za-z][A-Za-z0-9_.-]*/)+[A-Za-z0-9_.-]*[A-Za-z][A-Za-z0-9_.-]*(?::\d+(?:-\d+)?)?|"
    r"\b[A-Za-z0-9_-]+\.(?:py|ts|tsx|mjs|js|jsx|json|ya?ml|mdx?|toml|sh|txt|lock|css|html|astro)(?::\d+(?:-\d+)?)?\b"
)
_CODE_METADATA_SOURCE_RE = re.compile(
    r"\b(?:sources?|references?)\s*[:=]\s*(?:none|n/a|0|__CODE_PATH__|"
    r"commit\s+[0-9a-f]{6,40}|(?:PR\s*)?#\d+|(?:CI\s+)?(?:run|job)\s+\d+|[0-9a-f]{7,40})\b",
    re.IGNORECASE,
)
_CODE_FACET_SIGNAL_RE = re.compile(
    r"(?:[+-]\d+/[+-]\d+\b|"
    r"\b(?:assert(?:ion)?s?|commits?|CI(?:\s+Gate|\s+run|\s+job)?|merge-group|"
    r"pytest|vitest|ruff|mypy|playwright|exitCode|SyntaxError|ReferenceError|"
    r"PR\s*#\d+|(?:run|job)\s+\d{6,}|head\s+[0-9a-f]{7,40}|test_[A-Za-z0-9_]+)\b|"
    r"(?<![\w/])(?:[A-Za-z0-9_.-]*[A-Za-z][A-Za-z0-9_.-]*/)+[A-Za-z0-9_.-]*[A-Za-z][A-Za-z0-9_.-]*|"
    r"\b[A-Za-z0-9_-]+\.(?:py|ts|tsx|mjs|js|jsx|json|ya?ml|mdx?|toml|sh|txt|lock|css|html|astro)\b)",
    re.IGNORECASE,
)
_SENTENCE_ABBREVS = frozenset({
    "p", "pp", "с", "стор", "e.g", "i.e", "vs", "etc", "no", "fig", "vol", "ch", "sec", "art",
    "mr", "mrs", "ms", "dr", "st", "р", "рр",
})
_JSON_UNICODE_ESCAPE_RE = re.compile(
    r"(\\*)(?:\\u([dD][89abAB][0-9a-fA-F]{2})\\u([dD][c-fC-F][0-9a-fA-F]{2})|\\u([0-9a-fA-F]{4}))"
)
_FOLD_WS = re.compile(r"[ \t\u00a0\r\n]+")
_WORD_NUMBERS: dict[str, int] = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12,
}
_VERIFIABLE_PROSE_TOOLS = frozenset({
    "verify_words", "verify_word", "verify_lemma",
    "inspect_word", "inspect_words", "inspect_lemma",
    "check_russian_shadow",
    "verify_stress", "verify_stresses",
    "query_cefr_level",
})
_VERIFY_WORDS_TOOLS = frozenset({
    "verify_words", "verify_word", "verify_lemma",
    "inspect_word", "inspect_words", "inspect_lemma",
})
_VERIFY_STRESS_TOOLS = frozenset({"verify_stress", "verify_stresses"})
_VERIFY_WORDS_LINE_RE = re.compile(
    r"^\s*-\s*\*\*([^*]+?)\*\*\s*[—–-]\s*(NOT\s+FOUND|FOUND)\b",
    re.MULTILINE | re.IGNORECASE,
)
_VERIFY_WORDS_FOUND_RATIO_RE = re.compile(r"\bFound:\s*(\d+)\s*/\s*(\d+)\b", re.IGNORECASE)
_CLAIM_RATIO_RE = re.compile(r"(?<!\d)(\d+)\s*/\s*(\d+)(?!\d)")
_CLAIM_WORD_COUNT_RE = re.compile(
    r"\b(?:all\s+)?(\d+|zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\s+"
    r"(?:(?:common|ukrainian|cyrillic|target|checked|tested|distinct|verified|attested|lemma)\s+)*"
    r"(?:words?|forms?|lemmas?|items?|entries?)\b|"
    r"\ball\s+(\d+|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\b",
    re.IGNORECASE,
)
_VERIFY_WORDS_NEG_RE = re.compile(
    r"\b(?:not\s+found|unattested|missing|absent|none\s+found|0\s*/\s*\d+)\b",
    re.IGNORECASE,
)
_VERIFY_WORDS_POS_RE = re.compile(
    r"\b(?:found|verified|attested|confirmed|valid|matched|passed|ok)\b",
    re.IGNORECASE,
)
_VERIFY_WORDS_OUT_OF_FACET_RE = re.compile(
    r"\b(?:stress\w*|наголос\w*|syllable\w*|склад\w*|CEFR|A[12]|B[12]|C[12]|"
    r"etymolog\w*|етимолог\w*|russianism\w*|русизм\w*|calque\w*|кальк\w*)\b",
    re.IGNORECASE,
)
_EXPLICIT_POS_RE = re.compile(
    r"\b(?:noun|verb|adj|adjective|adv|adverb|pron|pronoun|prep|preposition|"
    r"conj|conjunction|numr|numeral|part|particle|intj|interjection|"
    r"іменник\w*|дієслов\w*|прикметник\w*|прислівник\w*)\b",
    re.IGNORECASE,
)
_RUSSIAN_SHADOW_NEG_RE = re.compile(
    r"\b(?:no\s+(?:russian\s+)?(?:shadow\s+)?match(?:es)?|returned\s+no\s+match|"
    r"no\s+russian\s+shadow|no\s+shadow|matches_russian\s*[:=]\s*false|\bfalse\b|"
    r"clean|0\s+match(?:es)?|none\s+matched|negative)\b",
    re.IGNORECASE,
)
_RUSSIAN_SHADOW_POS_RE = re.compile(
    r"\b(?:matches_russian\s*[:=]\s*true|not\s+false|matched\s+russian|flagged|positive\s+match)\b",
    re.IGNORECASE,
)
_RUSSIAN_SHADOW_OUT_OF_FACET_RE = re.compile(
    r"\b(?:stress\w*|наголос\w*|syllable\w*|склад\w*|CEFR|A[12]|B[12]|C[12]|etymolog\w*|етимолог\w*)\b",
    re.IGNORECASE,
)
_CONFIDENCE_VALUE_RE = re.compile(r"\bconfidence\s*(?:[:=]|of|was|is)?\s*(\d+(?:\.\d+)?)\b", re.IGNORECASE)
_CEFR_LEVEL_RE = re.compile(r"\b(?:A1|A2|B1|B2|C1|C2)\b")
_CEFR_NEG_RE = re.compile(
    r"\b(?:no\s+listed\s+level|not\s+found|no\s+match|match_count\s*[:=]\s*0|0\s+match(?:es)?)\b",
    re.IGNORECASE,
)
_STRESS_BAD_STATUS_RE = re.compile(r"\b(?:ambiguous|pending|invalid_input|error)\b", re.IGNORECASE)
_NON_TOOL_AUTHORITY_RE = re.compile(
    r"\b(?:VESUM|ULIF|PULS|SUM-\d+|ESUM|GRAC|CEFR|Pravopys|Zabolotnyi|Bolshakova|Prystinska|"
    r"Antonenko|Grinchenko|Wikipedia|slovnyk|rule\s+\d+|"
    r"(?:noun|adj|verb|adv|numr|pron|prep|conj|part|intj|predic|insert|onomat|noninfl)(?::\w+)+|"
    r"pages?\s+\d+|soft[ -]group|hard[ -]group)\b|(?<![\w/-])pp?\.\s*\d+\b|§\s*\d+\b|"
    r"\b(?:правопис\w*|ВЕСУМ|УЛІФ|(?-i:СУМ)(?:-\d+)?|сум-\d+|ЕСУМ|ВТС|Вікіпеді\w*|"
    r"Грінченк\w*|Антоненк\w*|Заболотн\w*|Большаков\w*|Пристінськ\w*|"
    r"Горох\w*|Караванськ\w*|словник\w*|правил(?:о|а|у|і|ом|ам|ах|ами)?|тег\w*|(?:с|стор)\.\s*\d+)\b",
    re.IGNORECASE,
)


def _decode_non_ascii_json_escapes(text: str) -> str:
    """Decode JSON ``\\uXXXX`` escapes for non-ASCII codepoints outside odd-backslash escapes."""
    if "\\u" not in text:
        return text

    def _replace(match: re.Match[str]) -> str:
        prefix, high_hex, low_hex, single_hex = match.groups()
        if len(prefix) % 2 == 1:
            return match.group(0)
        if high_hex is not None and low_hex is not None:
            cp = 0x10000 + ((int(high_hex, 16) - 0xD800) << 10) + (int(low_hex, 16) - 0xDC00)
            return prefix + chr(cp)
        cp = int(single_hex, 16)
        if cp < 0x80 or 0xD800 <= cp <= 0xDFFF:
            return match.group(0)
        return prefix + chr(cp)

    return _JSON_UNICODE_ESCAPE_RE.sub(_replace, text)


def _normalize_claim_text(text: str) -> str:
    """Normalize JSON ``\\uXXXX`` escapes (non-ASCII), stress tone marks and Unicode NFC."""
    if "\\u" in text:
        text = _decode_non_ascii_json_escapes(text)
    if "\u0341" in text or "\u0340" in text:
        text = text.replace("\u0341", "\u0301").replace("\u0340", "\u0300")
    return unicodedata.normalize("NFC", text)


def _strip_attached_stress(text: str) -> str:
    """Remove combining stress marks attached immediately to Cyrillic letters (never after spaces)."""
    return re.sub(r"(?<=[\u0400-\u04ff])[\u0300\u0301]+", "", text)


def _scrub_non_language_code_tokens(text: str) -> str:
    """Remove CLI authority flags, repo file paths and code/CI metadata ``source:/reference:`` markers."""
    scrubbed = _scrub_cli_flag_authorities(text)
    scrubbed = _CODE_PATH_RE.sub(" __CODE_PATH__ ", scrubbed)
    scrubbed = _CODE_METADATA_SOURCE_RE.sub(" ", scrubbed)
    return scrubbed.replace("__CODE_PATH__", " ")


@lru_cache(maxsize=1)
def _strict_language_fact_for(readers: tuple[str, ...], writers: tuple[str, ...]) -> re.Pattern[str]:
    """Pattern for unambiguous language authorities, Sources tools, POS tags and section marks."""
    tools = sorted(
        (name for name in (*readers, *writers) if _TOOL_NAME_PREFIX.fullmatch(name)),
        key=lambda n: (-len(n), n),
    )
    if not tools:
        raise ValueError("sources_tool_names_empty")
    return re.compile(
        r"\b(?:VESUM|ULIF|PULS|SUM-\d+|ESUM|GRAC|CEFR|Pravopys|Zabolotnyi|Bolshakova|Prystinska|"
        r"Antonenko|Grinchenko|Wikipedia|slovnyk|"
        r"(?:" + "|".join(map(re.escape, tools)) + r")(?:_\w*)?|"
        r"(?:noun|adj|verb|adv|numr|pron|prep|conj|part|intj|predic|insert|onomat|noninfl)(?::\w+)+|"
        r"mcp\w*sources\w*|soft[ -]group|hard[ -]group)\b|§\s*\d+\b",
        re.IGNORECASE,
    )


def _strict_language_fact() -> re.Pattern[str]:
    return _strict_language_fact_for(*sources_tool_sets())


def _is_non_language_code_prose(clause: str) -> bool:
    """Whether ``clause`` is purely code/CI/git/test prose with no Ukrainian language claim."""
    if _UKR_TOKEN_RE.search(clause) is not None:
        return False
    scrubbed = _scrub_non_language_code_tokens(clause)
    if _strict_language_fact().search(scrubbed) is not None:
        return False
    return _CODE_FACET_SIGNAL_RE.search(clause) is not None


def _split_prose_units(text: str) -> list[str]:
    """Split free prose into paragraphs, list lines and sentences in linear time without breaking parentheticals."""
    units: list[str] = []
    start = 0
    paren_depth = 0
    length = len(text)
    index = 0

    def _emit(end: int) -> None:
        piece = text[start:end].strip()
        if piece:
            units.append(piece)

    while index < length:
        ch = text[index]
        if ch == "(":
            paren_depth += 1
        elif ch == ")" and paren_depth > 0:
            paren_depth -= 1
        elif paren_depth == 0:
            if ch == "\n":
                _emit(index)
                start = index + 1
            elif ch in ".!?" and index + 1 < length and text[index + 1] in " \t\r\n":
                # Avoid splitting decimal numbers, file extensions or common abbreviations (p., pp., с., стор.).
                prev_ch = text[index - 1] if index > 0 else ""
                is_abbrev = False
                if ch == ".":
                    if prev_ch.isdigit() and index + 1 < length and text[index + 1].isdigit():
                        is_abbrev = True
                    else:
                        tok_start = index
                        while tok_start > start and (text[tok_start - 1].isalpha() or text[tok_start - 1] == "."):
                            tok_start -= 1
                        token = text[tok_start:index].casefold()
                        if token in _SENTENCE_ABBREVS:
                            is_abbrev = True
                if not is_abbrev:
                    _emit(index + 1)
                    start = index + 1
        index += 1
    _emit(length)
    return units


def _has_ukrainian_gloss(text: str) -> bool:
    """Whether ``text`` pairs a Cyrillic word with a gloss within a bounded local window."""
    length = len(text)
    for match in _UKR_TOKEN_RE.finditer(text):
        start, end = match.span()
        if _GLOSS_BEFORE_RE.search(text[max(0, start - _GLOSS_LEFT_WINDOW) : start]):
            return True
        if _GLOSS_AFTER_RE.search(text[end : min(length, end + _GLOSS_RIGHT_WINDOW)]):
            return True
    return False


def _has_cited_fact(text: str) -> bool:
    """Whether ``text`` names a source authority/tool/citation or pairs a Ukrainian word with a gloss."""
    if _is_non_language_code_prose(text):
        return False
    scrubbed = _scrub_non_language_code_tokens(text)
    return bool(_cited_fact().search(scrubbed)) or _has_ukrainian_gloss(text)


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


def _cited_fact_clauses(text: str, *, sources: bool) -> list[str]:
    """Uncited pedagogy is free prose; cited facts must be extractive, never inferred."""
    clauses: list[str] = []
    for raw in text.split(";"):
        clause = raw.strip()
        if clause.casefold() in {"", "none", "n/a", "no sources"}:
            continue
        if sources:
            clauses.append(clause)
            continue
        units = _split_prose_units(clause)
        if any(_has_cited_fact(unit) for unit in units) or (not units and _has_cited_fact(clause)):
            clauses.append(clause)
    return clauses


# A raw line break with the spaces and tabs around it (a wrapped line, JSON indentation) counts as one space.
_LINE_BREAK = re.compile(r"(?<![ \t])[ \t]*(?:\r\n|\r|\n)[ \t\r\n]*")


def _claim_regex(needle: str) -> str:
    """Build a linear-time regex for ``needle`` allowing optional haystack stress marks on unstressed Cyrillic words.

    A Cyrillic token in ``needle`` that carries an explicit stress mark (U+0300/U+0301) is matched
    stress-exactly so a wrong stress position (e.g. ``за́мок`` vs ``замо́к``) or a detached mark
    (``за ́мок``) never matches.
    """
    parts: list[str] = []
    last = 0
    for match in _UKR_TOKEN_RE.finditer(needle):
        start, end = match.span()
        if start > last:
            parts.append(re.escape(needle[last:start]))
        token = match.group(0)
        if "\u0300" in token or "\u0301" in token:
            parts.append(re.escape(token))
        else:
            for ch in token:
                if "\u0400" <= ch <= "\u04ff":
                    parts.append(re.escape(ch) + r"[\u0300\u0301]*")
                else:
                    parts.append(re.escape(ch))
        last = end
    if last < len(needle):
        parts.append(re.escape(needle[last:]))
    return "".join(parts)


class _ClaimMatcher:
    """Whether captured output supports an excerpt (#1867, #3003). Normalized output is kept for one validation only.

    Normalizes non-ASCII JSON ``\\uXXXX`` escapes, combining stress tone marks and Unicode NFC on both sides,
    collapses runs of whitespace/line breaks to a single space without adding or removing space boundaries,
    and allows an unstressed Cyrillic token in the claim to match an attached-stress form in captured output
    while keeping stressed Cyrillic claims stress-exact.
    """

    def __init__(self) -> None:
        self._normalized: dict[str, str] = {}
        self._folded: dict[str, str] = {}

    def _normalize(self, text: str) -> str:
        if text not in self._normalized:
            self._normalized[text] = _normalize_claim_text(text)
        return self._normalized[text]

    def _fold(self, text: str) -> str:
        if text not in self._folded:
            self._folded[text] = _FOLD_WS.sub(" ", self._normalize(text))
        return self._folded[text]

    def __call__(self, claim: str, output: str, *, always_bounded: bool = True) -> bool:
        cited = always_bounded or _has_cited_fact(claim)
        norm_claim = self._normalize(claim)
        norm_output = self._normalize(output)
        folded_claim = _FOLD_WS.sub(" ", norm_claim)
        folded_output = self._fold(output)
        for needle, haystack in ((norm_claim, norm_output), (folded_claim, folded_output)):
            if not needle.strip():
                continue
            pattern = _claim_regex(needle)
            if cited or _has_cited_fact(needle):
                pattern = r"(?<!\w)" + pattern + r"(?!\w)"
            if needle[0].isdigit():
                pattern = r"(?<!\d)(?<!\d[.,])" + pattern
            if needle[-1].isdigit():
                pattern += r"(?![.,]?\d)"
            if re.search(pattern, haystack) is not None:
                return True
        return False


def _parse_claimed_count(token: str) -> int | None:
    low = token.casefold()
    if low in _WORD_NUMBERS:
        return _WORD_NUMBERS[low]
    return int(low) if low.isdigit() else None


def _extract_claimed_counts(text: str) -> list[int]:
    counts: list[int] = []
    for match in _CLAIM_WORD_COUNT_RE.finditer(text):
        raw = match.group(1) or match.group(2)
        if raw is not None:
            parsed = _parse_claimed_count(raw)
            if parsed is not None:
                counts.append(parsed)
    return counts


def _event_result_texts(event: Mapping[str, Any]) -> tuple[str, ...]:
    value = event.get("result")
    if isinstance(value, str) and value.strip():
        return (value,)
    return value if isinstance(value, tuple) else ()


def _parse_json_objects(texts: Sequence[str]) -> list[dict[str, Any]]:
    objects: list[dict[str, Any]] = []
    for raw in texts:
        stripped = raw.lstrip(" \t\n\r")
        if not stripped or stripped[0] != "{":
            continue
        try:
            decoded = json_depth.loads(raw, max_depth=_JSON_MAX_DEPTH)
        except (ValueError, RecursionError):
            continue
        if isinstance(decoded, dict):
            objects.append(decoded)
    return objects


def _extract_verify_words_facts(
    events: Sequence[Mapping[str, Any]],
) -> tuple[set[str], set[str], set[tuple[int, int]], list[str]]:
    """Extract positively FOUND words, NOT FOUND words, (found, total) ratios and normalized texts."""
    found_words: set[str] = set()
    not_found_words: set[str] = set()
    ratios: set[tuple[int, int]] = set()
    all_texts: list[str] = []

    for event in events:
        raw_texts = _event_result_texts(event)
        norm_texts = [_normalize_claim_text(t) for t in raw_texts]
        all_texts.extend(norm_texts)
        for text in norm_texts:
            for ratio in _VERIFY_WORDS_FOUND_RATIO_RE.finditer(text):
                ratios.add((int(ratio.group(1)), int(ratio.group(2))))
            for match in _VERIFY_WORDS_LINE_RE.finditer(text):
                word = _strip_attached_stress(match.group(1).strip()).casefold()
                status = match.group(2).upper()
                if "NOT" in status:
                    not_found_words.add(word)
                else:
                    found_words.add(word)
        for obj in _parse_json_objects(raw_texts):
            container = obj.get("result") if isinstance(obj.get("result"), dict) else obj
            if isinstance(container.get("found"), int) and isinstance(container.get("total"), int):
                ratios.add((container["found"], container["total"]))
            matches = container.get("matches")
            if isinstance(matches, dict):
                for key, val in matches.items():
                    if not isinstance(key, str):
                        continue
                    norm_key = _strip_attached_stress(_normalize_claim_text(key)).casefold()
                    if val:
                        found_words.add(norm_key)
                    else:
                        not_found_words.add(norm_key)
            for missing in container.get("not_found") or ():
                if isinstance(missing, str):
                    not_found_words.add(_strip_attached_stress(_normalize_claim_text(missing)).casefold())
            if isinstance(container.get("word"), str) and isinstance(container.get("found"), bool):
                norm_word = _strip_attached_stress(_normalize_claim_text(container["word"])).casefold()
                if container["found"]:
                    found_words.add(norm_word)
                else:
                    not_found_words.add(norm_word)
        # Single-word verify_word / verify_lemma text output fallback using arguments.
        args = event.get("arguments")
        if isinstance(args, Mapping):
            arg_word = args.get("word") or args.get("lemma")
            if isinstance(arg_word, str) and arg_word.strip():
                norm_arg = _strip_attached_stress(_normalize_claim_text(arg_word.strip())).casefold()
                joined = "\n".join(norm_texts)
                if re.search(r"\bNOT\s+FOUND\b", joined, re.IGNORECASE):
                    not_found_words.add(norm_arg)
                elif re.search(r"\bFOUND\b", joined, re.IGNORECASE):
                    found_words.add(norm_arg)
    not_found_words -= found_words
    return found_words, not_found_words, ratios, all_texts


def _verify_words_prose_claim(
    claim: str, events: Sequence[Mapping[str, Any]], matcher: _ClaimMatcher,
) -> bool:
    if not events or _VERIFY_WORDS_OUT_OF_FACET_RE.search(claim) is not None:
        return False
    found_words, not_found_words, ratios, all_texts = _extract_verify_words_facts(events)
    if not all_texts:
        return False
    norm_claim = _normalize_claim_text(claim)
    cited_tokens = [m.group(0) for m in _UKR_TOKEN_RE.finditer(norm_claim)]
    is_neg = _VERIFY_WORDS_NEG_RE.search(norm_claim) is not None
    is_pos = (not is_neg) and _VERIFY_WORDS_POS_RE.search(norm_claim) is not None
    claimed_ratios = [(int(m.group(1)), int(m.group(2))) for m in _CLAIM_RATIO_RE.finditer(norm_claim)]
    claimed_counts = _extract_claimed_counts(norm_claim)
    if not (is_neg or is_pos or claimed_ratios):
        return False
    if not (cited_tokens or claimed_ratios or claimed_counts):
        return False
    # Every explicit POS label in the claim must appear in the captured tool output.
    for pos_match in _EXPLICIT_POS_RE.finditer(norm_claim):
        pos_tok = pos_match.group(0)
        if not any(matcher(pos_tok, text) for text in all_texts):
            return False
    # Every cited Cyrillic word must be backed by the captured result (and stress-exact if stressed).
    for token in cited_tokens:
        if ("\u0300" in token or "\u0301" in token) and not any(matcher(token, text) for text in all_texts):
            return False
        key = _strip_attached_stress(token).casefold()
        if is_neg:
            if key not in not_found_words:
                return False
        else:
            if key not in found_words:
                return False
    # Verify explicit N/M ratios.
    total_captured = len(found_words) + len(not_found_words)
    for num, den in claimed_ratios:
        if (num, den) not in ratios and not (num == len(found_words) and den == total_captured and den > 0):
            return False
    # Verify explicit word counts.
    for count in claimed_counts:
        if is_neg:
            if (
                count != len(not_found_words)
                and not any(t - f == count for f, t in ratios)
                and not (cited_tokens and count == len(cited_tokens))
            ):
                return False
        else:
            if count <= 0:
                return False
            if (
                count != len(found_words)
                and not any(f == count for f, _ in ratios)
                and not (cited_tokens and count == len(cited_tokens))
            ):
                return False
    if is_pos and not (found_words or any(f > 0 for f, _ in ratios)):
        return False
    return not (is_neg and not (not_found_words or any(t > f for f, t in ratios)))


def _extract_russian_shadow_records(
    events: Sequence[Mapping[str, Any]],
) -> list[tuple[str | None, bool, float | None, list[str]]]:
    """Return ``(normalized_queried_word, matches_russian, confidence, norm_texts)`` per event."""
    records: list[tuple[str | None, bool, float | None, list[str]]] = []
    for event in events:
        raw_texts = _event_result_texts(event)
        norm_texts = [_normalize_claim_text(t) for t in raw_texts]
        args = event.get("arguments")
        raw_word = args.get("word") if isinstance(args, Mapping) else None
        queried = _normalize_claim_text(raw_word.strip()) if isinstance(raw_word, str) and raw_word.strip() else None
        matched_bool: bool | None = None
        confidence: float | None = None
        for obj in _parse_json_objects(raw_texts):
            container = obj.get("result") if isinstance(obj.get("result"), dict) else obj
            if isinstance(container.get("matches_russian"), bool):
                matched_bool = container["matches_russian"]
            if isinstance(container.get("confidence"), (int, float)) and not isinstance(container.get("confidence"), bool):
                confidence = float(container["confidence"])
            if queried is None and isinstance(container.get("word"), str) and container["word"].strip():
                queried = _normalize_claim_text(container["word"].strip())
        if matched_bool is None:
            joined = "\n".join(norm_texts)
            m_bool = re.search(r'"?matches_russian"?\s*[:=]\s*(true|false)\b', joined, re.IGNORECASE)
            if m_bool:
                matched_bool = m_bool.group(1).casefold() == "true"
            m_conf = re.search(r'"?confidence"?\s*[:=]\s*(\d+(?:\.\d+)?)', joined, re.IGNORECASE)
            if m_conf and confidence is None:
                confidence = float(m_conf.group(1))
        if matched_bool is not None:
            records.append((queried, matched_bool, confidence, norm_texts))
    return records


def _check_russian_shadow_prose_claim(
    claim: str, events: Sequence[Mapping[str, Any]], matcher: _ClaimMatcher,
) -> bool:
    if not events or _RUSSIAN_SHADOW_OUT_OF_FACET_RE.search(claim) is not None:
        return False
    records = _extract_russian_shadow_records(events)
    if not records:
        return False
    norm_claim = _normalize_claim_text(claim)
    is_pos = _RUSSIAN_SHADOW_POS_RE.search(norm_claim) is not None
    is_neg = (not is_pos) and _RUSSIAN_SHADOW_NEG_RE.search(norm_claim) is not None
    if not (is_neg or is_pos):
        return False
    cited_tokens = [m.group(0) for m in _UKR_TOKEN_RE.finditer(norm_claim)]
    relevant: list[tuple[str | None, bool, float | None, list[str]]] = []
    if cited_tokens:
        for token in cited_tokens:
            token_stressed = "\u0300" in token or "\u0301" in token
            token_key = token.casefold() if token_stressed else _strip_attached_stress(token).casefold()
            matched_recs = [
                rec for rec in records
                if rec[0] is not None and (
                    (rec[0].casefold() == token_key) if token_stressed
                    else (_strip_attached_stress(rec[0]).casefold() == token_key)
                )
            ]
            if not matched_recs:
                return False
            relevant.extend(matched_recs)
    else:
        relevant = records
    if is_neg:
        if not all(rec[1] is False for rec in relevant):
            return False
    else:
        if not all(rec[1] is True for rec in relevant):
            return False
    for conf_match in _CONFIDENCE_VALUE_RE.finditer(norm_claim):
        claimed_conf = float(conf_match.group(1))
        if not all(rec[2] is not None and abs(rec[2] - claimed_conf) < 1e-9 for rec in relevant):
            return False
    distinct_words = {
        _strip_attached_stress(rec[0]).casefold() for rec in relevant if rec[0] is not None
    }
    for count in _extract_claimed_counts(norm_claim):
        if count != len(relevant) and count != len(distinct_words):
            return False
    return True


def _verify_stress_prose_claim(
    claim: str, events: Sequence[Mapping[str, Any]], matcher: _ClaimMatcher,
) -> bool:
    if not events:
        return False
    all_texts = [_normalize_claim_text(t) for event in events for t in _event_result_texts(event)]
    if not all_texts:
        return False
    norm_claim = _normalize_claim_text(claim)
    cited_tokens = [m.group(0) for m in _UKR_TOKEN_RE.finditer(norm_claim)]
    if not cited_tokens:
        return False
    if _VERIFY_WORDS_POS_RE.search(norm_claim) is not None and all(
        _STRESS_BAD_STATUS_RE.search(text) is not None and "ok" not in text.casefold()
        for text in all_texts
    ):
        return False
    return all(any(matcher(token, text) for text in all_texts) for token in cited_tokens)


def _query_cefr_prose_claim(
    claim: str, events: Sequence[Mapping[str, Any]], matcher: _ClaimMatcher,
) -> bool:
    if not events:
        return False
    all_texts = [_normalize_claim_text(t) for event in events for t in _event_result_texts(event)]
    if not all_texts:
        return False
    norm_claim = _normalize_claim_text(claim)
    cited_tokens = [m.group(0) for m in _UKR_TOKEN_RE.finditer(norm_claim)]
    cited_levels = _CEFR_LEVEL_RE.findall(norm_claim)
    is_neg = _CEFR_NEG_RE.search(norm_claim) is not None
    if not (cited_tokens or cited_levels or is_neg):
        return False
    queried_words = set()
    for event in events:
        args = event.get("arguments")
        if isinstance(args, Mapping):
            for key in ("word", "query", "lemma"):
                val = args.get(key)
                if isinstance(val, str) and val.strip():
                    queried_words.add(_strip_attached_stress(_normalize_claim_text(val.strip())).casefold())
    for token in cited_tokens:
        in_text = any(matcher(token, text) for text in all_texts)
        in_args = (
            "\u0300" not in token
            and "\u0301" not in token
            and _strip_attached_stress(token).casefold() in queried_words
        )
        if not (in_text or in_args):
            return False
    for level in cited_levels:
        if not any(matcher(level, text) for text in all_texts):
            return False
    return not (
        is_neg
        and not any(
            re.search(r'"match_count"\s*:\s*0|\b0\s+match(?:es)?\b|\bnot\s+found\b', text, re.IGNORECASE)
            for text in all_texts
        )
    )


def _tool_result_supports_single_claim(
    claim: str, events: Sequence[Mapping[str, Any]], matcher: _ClaimMatcher,
) -> bool:
    """Verify one prose claim naming a single supported Sources tool against its captured events."""
    if _has_ukrainian_gloss(claim):
        return False
    scrubbed = _scrub_non_language_code_tokens(claim)
    named_tools = [
        name for name in sorted(_VERIFIABLE_PROSE_TOOLS, key=lambda n: (-len(n), n))
        if re.search(rf"\b{re.escape(name)}\b", scrubbed) is not None
    ]
    if len(named_tools) != 1:
        return False
    tool_name = named_tools[0]
    matching_events = [event for event in events if event.get("tool") == tool_name]
    if not matching_events:
        return False
    # Any non-tool authority/POS-tag/rule/page citation inside the claim must itself be literally captured,
    # except the tool's own backing authority label (e.g. VESUM for verify_words, ULIF for verify_stress).
    tool_own_authorities: frozenset[str] = (
        frozenset({"vesum", "весум"}) if tool_name in _VERIFY_WORDS_TOOLS
        else frozenset({"ulif", "уліф"}) if tool_name in _VERIFY_STRESS_TOOLS
        else frozenset({"puls", "cefr"}) if tool_name == "query_cefr_level"
        else frozenset()
    )
    matching_texts = [t for event in matching_events for t in _event_result_texts(event)]
    for auth_match in _NON_TOOL_AUTHORITY_RE.finditer(scrubbed):
        token = auth_match.group(0)
        if token.casefold() in tool_own_authorities:
            continue
        if not any(matcher(token, text) for text in matching_texts):
            return False
    if tool_name in _VERIFY_WORDS_TOOLS:
        return _verify_words_prose_claim(claim, matching_events, matcher)
    if tool_name == "check_russian_shadow":
        return _check_russian_shadow_prose_claim(claim, matching_events, matcher)
    if tool_name in _VERIFY_STRESS_TOOLS:
        return _verify_stress_prose_claim(claim, matching_events, matcher)
    if tool_name == "query_cefr_level":
        return _query_cefr_prose_claim(claim, matching_events, matcher)
    return False


_MULTI_TOOL_SPLIT_RE = re.compile(
    r"(?:\s*,\s*(?:and\s+)?|\s+(?:and|while|but)\s+)(?=(?:"
    + "|".join(sorted(map(re.escape, _VERIFIABLE_PROSE_TOOLS), key=lambda n: (-len(n), n)))
    + r")\b)",
    re.IGNORECASE,
)


def _tool_result_supports_prose_claim(
    claim: str, events: Sequence[Mapping[str, Any]], matcher: _ClaimMatcher,
) -> bool:
    """Verify a prose summary restating captured Sources tool results (fail-closed)."""
    if _has_ukrainian_gloss(claim):
        return False
    if _tool_result_supports_single_claim(claim, events, matcher):
        return True
    subclaims = [part.strip() for part in _MULTI_TOOL_SPLIT_RE.split(claim) if part.strip()]
    if len(subclaims) <= 1:
        return False
    return all(
        any(matcher(sub, text) for event in events for text in _event_result_texts(event))
        or _tool_result_supports_single_claim(sub, events, matcher)
        for sub in subclaims
    )


def _captured_output(value: Any) -> str | None:
    from lu_machinery.agent_runtime.tool_calls import tool_output_failed

    # An MCP error result, as a mapping or as its JSON text, is error text, never Sources output.
    if tool_output_failed(value):
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        if "content" in value:
            return _captured_output(value["content"])
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "\n".join(
            part["text"] for part in value
            if isinstance(part, Mapping) and isinstance(part.get("text"), str)
        ) or None
    return None


def _structured_source_texts(value: Any) -> Iterator[str]:
    """Keep distinct JSON string values separate, with their original characters."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list)):
        for child in value.values() if isinstance(value, dict) else value:
            yield from _structured_source_texts(child)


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
        if not tool_output_failed(result):
            candidates: list[str] = []
            for block in result["content"]:
                if (
                    isinstance(block, dict) and block.get("type") == "text"
                    and isinstance(block.get("text"), str) and block["text"].strip()
                ):
                    text = block["text"]
                    candidates.append(text)
                    candidates.extend(_json_text_block_values(text))
            structured = result.get("structuredContent")
            if isinstance(structured, dict):
                candidates.append(json.dumps(structured, ensure_ascii=False, separators=(",", ":")))
                candidates.extend(text for text in _structured_source_texts(structured) if text.strip())
            texts = tuple(dict.fromkeys(candidates))
        captured.append({
            "receipt_id": f"relay-{index}", "tool": event["tool"], "arguments": event["arguments"], "result": texts,
        })
    return tuple(captured)


def captured_sources_events(trace: str, *, trusted_relay: bool = False) -> tuple[dict[str, Any], ...]:
    """Sources results from a verified relay trace or a historical provider stream."""
    if trusted_relay:
        return _captured_relay_sources_events(trace)

    from lu_machinery.agent_runtime.tool_calls import normalize_tool_calls, tool_call_failed

    events = []
    captured = []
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
        captured.append({
            "receipt_id": f"step-{step.get('step_index')}",
            "tool": params.get("ToolName"),
            "arguments": params.get("Arguments"),
            "result": None if failed else _captured_output(info.get("output")),
        })
    for index, call in enumerate(normalize_tool_calls(events)):
        name = call.get("name", "")
        if name.startswith(("mcp__sources__", "mcp_sources_")):
            captured.append({
                "receipt_id": f"runtime-{index}",
                "tool": re.sub(r"^mcp(?:__sources__|_sources_)", "", name),
                "arguments": call.get("arguments"),
                "result": _captured_output(call.get("result")),
            })
    return tuple(captured)


def validate_ukrainian_reply_claims(
    reply: str, *, ledger_path: Path | None = None,
    binding: Mapping[str, Any] | None = None,
    tool_events: Sequence[Mapping[str, Any]] = (),
) -> tuple[str, ClaimsValidationResult]:
    """The same claim check at execution and publication, including prose outside the payload."""
    import yaml

    # A second payload under another tag would be read as prose, skipping its findings checks.
    tagged = [(name, body) for name in ("ukrainian-item-judgments", "yaml", "yml", "json")
              for body in _fenced(reply, name)]
    if len(tagged) > 1:
        raise ContractError("CLAIM_PAYLOAD_COUNT: expected one review payload")
    tag = tagged[0][0] if tagged else None
    outside = reply
    if tag:
        body = tagged[0][1]
        pattern = rf"^```{tag}[ \t]*\n.*?\n```[ \t]*$"
        outside = re.sub(pattern, "", reply, count=1, flags=re.M | re.S)
    else:
        body = reply
    try:
        payload = yaml.safe_load(body)
    # The reply is untrusted: besides YAMLError, PyYAML's constructors raise ValueError, KeyError,
    # IndexError, AttributeError or OverflowError on bad scalars, and deep nesting RecursionError.
    except Exception as exc:
        if tag:
            raise ContractError("CLAIM_PAYLOAD_MALFORMED: review payload is not readable") from exc
        payload = None
    structured = isinstance(payload, dict)
    if not structured:
        if tag:
            decoded = yaml.safe_dump(payload, allow_unicode=True) if payload is not None else body
            outside += "\n" + decoded
        payload = {}
    elif not tag and (reply.lstrip().startswith("{") or any(key in payload for key in ("items", "findings", "evidence"))):
        outside = ""
    rows = payload.get("items", [])
    if not isinstance(rows, list):
        raise ContractError("CLAIM_PAYLOAD_MALFORMED: items must be a list")
    # Claims are checked per finding mapping; any other envelope would yield zero claims.
    findings = payload.get("findings", [])
    if not isinstance(findings, list) or not all(isinstance(finding, Mapping) for finding in findings):
        raise ContractError("CLAIM_PAYLOAD_MALFORMED: findings must be a list of mappings")
    working = {**payload, "items": [*rows, {
        "id": "review-prose", "verdict": "APPROVE", "finding": outside, "sources": "none",
    }]}
    sanitized, result = validate_item_claims(
        working, ledger_path=ledger_path, binding=binding, tool_events=tool_events,
    )
    sanitized["items"] = sanitized["items"][:-1]
    if "items" not in payload:
        sanitized.pop("items")
    if not structured:
        return reply, result
    rendered = (json.dumps(sanitized, ensure_ascii=False, indent=2) if tag in {"ukrainian-item-judgments", "json"}
                else yaml.safe_dump(sanitized, allow_unicode=True, sort_keys=False).rstrip())
    if not tag:
        return rendered + "\n", result
    return re.sub(pattern, lambda _: f"```{tag}\n{rendered}\n```", reply, count=1, flags=re.M | re.S), result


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

    ledger = attempt_hooks().ledger()
    indexed: dict[str, dict[str, Any]] = {}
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
                else:
                    foreign[rid] = record
            else:
                indexed[rid] = record

    if binding is None:
        for event in tool_events:
            rid = event.get("receipt_id")
            if isinstance(rid, str):
                indexed[rid] = dict(event)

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

    def result_texts(event: Mapping[str, Any]) -> tuple[str, ...]:
        value = event.get("result")
        if isinstance(value, str) and value.strip():
            return (value,)
        # Only the in-memory relay decoder emits a tuple. Historical and
        # bound ledger records hold one text result.
        return value if isinstance(value, tuple) else ()

    def text_claims(row: Mapping[str, Any], *, item: bool = False, finding: bool = False,
                    children_handled: bool = False) -> bool:
        nonlocal claims_total, claims_unsupported
        unsupported = False
        candidates = list(indexed.values())
        if "evidence" in row:
            references = row["evidence"]
            references = references if isinstance(references, list) else [references]
            receipts = {
                claim.get("receipt") or claim.get("receipt_id") for claim in references
                if _validate_claim(claim, require_quote=False)[0]
            }
            candidates = [event for rid, event in indexed.items() if rid in receipts]
        reference_roots = [("evidence",)]
        if children_handled:
            reference_roots.append(("broadened_searches",))
        if finding:
            reference_roots.extend((("source_conflict", "a"), ("source_conflict", "b"),
                                    ("unsupported_by_source", "searches")))

        def leaves(value: Any, path: tuple[str, ...] = ()) -> Iterator[tuple[tuple[str, ...], str]]:
            if isinstance(value, str):
                yield path, value
            elif isinstance(value, Mapping):
                for field, part in value.items():
                    field_path = (*path, str(field))
                    yield (*field_path, "__key__"), str(field)
                    reference = path in reference_roots
                    if not path and (item or finding) and field == "id" and isinstance(part, str):
                        continue
                    if not path and finding and field == "priority" and part in ("P0", "P1", "P2", "P3"):
                        continue
                    if finding and path == ("location",) and field == "path" and isinstance(part, str):
                        continue
                    if reference and field in {"receipt", "receipt_id"} and isinstance(part, str):
                        continue
                    if not path and finding and field == "expected" and isinstance(part, str):
                        continue
                    if field in {"quote", "quotes"} and (
                        (item and not path and (isinstance(part, str) or (
                            field == "quotes" and isinstance(part, list) and all(isinstance(quote, str) for quote in part)
                        ))) or (reference and isinstance(part, str))
                    ):
                        continue
                    # Only list rows are validated below; any other shape stays free text here.
                    if children_handled and not path and field in {"items", "findings"} and isinstance(part, list):
                        for child in part:
                            if not isinstance(child, Mapping):
                                yield from leaves(child, field_path)
                        continue
                    yield from leaves(part, field_path)
            elif isinstance(value, list):
                for part in value:
                    yield from leaves(part, path)

        ok_candidates = [
            event for event in candidates
            if isinstance(event.get("tool"), str)
            and isinstance(event.get("arguments"), Mapping)
            and event.get("status", "ok") == "ok"
            and result_texts(event)
        ]

        def _claim_supported(claim: str, *, is_sources: bool) -> bool:
            if any(claim_matches(claim, text) for event in ok_candidates for text in result_texts(event)):
                return True
            if is_sources:
                return False
            if _tool_result_supports_prose_claim(claim, ok_candidates, claim_matches):
                return True
            units = _split_prose_units(claim)
            cited_units = [unit for unit in units if _has_cited_fact(unit)]
            if not cited_units or (len(units) == 1 and cited_units[0] == claim):
                return False
            return all(
                any(claim_matches(unit, text) for event in ok_candidates for text in result_texts(event))
                or _tool_result_supports_prose_claim(unit, ok_candidates, claim_matches)
                for unit in cited_units
            )

        for path, text in leaves(row):
            claim_field = ".".join(path)
            is_sources = path[-1] == "sources"
            for claim in _cited_fact_clauses(text, sources=is_sources):
                claims_total += 1
                if _claim_supported(claim, is_sources=is_sources):
                    continue
                unsupported = True
                claims_unsupported += 1
                dropped.append({
                    "item_id": row.get("id"),
                    "claim": {claim_field: claim},
                    "reason": "claim_not_in_captured_output",
                    "captured_event_ids": [event.get("receipt_id") for event in candidates],
                    "uncaptured_event_ids": [
                        event.get("receipt_id") for event in indexed.values()
                        if not result_texts(event)
                    ],
                })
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
        claim_keys = set(claim) - {"category", "outcome"}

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
        if receipt not in indexed:
            return False, "receipt_not_found"
        rec = indexed[receipt]
        if rec.get("status", "ok") != "ok":
            return False, "event_not_successful"
        outputs = result_texts(rec)
        if not outputs:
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

        if text_claims(item_copy, item=True) and verdict == "APPROVED":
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
                text_claims(f_copy, finding=True)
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

    text_claims(payload, children_handled=True)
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

    return updated_payload, ClaimsValidationResult(
        claims_total=claims_total,
        claims_unsupported=claims_unsupported,
        unknown_items=unknown_items,
        dropped_claims=tuple(dropped),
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
    return "```ukrainian-item-judgments" in reply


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
    bodies = _fenced(reply, "ukrainian-item-judgments")
    if len(bodies) != 1:
        raise ContractError("ITEM_JUDGMENTS_MISSING: a declared item denominator needs one judgment block")
    try:
        payload = json_depth.loads(bodies[0], max_depth=_JSON_MAX_DEPTH)
    except json.JSONDecodeError as exc:
        raise ContractError(f"ITEM_JUDGMENTS_MALFORMED: {exc.msg}") from None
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
    outside = re.sub(
        r"^```ukrainian-item-judgments[ \t]*\n.*?\n```[ \t]*\n?",
        "",
        reply,
        count=1,
        flags=re.M | re.S,
    )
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

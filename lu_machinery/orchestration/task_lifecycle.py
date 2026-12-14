"""Canonical fleet task lifecycle, evidence, and closeout projection.

The module is deliberately split from the GitHub CLI adapter.  Everything here
is deterministic over a validated task-identity envelope, an immutable AC/evidence
ledger, and an injected observation.  Remote reads and explicitly authorized
mutations live in :mod:`scripts.orchestration.task_closeout`.
"""

from __future__ import annotations

import fcntl
import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeGuard

from jsonschema import Draft202012Validator, FormatChecker

from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import (
    MachineryConfigError,
    machinery_path,
    state_root,
)
from lu_machinery.common.task_store_paths import (
    kernel_follows_write_path,
    require_not_direct_task_store_path,
    write_path_spelling_error,
)
from lu_machinery.github_check_rollup import group_collapsed_by_name
from lu_machinery.orchestration import fleet_repos, issue_stream_audit, task_identity
from lu_machinery.review.review_contract import finding_supports_approval, unverified_follow_up_notes

SCHEMA_VERSION = "task-lifecycle.v1"
AC_SCHEMA_VERSION = "acceptance-criteria.v1"
OBSERVATION_SCHEMA_VERSION = "task-closeout-observation.v1"
TERMINAL_GOALS = frozenset({"merge", "deploy", "certify"})
DEFAULT_GIT_TIMEOUT_SECONDS = 30.0
# GitHub's web-flow signing key, published at https://github.com/web-flow.gpg.
# Pin the full fingerprint: signer names and unverified gpgsig headers are not proof.
GITHUB_WEB_FLOW_FINGERPRINT = "968479A1AFF927E37D1A566BB5690EEEBB952194"
GITHUB_WEB_FLOW_KEY_FILE = Path(__file__).with_name("github-web-flow.gpg")

STATES = (
    "ISSUE_LINKED",
    "ACS_FINALIZED",
    "IMPLEMENTATION_READY",
    "PR_OPEN",
    "REVIEW_REQUESTED",
    "CHANGES_REQUESTED",
    "REVIEW_PASSED",
    "CI_PASSED",
    "MERGED",
    "DEPLOYED",
    "CERTIFIED",
    "ISSUE_CLOSED",
    "CLEANED_UP",
    "BLOCKED_WITH_RECEIPT",
)
STATE_RANK = {state: index for index, state in enumerate(STATES[:-1])}
EVIDENCE_TYPES = frozenset(
    {
        "command",
        "test",
        "review",
        "behavior_proof",
        "ci",
        "github",
        "deployment",
        "certification",
        "follow_up",
        "cleanup",
        "document",
    }
)
CURRENT_HEAD_EVIDENCE = EVIDENCE_TYPES - {"follow_up", "cleanup"}
PROTECTED_PATH_PATTERNS = (
    ".python-version",
    ".yamllint",
    ".markdownlint.json",
    "curriculum/l2-uk-en/**/status/*.json",
    "curriculum/l2-uk-en/**/audit/*-review.md",
    "curriculum/l2-uk-en/**/review/*-review.md",
    "docs/*-STATUS.md",
    "data/telemetry/**",
)
FORBIDDEN_RECEIPT_PATH_MARKERS = (
    "/status/",
    "/audit/",
    "/review/",
    "-review.md",
    "/telemetry/",
    "/data/telemetry/",
)

_SCHEMA_PATH = machinery_path("schemas/task-lifecycle.v1.schema.json")
_SCHEMA = json_depth.loads(_SCHEMA_PATH.read_text(encoding="utf-8"), max_depth=512)
_VALIDATOR = Draft202012Validator(_SCHEMA, format_checker=FormatChecker())
# Preserve the legacy bold-ID grammar, adding observed numeric suffix IDs.
_AC_RE = re.compile(
    r"^- \[(?P<checked>[ xX])\] \*\*(?P<id>[A-Z][A-Z0-9_-]{1,31}|AC-[0-9]+[a-zA-Z]+)"
    r"\*\*\s+[—-]\s+(?P<text>.+?)\s*$"
)
_PLAIN_AC_RE = re.compile(
    r"^- \[(?P<checked>[ xX])\] (?P<id>AC-(?:[A-Z0-9][A-Z0-9_-]{0,28}|[0-9]+[a-zA-Z]+))"
    r"(?:\s*:\s*|\s+(?![:\s]))(?P<text>\S.*?)\s*$"
)
_AC_LIKE_CHECKBOX_RE = re.compile(r"^[-*+]\s*\[[^\]]*\]\s*[*_`]*AC(?=[^A-Za-z]|$)", re.IGNORECASE)
_SAFE_FAMILY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,99}$")
_GITHUB_URL_RE = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(.+)", re.ASCII)
_REPOSITORY_IDENTITY_FIELDS = frozenset({"repository", "github_issue_url", "stream_epic_url"})


def _match_ac_checkbox_line(line: str) -> re.Match[str] | None:
    """The one definition of a stable-ID AC checkbox line, bold or plain.

    Shared by :func:`parse_issue_acceptance_criteria` and
    :func:`check_ac_checkbox` so the parser and the sync-acs writer can never
    drift apart: a line the parser reads as criterion ``X`` is exactly the
    line the writer checks off for ``X``.
    """
    normalized = line.strip()
    return _AC_RE.fullmatch(normalized) or _PLAIN_AC_RE.fullmatch(normalized)


class LifecycleError(ValueError):
    """The lifecycle ledger or requested transition violates the contract."""


class EvidencePolicyError(LifecycleError):
    """A stable refusal code for AC reuse and evidence-policy correction."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")


class MalformedAcceptanceCriterion(LifecycleError):
    """A checkbox line the parser rejects (malformed, duplicate or oversized); carries the line."""

    def __init__(self, message: str, *, line_number: int, line: str):
        super().__init__(message)
        self.line_number = line_number
        self.line = line


NO_ACCEPTANCE_CRITERIA = "issue body has no stable-ID acceptance criteria"


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value: Any) -> str:
    payload = value if isinstance(value, str) else canonical_json(value)
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _clean_text(value: Any, label: str, *, maximum: int = 4000) -> str:
    cleaned = " ".join(str(value or "").split())
    if not cleaned:
        raise LifecycleError(f"{label} must be non-empty")
    if len(cleaned) > maximum:
        raise LifecycleError(f"{label} exceeds {maximum} characters")
    return cleaned


def _pr_url(repository: str, number: int) -> str:
    return f"https://github.com/{repository}/pull/{number}"


def lifecycle_id(identity: Mapping[str, Any]) -> str:
    # This digest addresses stored ledgers. Repository comparisons use the fleet catalog separately.
    canonical = task_identity.validate_identity(identity)
    issue = canonical.get("github_issue_number")
    if issue is None:
        raise LifecycleError("non-trivial lifecycle work requires a GitHub issue")
    scope = {
        "repository": canonical["repository"],
        "issue": issue,
        "stream_epic": canonical["stream_epic"],
    }
    epic_url = canonical["stream_epic_url"]
    local_url = stream_epic_url(canonical["repository"], canonical["stream_epic"])
    if epic_url and epic_url.casefold() != local_url.casefold():
        scope["stream_epic_url"] = epic_url
    return digest(scope)


def stream_epic_url(repository: str, number: int) -> str:
    return f"https://github.com/{repository}/issues/{number}"


def _epic_repository_slugs(epic_repository: str) -> tuple[str, ...]:
    """Both baked slugs of the epic's repository; an unreadable fleet catalog matches nothing."""
    try:
        return fleet_repos.repository_slugs(epic_repository)
    except fleet_repos.FleetRepoError:
        return ()


def _repository_key(repository: str) -> str:
    """One comparison key per repository: either baked slug of a fleet row keys as that row.

    Live reads after a transfer name the destination slug while ledgers keep the one they were
    recorded with. A non-ASCII spelling keeps its raw form, so casefold never maps a look-alike
    such as U+212A onto an ASCII slug.
    """
    if not repository.isascii():
        return repository
    slugs = _epic_repository_slugs(repository)
    return (slugs[0] if slugs else repository).casefold()


def stream_epic_url_matches(identity: Mapping[str, Any], epic_repository: str) -> bool:
    url = identity["stream_epic_url"]
    slugs = _epic_repository_slugs(epic_repository)
    if url is None:
        repository = identity["repository"]
        return repository_identity_valid(repository) and any(
            repository.casefold() == slug.casefold() for slug in slugs
        )
    # Slugs are ASCII; casefold would map look-alikes such as U+212A onto them.
    return isinstance(url, str) and url.isascii() and any(
        url.casefold() == stream_epic_url(slug, identity["stream_epic"]).casefold() for slug in slugs
    )


def _same_repository(left: object, right: object) -> bool:
    left_slug = fleet_repos.ascii_repo_slug(left, strip=False)
    right_slug = fleet_repos.ascii_repo_slug(right, strip=False)
    return left_slug is not None and right_slug is not None and fleet_repos.same_repository(left_slug, right_slug)


def _github_url_parts(url: object) -> tuple[str, str] | None:
    match = _GITHUB_URL_RE.fullmatch(url) if isinstance(url, str) and url.isascii() else None
    return (match[1], match[2]) if match else None


def _github_path(url: object, repository: str) -> str | None:
    parts = _github_url_parts(url)
    return parts[1] if parts and _same_repository(parts[0], repository) else None


def _issue_url_matches(identity: Mapping[str, Any], url: object) -> bool:
    return _github_path(url, identity["repository"]) == f"issues/{identity['github_issue_number']}"


def _epic_repository(identity: Mapping[str, Any]) -> str | None:
    url = identity["stream_epic_url"]
    if url is None:
        return fleet_repos.ascii_repo_slug(identity["repository"], strip=False)
    # Keep the stream-epic URL's existing ASCII case-insensitive comparison.
    parts = _github_url_parts(url.lower()) if isinstance(url, str) and url.isascii() else None
    return parts[0] if parts and parts[1] == f"issues/{identity['stream_epic']}" else None


def same_lifecycle_scope(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """Compare the issue and governing epic of two validated lifecycle identities."""
    return (
        left["github_issue_number"] == right["github_issue_number"]
        and left["stream_epic"] == right["stream_epic"]
        and _same_repository(left["repository"], right["repository"])
        and _same_repository(_epic_repository(left), _epic_repository(right))
    )


def same_task_identity(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """Keep the exact thread and task fields while allowing either repository spelling."""
    return same_lifecycle_scope(left, right) and (
        {key: value for key, value in left.items() if key not in _REPOSITORY_IDENTITY_FIELDS}
        == {key: value for key, value in right.items() if key not in _REPOSITORY_IDENTITY_FIELDS}
    )


def stream_registry_target(repository: str, *, require_active_slug: bool = False) -> tuple[str, str | None]:
    """Bind a fleet repository to ``(active_slug, non_default_repo_key)`` in one A01 resolution.

    Either baked slug of a transferred row binds by default so ledgers recorded before a selector
    flip stay valid. Callers validating operator-supplied targets pass ``require_active_slug=True``.
    """
    if not repository_identity_valid(repository):
        raise LifecycleError("task repository is not configured in the fleet")
    try:
        catalog = fleet_repos.load_fleet_repos()
        active = fleet_repos.resolve_active_fleet_repo(repository, repos=catalog)
        default_key = fleet_repos.default_repo_key(catalog)
    except fleet_repos.FleetRepoError as exc:
        raise LifecycleError(f"task repository is not configured in the fleet: {exc}") from None
    if require_active_slug and active.active_github.casefold() != repository.casefold():
        raise LifecycleError(
            f"task repository {repository!r} is not the active fleet slug ({active.active_github!r})"
        )
    if not repository_identity_valid(active.active_github):
        raise LifecycleError("issue-stream registry must have one configured repository")
    if active.repo.role == "public-monorepo" or active.repo.default:
        return active.active_github, None
    try:
        has_own_roots = issue_stream_audit.repo_has_roots(
            active.repo.key,
            issue_stream_audit.default_registry_path(),
            default_key=default_key,
        )
    except (OSError, ValueError) as exc:
        raise LifecycleError(f"cannot load the issue-stream registry: {exc}") from None
    if has_own_roots:
        return active.active_github, active.repo.key
    owners = [repo for repo in catalog.values() if repo.role == "public-monorepo"]
    if len(owners) != 1:
        raise LifecycleError("issue-stream registry must have one configured repository")
    try:
        owner_active = fleet_repos.resolve_active_fleet_repo(owners[0].key, repos=catalog)
    except fleet_repos.FleetRepoError as exc:
        raise LifecycleError(f"issue-stream registry repository could not be resolved: {exc}") from None
    if not repository_identity_valid(owner_active.active_github):
        raise LifecycleError("issue-stream registry must have one configured repository")
    return owner_active.active_github, None


def stream_registry_repository(repository: str, *, require_active_slug: bool = False) -> str:
    """Bind a fleet repository to the active slug that owns its stream roots."""
    return stream_registry_target(repository, require_active_slug=require_active_slug)[0]


_DEFAULT_STREAM_REGISTRY_REPOSITORY = stream_registry_repository


def membership_needs_audit(
    native_parent_epic: int | None,
    registered_epics: list[int],
    *,
    repository: str,
    epic_repository: str,
    native_parent_repository: str | None,
) -> bool:
    """Consult the repository-local audit only for body or native-chain evidence."""
    return _repository_key(repository) == _repository_key(epic_repository) and (
        native_parent_epic is None
        or (
            repository_identity_valid(native_parent_repository)
            and _repository_key(native_parent_repository) == _repository_key(epic_repository)
            and native_parent_epic not in registered_epics
        )
    )


_AUDIT_UNAVAILABLE = "fresh issue-stream membership audit evidence is missing, stale, or malformed"


def _fresh_membership_audit(
    membership_report: Mapping[str, Any] | None, max_age_s: int
) -> tuple[Mapping[str, Any] | None, str | None]:
    """Return ``(validated_report, None)`` or ``(None, refusal_reason)``."""
    if isinstance(membership_report, dict) and not issue_stream_audit.membership_report_is_complete(membership_report):
        # Same predicate as validate_membership_report (#8661): the flag must
        # be boolean True and incomplete_nodes must be a list. A missing flag
        # or the string "false" is unverified, not a finished traversal.
        unread = issue_stream_audit.unread_membership_nodes(membership_report)
        nodes_desc = ", ".join(f"#{n}" for n in sorted(unread)) if unread else "unknown"
        return None, f"fresh issue-stream membership audit traversal is incomplete (unread nodes: {nodes_desc})"
    validated_report = issue_stream_audit.validate_membership_report(membership_report, max_age_s)
    if validated_report is None:
        return None, _AUDIT_UNAVAILABLE
    return validated_report, None


def _dispatch_membership(stream_epic: int) -> dict[str, Any]:
    return {"valid": True, "method": "dispatch", "epic": stream_epic, "generated_at": None, "digest": None, "reason": None}


def _resolve_native_chain(
    *,
    repository: str,
    issue_number: int,
    stream_epic: int,
    native_parent_epic: int,
    membership_report: Mapping[str, Any] | None,
    max_age_s: int,
    allow_dispatch_fallback: bool,
) -> dict[str, Any]:
    """Accept a native descendant reached through unregistered epics (#9783).

    Reuses the audit's own native-chain resolution: ``issue_stream_audit``
    walks native sub-issues down from every registered epic (stopping at other
    registered epics) and records ``via: "native"`` for each descendant. The
    issue must resolve that way to exactly the identity's epic, and its live
    native parent must resolve the same way, so the audit and the current
    GitHub parentage agree on the chain.
    """
    prefix = f"native parent #{native_parent_epic} is not a registered stream epic and "
    validated_report, failure = _fresh_membership_audit(membership_report, max_age_s)
    if validated_report is None:
        if allow_dispatch_fallback and failure == _AUDIT_UNAVAILABLE:
            return _dispatch_membership(stream_epic)
        return {
            "valid": False,
            "method": None,
            "epic": None,
            "generated_at": None,
            "digest": None,
            "reason": prefix + str(failure),
        }
    failure = repository_evidence_refusal(
        repository, validated_report.get("repository"), source="membership audit"
    )
    if failure is not None:
        return _membership_refusal(prefix + failure)
    generated_at = validated_report.get("generated_at")
    index = validated_report.get("effective_membership") or {}
    evidence_digest = digest(index)
    entry = index.get(str(issue_number))
    parent_entry = index.get(str(native_parent_epic))
    reason: str | None = None
    if not isinstance(entry, dict) or entry.get("via") != "native":
        reason = "the fresh membership audit does not resolve the issue through a native sub-issue chain"
    elif not entry.get("unique_stream"):
        reason = "the native sub-issue chain is multi-homed across more than one registered epic"
    elif entry.get("epics") != [stream_epic]:
        reason = "the native sub-issue chain reaches a different registered epic than the identity's stream epic"
    elif not (
        isinstance(parent_entry, dict)
        and parent_entry.get("via") == "native"
        and parent_entry.get("epics") == [stream_epic]
    ):
        reason = "the native parent is not itself a native descendant of the identity's stream epic in the fresh audit"
    if reason is not None:
        return {
            "valid": False,
            "method": None,
            "epic": None,
            "generated_at": generated_at,
            "digest": evidence_digest,
            "reason": prefix + reason,
        }
    return {
        "valid": True,
        "method": "native_chain",
        "epic": stream_epic,
        "generated_at": generated_at,
        "digest": evidence_digest,
        "reason": None,
    }


def _membership_refusal(reason: str) -> dict[str, Any]:
    return {
        "valid": False, "method": None, "epic": None,
        "generated_at": None, "digest": None, "reason": reason,
    }


def repository_identity_valid(repository: object) -> TypeGuard[str]:
    """Require a typed owner/name identity, never an issue-number inference."""
    return isinstance(repository, str) and re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) is not None


def repository_evidence_refusal(repository: str, evidence_repository: object, *, source: str) -> str | None:
    """Bind membership evidence to a typed repository, without inference."""
    if not repository_identity_valid(repository):
        return "task repository identity is malformed"
    if not repository_identity_valid(evidence_repository):
        return f"{source} repository is missing or malformed"
    # Both spellings passed the ASCII slug check above; either baked slug of the task's row is that row
    # (a ledger recorded before a transfer meets a live read naming the destination slug).
    if _repository_key(evidence_repository) != _repository_key(repository):
        return f"{source} repository does not match the task identity"
    return None


def resolve_live_ancestry(
    *,
    repository: str,
    issue_number: int,
    stream_epic: int,
    registered_epics: list[int] | None,
    read_parent: Callable[[str, int], Mapping[str, Any] | None],
    epic_repository: str | None = None,
    membership_report: Mapping[str, Any] | None = None,
    max_age_s: int = 3600,
    allow_dispatch_fallback: bool = False,
) -> dict[str, Any]:
    """Read at most eight qualified parents to the first registered root (#9794).

    A read failure is a refusal. The injected reader returns a qualified parent
    with ``number`` and ``repository``, or None only after a successful target
    read explicitly returned ``parent: null``. Only that target null permits
    body evidence from the same invocation's live audit, repository and registry.
    Callers carry the in-memory report; this function never audits or reads a cache.
    For a merged task's original issue, a confirmed null parent and an unavailable
    audit can use the registered epic in the existing task identity.
    """
    if not repository_identity_valid(repository):
        return _membership_refusal("live ancestry repository identity is malformed")
    epic_repository = repository if epic_repository is None else epic_repository
    if not repository_identity_valid(epic_repository):
        return _membership_refusal("issue-stream registry repository identity is malformed")
    if not isinstance(registered_epics, list) or stream_epic not in registered_epics:
        return _membership_refusal("identity stream epic is absent from the registered issue-stream epics")
    local_repo = _repository_key(repository)
    epic_repo = _repository_key(epic_repository)
    current = issue_number
    visited = {current}
    for _ in range(issue_stream_audit._MAX_SUBISSUE_DEPTH):
        try:
            parent = read_parent(repository, current)
        except (LifecycleError, OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
            return _membership_refusal(f"live ancestry parent of #{current} could not be read")
        if parent is None:
            if current != issue_number or (membership_report is None and not allow_dispatch_fallback):
                return _membership_refusal(f"live ancestry parent of #{current} is missing")
            if local_repo != epic_repo:
                return _membership_refusal("live body membership audit cannot prove cross-repository ancestry")
            report, failure = _fresh_membership_audit(membership_report, max_age_s)
            if report is None:
                if allow_dispatch_fallback and failure == _AUDIT_UNAVAILABLE:
                    return _dispatch_membership(stream_epic)
                return _membership_refusal(str(failure))
            failure = repository_evidence_refusal(
                repository, report.get("repository"), source="live body membership audit"
            )
            if failure is not None:
                return _membership_refusal(failure)
            # An unresolved root skipped its checklist. It cannot rule out a
            # second body owner, even though the reporting audit stays complete.
            for warning in report.get("warnings") or ():
                if warning["code"] == "unresolved_subissue" and (
                    warning.get("issue") in registered_epics
                    or not isinstance(warning.get("issue"), int)
                    or isinstance(warning.get("issue"), bool)
                    or warning["issue"] < 1
                ):
                    return _membership_refusal("live body membership audit has an unresolved unread root checklist")
            entry = report["effective_membership"].get(str(issue_number))
            if not (
                isinstance(entry, dict)
                and entry.get("via") == "body"
                and entry.get("epics") == [stream_epic]
                and entry.get("unique_stream") is True
            ):
                return _membership_refusal("live body membership requires exact unique body evidence for the claimed epic")
            return {
                "valid": True, "method": "body", "epic": stream_epic,
                "generated_at": report["generated_at"],
                "digest": digest(report["effective_membership"]), "reason": None,
            }
        if not isinstance(parent, Mapping) or not repository_identity_valid(parent.get("repository")):
            return _membership_refusal("live ancestry parent repository identity is malformed")
        parent_repo = _repository_key(parent["repository"])
        number = parent.get("number")
        if not isinstance(number, int) or isinstance(number, bool) or number < 1:
            return _membership_refusal("live ancestry parent number is malformed")
        if parent_repo == local_repo and number in visited:
            return _membership_refusal("live ancestry is cyclic")
        if parent_repo == epic_repo and number in registered_epics:
            if number != stream_epic:
                return _membership_refusal("live ancestry reaches a different registered stream epic")
            return {
                "valid": True, "method": "native_chain", "epic": stream_epic,
                "generated_at": None, "digest": None, "reason": None,
            }
        if local_repo != epic_repo:
            return _membership_refusal("cross-repository live ancestry requires a direct registered parent")
        if parent_repo != local_repo:
            return _membership_refusal("live ancestry crosses a repository boundary")
        visited.add(number)
        current = number
    return _membership_refusal("live ancestry exceeds the maximum sub-issue depth")


def resolve_membership(
    *,
    issue_number: int,
    stream_epic: int,
    native_parent_epic: int | None,
    repository: str,
    native_parent_repository: str | None,
    registered_epics: list[int] | None,
    membership_report: Mapping[str, Any] | None,
    epic_repository: str | None = None,
    max_age_s: int = 3600,
    allow_dispatch_fallback: bool = False,
) -> dict[str, Any]:
    """Canonical native-or-unique-body membership proof (issue #6028).

    This is the ONE validator every membership gate in the fleet must call:
    lifecycle initialization (``task_closeout.cmd_init``), observation/
    reconciliation (:func:`evaluate`), and every remote mutation gate
    (``task_closeout._assert_mutation_ready``) — so drift discovered by any
    one of them is enforced identically by all the others.

    Epic numbers are scoped to the registry's repository, which defaults to
    the issue repository for same-repository evidence. A foreign native parent
    must itself be a registered epic. Snapshot agreement is
    read-only evidence; membership-reliant writes additionally require
    :func:`resolve_live_ancestry`, including transferred-scope follow-ups.
    Audit evidence on either snapshot path must name the same repository.

    Native GitHub sub-issue parentage is authoritative and takes precedence
    over any body-derived evidence: if ``native_parent_epic`` is set at all,
    the native chain alone decides the outcome, never a fall-through to body
    evidence. A native parent equal to ``stream_epic`` is accepted; a native
    parent that is a different registered stream epic is a hard rejection. A
    native parent that is NOT a registered stream epic (#9783) is accepted
    only when the fresh, complete audit resolves this exact issue — and the
    parent — ``via: "native"`` to exactly ``stream_epic``. Only when there is
    NO native parent does a fresh ``issue_stream_audit`` effective-membership
    proof get consulted for body evidence, and only when it resolves this
    exact issue to exactly one effective epic equal to ``stream_epic``. That
    proof is sourced entirely from the epic-side checklist/reference
    ``issue_stream_audit`` already interprets — never from the child issue's
    own body, so a child's own ``Refs #<epic>`` prose can never establish
    membership here.

    Fails **closed** — ``valid: False`` — for every failure mode: the
    identity's stream epic absent from the registry, a native parent that
    disagrees, and (for the native-chain and body paths) audit evidence that
    is missing, stale, malformed, incomplete, orphaned, wrong-epic,
    multi-homed, or otherwise ambiguous. Closeout of a merged task may opt in
    to the epic in its existing task identity if the audit is unavailable.

    The return value always carries the four AC-PROVENANCE fields — method
    (``"native"`` / ``"native_chain"`` / ``"body"`` / ``"dispatch"`` / ``None``), epic, the
    audit's ``generated_at``, and a deterministic digest of the
    effective-membership index that was consulted — so every caller can
    persist identical provenance regardless of which path accepted (or
    rejected) the proof.
    """
    epic_repository = repository if epic_repository is None else epic_repository
    if not repository_identity_valid(epic_repository):
        return _membership_refusal("issue-stream registry repository identity is malformed")
    if not isinstance(registered_epics, list) or stream_epic not in registered_epics:
        return _membership_refusal("identity stream epic is absent from the registered issue-stream epics")
    if not repository_identity_valid(repository):
        return _membership_refusal("task repository identity is malformed")
    local_repo = _repository_key(repository)
    epic_repo = _repository_key(epic_repository)
    if native_parent_epic is not None:
        if not repository_identity_valid(native_parent_repository):
            return _membership_refusal("native parent repository identity is missing or malformed")
        if type(native_parent_epic) is not int or native_parent_epic < 1:
            return _membership_refusal("native parent number is malformed")
        parent_repo = _repository_key(native_parent_repository)
        if parent_repo == epic_repo and native_parent_epic == stream_epic:
            return {
                "valid": True,
                "method": "native",
                "epic": stream_epic,
                "generated_at": None,
                "digest": None,
                "reason": None,
            }
        if parent_repo == epic_repo and native_parent_epic in registered_epics:
            return {
                "valid": False,
                "method": None,
                "epic": native_parent_epic,
                "generated_at": None,
                "digest": None,
                "reason": (
                    "issue has a native parent epic that differs from the identity's exact registered stream epic"
                ),
            }
        if local_repo != epic_repo:
            return _membership_refusal("cross-repository native ancestry requires a direct registered parent")
        if parent_repo != local_repo:
            return _membership_refusal("native ancestry crosses a repository boundary")
        return _resolve_native_chain(
            repository=repository,
            issue_number=issue_number,
            stream_epic=stream_epic,
            native_parent_epic=native_parent_epic,
            membership_report=membership_report,
            max_age_s=max_age_s,
            allow_dispatch_fallback=allow_dispatch_fallback,
        )
    if local_repo != epic_repo:
        return _membership_refusal("membership audit cannot prove cross-repository ancestry")
    validated_report, failure = _fresh_membership_audit(membership_report, max_age_s)
    if validated_report is None:
        if allow_dispatch_fallback and failure == _AUDIT_UNAVAILABLE:
            return _dispatch_membership(stream_epic)
        return {
            "valid": False,
            "method": None,
            "epic": None,
            "generated_at": None,
            "digest": None,
            "reason": failure,
        }
    failure = repository_evidence_refusal(
        repository, validated_report.get("repository"), source="membership audit"
    )
    if failure is not None:
        return _membership_refusal(failure)
    generated_at = validated_report.get("generated_at")
    index = validated_report.get("effective_membership") or {}
    evidence_digest = digest(index)
    entry = index.get(str(issue_number))
    if not isinstance(entry, dict) or not entry.get("unique_stream"):
        return {
            "valid": False,
            "method": None,
            "epic": None,
            "generated_at": generated_at,
            "digest": evidence_digest,
            "reason": "issue is orphaned or ambiguously multi-homed in the fresh membership audit",
        }
    if stream_epic not in (entry.get("epics") or []):
        return {
            "valid": False,
            "method": None,
            "epic": None,
            "generated_at": generated_at,
            "digest": evidence_digest,
            "reason": ("membership audit resolves the issue to a different epic than the identity's exact stream epic"),
        }
    return {
        "valid": True,
        "method": entry.get("via"),
        "epic": stream_epic,
        "generated_at": generated_at,
        "digest": evidence_digest,
        "reason": None,
    }


def parse_issue_acceptance_criteria(body: str) -> list[dict[str, Any]]:
    """Parse stable-ID issue checkboxes in their authoritative order."""
    criteria: list[dict[str, Any]] = []
    seen: set[str] = set()
    for line_number, raw_line in enumerate(str(body or "").splitlines(), start=1):
        line = raw_line.strip()
        try:
            match = _match_ac_checkbox_line(line)
            if not match:
                if _AC_LIKE_CHECKBOX_RE.match(line):
                    raise LifecycleError("malformed AC-like acceptance criterion checkbox in issue body")
                continue
            ac_id = match.group("id")
            if len(ac_id) > 32:
                raise LifecycleError("acceptance criterion ID exceeds 32 characters")
            if ac_id in seen:
                raise LifecycleError(f"duplicate acceptance criterion ID in issue body: {ac_id}")
            seen.add(ac_id)
            text = _clean_text(match.group("text"), f"acceptance criterion {ac_id}")
        except LifecycleError as exc:
            raise MalformedAcceptanceCriterion(str(exc), line_number=line_number, line=line) from None
        criteria.append({"id": ac_id, "text": text, "checked": match.group("checked").lower() == "x"})
    if not criteria:
        raise LifecycleError(NO_ACCEPTANCE_CRITERIA)
    return criteria


def check_ac_checkbox(body: str, ac_id: str) -> str:
    """Mark the checkbox line of criterion ``ac_id`` as checked.

    Uses the same line grammar as :func:`parse_issue_acceptance_criteria`
    (through :func:`_match_ac_checkbox_line`), so bold (``**AC-01** — …``) and
    plain (``AC-01: …`` / ``AC-01 …``) IDs are found identically, ``AC-1``
    never matches the ``AC-10`` line, and an ID mentioned inside another
    criterion's text is never checked. Already-checked lines, lines of other
    criteria, indentation, and the trailing newline are preserved
    byte-for-byte.
    """
    text = str(body or "")
    lines = text.splitlines()
    for index, raw_line in enumerate(lines):
        match = _match_ac_checkbox_line(raw_line)
        if match is None or match.group("id") != ac_id or match.group("checked").lower() == "x":
            continue
        prefix = raw_line[: len(raw_line) - len(raw_line.lstrip())]
        content = raw_line.lstrip()
        lines[index] = prefix + "- [x]" + content[5:]
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def ac_content_hash(criteria: list[Mapping[str, Any]]) -> str:
    projection = [
        {
            "id": item["id"],
            "text": item["text"],
            "applicable": item["applicable"],
            "due_state": item["due_state"],
            "required_evidence": list(item["required_evidence"]),
            "behavior_proof_required": item["behavior_proof_required"],
        }
        for item in criteria
    ]
    return digest(projection)


def build_ac_snapshot(
    issue_body: str,
    policy: Mapping[str, Mapping[str, Any]],
    *,
    finalized_at: str,
) -> dict[str, Any]:
    parsed = parse_issue_acceptance_criteria(issue_body)
    parsed_ids = [item["id"] for item in parsed]
    policy_ids = list(policy)
    missing = [ac_id for ac_id in parsed_ids if ac_id not in policy]
    extra = [ac_id for ac_id in policy_ids if ac_id not in parsed_ids]
    if missing or extra:
        raise LifecycleError(f"AC policy mismatch: missing={missing}, extra={extra}")

    criteria: list[dict[str, Any]] = []
    for item in parsed:
        ac_id = item["id"]
        spec = policy[ac_id]
        due_state = str(spec.get("due_state") or "")
        if due_state not in STATE_RANK or due_state in {
            "ISSUE_LINKED",
            "ACS_FINALIZED",
            "PR_OPEN",
            "REVIEW_REQUESTED",
            "CHANGES_REQUESTED",
        }:
            raise LifecycleError(f"{ac_id}: invalid evidence due state {due_state!r}")
        required = list(spec.get("required_evidence") or [])
        if not required or any(kind not in EVIDENCE_TYPES for kind in required):
            raise LifecycleError(f"{ac_id}: required_evidence must contain supported evidence types")
        if len(required) != len(set(required)):
            raise LifecycleError(f"{ac_id}: required_evidence contains duplicates")
        criteria.append(
            {
                "id": ac_id,
                "text": item["text"],
                "applicable": bool(spec.get("applicable", True)),
                "due_state": due_state,
                "required_evidence": required,
                "behavior_proof_required": bool(spec.get("behavior_proof_required", False)),
            }
        )
    return {
        "schema_version": AC_SCHEMA_VERSION,
        "content_hash": ac_content_hash(criteria),
        "finalized_at": finalized_at,
        "criteria": criteria,
    }


def build_lifecycle(
    identity: Mapping[str, Any],
    *,
    author_family: str,
    ac_snapshot: Mapping[str, Any],
    required_checks: list[str],
    now: str,
    pr_number: int | None = None,
    migration_source: str = "explicit",
    legacy: bool = False,
) -> dict[str, Any]:
    canonical_identity = task_identity.validate_identity(identity)
    terminal_goal = canonical_identity["terminal_goal"]
    if terminal_goal not in TERMINAL_GOALS:
        raise LifecycleError("implementation lifecycle requires terminal goal merge, deploy, or certify")
    issue = canonical_identity.get("github_issue_number")
    epic = canonical_identity.get("stream_epic")
    if issue is None or epic is None:
        raise LifecycleError("implementation lifecycle requires an issue linked to one stream epic")
    family = _clean_text(author_family, "author family", maximum=100)
    if not _SAFE_FAMILY_RE.fullmatch(family):
        raise LifecycleError("author family contains unsupported characters")
    checks = [_clean_text(value, "required check", maximum=200) for value in required_checks]
    if not checks or len(checks) != len(set(checks)):
        raise LifecycleError("required checks must be a non-empty unique list")
    snapshot = deepcopy(dict(ac_snapshot))
    ledger = {
        "schema_version": SCHEMA_VERSION,
        "lifecycle_id": lifecycle_id(canonical_identity),
        "identity": canonical_identity,
        "terminal_goal": terminal_goal,
        "current_state": "ISSUE_LINKED",
        "author_family": family,
        "pr": {
            "number": pr_number,
            "url": _pr_url(canonical_identity["repository"], pr_number) if pr_number else None,
        },
        "ac_snapshot": snapshot,
        "evidence": [],
        "required_checks": checks,
        "remaining_scope": {
            "status": "none",
            "summary": "",
            "follow_up_issue": None,
            "follow_up_stream_epic": None,
            "evidence_ids": [],
        },
        "observation_receipts": [],
        "mutation_receipts": [],
        "created_at": now,
        "updated_at": now,
        "migration": {
            "source": _clean_text(migration_source, "migration source", maximum=100),
            "legacy": legacy,
            "migrated_at": now if legacy else None,
        },
    }
    return validate_lifecycle(ledger)


def _schema_errors(payload: Mapping[str, Any]) -> list[str]:
    errors = sorted(_VALIDATOR.iter_errors(payload), key=lambda item: list(item.absolute_path))
    rendered: list[str] = []
    for error in errors:
        location = ".".join(str(part) for part in error.absolute_path) or "<root>"
        rendered.append(f"{location}: {error.message}")
    return rendered


def _evidence_payload(record: Mapping[str, Any]) -> dict[str, Any]:
    return {key: deepcopy(value) for key, value in record.items() if key != "id"}


def _receipt_event_payload(record: Mapping[str, Any]) -> dict[str, Any]:
    return {key: deepcopy(value) for key, value in record.items() if key != "id"}


def _utc_timestamp(value: str) -> datetime:
    try:
        timestamp = datetime.fromisoformat(value.upper().replace("Z", "+00:00"))
    except ValueError as exc:
        raise LifecycleError("correction chronology requires a valid timestamp") from exc
    if timestamp.tzinfo is None:
        raise LifecycleError("correction chronology requires a timezone-aware timestamp")
    return timestamp.astimezone(UTC)


def _validate_behavior_proof_reference_shape(details: Mapping[str, Any]) -> dict[str, str]:
    reference = details.get("behavior_proof_receipt")
    if not isinstance(reference, Mapping):
        raise LifecycleError("behavior-proof evidence requires details.behavior_proof_receipt")
    required = {"receipt_path", "receipt_sha256", "input_sha256", "target_sha"}
    if set(reference) != required:
        raise LifecycleError(
            "behavior-proof receipt reference requires only receipt_path, receipt_sha256, input_sha256, and target_sha"
        )
    normalized = {key: str(reference.get(key) or "") for key in sorted(required)}
    receipt_path = Path(normalized["receipt_path"]).expanduser()
    if not receipt_path.is_absolute():
        raise LifecycleError("behavior-proof receipt path must be absolute")
    slash_path = str(receipt_path).replace("\\", "/")
    if any(marker in slash_path for marker in FORBIDDEN_RECEIPT_PATH_MARKERS):
        raise LifecycleError("behavior-proof receipt path is a forbidden generated-artifact path")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", normalized["receipt_sha256"]):
        raise LifecycleError("behavior-proof receipt digest must be sha256:<64 lowercase hex>")
    if not re.fullmatch(r"[0-9a-f]{64}", normalized["input_sha256"]):
        raise LifecycleError("behavior-proof target-input fingerprint must be 64 lowercase hex")
    if not re.fullmatch(r"[0-9a-f]{40}", normalized["target_sha"]):
        raise LifecycleError("behavior-proof target SHA must be 40 lowercase hex")
    return normalized


def _validate_evidence_type_corrections(ledger: Mapping[str, Any]) -> None:
    expected_snapshot = ledger["ac_snapshot"]
    latest_time: datetime | None = None
    seen: set[str] = set()
    for record in reversed(ledger.get("evidence_type_corrections", [])):
        if record["id"] != digest(_receipt_event_payload(record)):
            raise LifecycleError("evidence-type correction digest is invalid")
        if record["id"] in seen:
            raise LifecycleError("duplicate evidence-type correction")
        seen.add(record["id"])
        if record["new_snapshot"] != expected_snapshot:
            raise LifecycleError("evidence-type correction snapshot chain is broken")
        old = record["old_snapshot"]
        if old["content_hash"] != ac_content_hash(old["criteria"]):
            raise LifecycleError("evidence-type correction old snapshot hash is invalid")
        expected = deepcopy(old)
        targets = [item for item in expected["criteria"] if item["id"] == record["ac_id"]]
        if len(targets) != 1 or targets[0]["required_evidence"] != record["old_types"]:
            raise LifecycleError("evidence-type correction does not match its old criterion")
        if record["old_types"] == record["new_types"]:
            raise LifecycleError("evidence-type correction must change required evidence")
        targets[0]["required_evidence"] = record["new_types"]
        expected["content_hash"] = ac_content_hash(expected["criteria"])
        if expected != record["new_snapshot"]:
            raise LifecycleError("evidence-type correction may change only required evidence types and the hash")
        for criterion in old["criteria"]:
            if criterion["behavior_proof_required"] and "behavior_proof" not in criterion["required_evidence"]:
                raise LifecycleError("evidence-type correction history omits required behavior proof")
        recorded_at = _utc_timestamp(record["recorded_at"])
        if recorded_at < _utc_timestamp(old["finalized_at"]) or (
            latest_time is not None and recorded_at > latest_time
        ):
            raise LifecycleError("evidence-type correction chronology is invalid")
        latest_time = recorded_at
        expected_snapshot = old


def validate_lifecycle(payload: Mapping[str, Any]) -> dict[str, Any]:
    errors = _schema_errors(payload)
    if errors:
        raise LifecycleError(f"task lifecycle schema violation at {errors[0]}")
    ledger = deepcopy(dict(payload))
    identity = task_identity.validate_identity(ledger["identity"])
    if ledger["lifecycle_id"] != lifecycle_id(identity):
        raise LifecycleError("lifecycle ID does not match the exact task identity")
    if ledger["terminal_goal"] != identity["terminal_goal"]:
        raise LifecycleError("lifecycle terminal goal does not match task identity")
    if identity.get("github_issue_number") is None or identity.get("stream_epic") is None:
        raise LifecycleError("task lifecycle identity requires issue and stream epic")
    if not _issue_url_matches(identity, identity["github_issue_url"]):
        raise LifecycleError("issue URL does not match repository and issue number")
    pr_number = ledger["pr"]["number"]
    pr_url = ledger["pr"]["url"]
    if pr_number is None:
        if pr_url is not None:
            raise LifecycleError("PR URL does not match repository and PR number")
    elif _github_path(pr_url, identity["repository"]) != f"pull/{pr_number}":
        raise LifecycleError("PR URL does not match repository and PR number")
    snapshot = ledger["ac_snapshot"]
    criteria = snapshot["criteria"]
    ids = [item["id"] for item in criteria]
    if len(ids) != len(set(ids)):
        raise LifecycleError("AC snapshot contains duplicate stable IDs")
    if snapshot["content_hash"] != ac_content_hash(criteria):
        raise LifecycleError("AC snapshot content hash is stale or forged")
    for criterion in criteria:
        if criterion["behavior_proof_required"] and "behavior_proof" not in criterion["required_evidence"]:
            raise LifecycleError(f"{criterion['id']}: behavior-proof-required AC must require behavior_proof evidence")
    _validate_evidence_type_corrections(ledger)
    criteria_by_id = {item["id"]: item for item in criteria}
    evidence_ids: set[str] = set()
    earlier_evidence: dict[str, Mapping[str, Any]] = {}
    superseded_ids: set[str] = set()
    for record in ledger["evidence"]:
        if record["id"] != digest(_evidence_payload(record)):
            raise LifecycleError(f"evidence {record['id']} digest is invalid")
        if record["id"] in evidence_ids:
            raise LifecycleError(f"duplicate evidence record: {record['id']}")
        evidence_ids.add(record["id"])
        if record["ac_id"] not in criteria_by_id:
            raise LifecycleError(f"evidence targets unknown AC: {record['ac_id']}")
        subject = record["subject"]
        if not _same_repository(subject["repository"], identity["repository"]):
            raise LifecycleError("evidence repository does not match task identity")
        if subject["issue"] != identity["github_issue_number"]:
            raise LifecycleError("evidence issue does not match task identity")
        if subject["pr"] != pr_number:
            raise LifecycleError("evidence PR does not match lifecycle binding")
        if record["type"] == "review":
            details = record["details"]
            required = {"author_family", "reviewer_family", "verdict"}
            if not required.issubset(details):
                raise LifecycleError("review evidence requires author_family, reviewer_family, and verdict")
            if details["author_family"] != ledger["author_family"]:
                raise LifecycleError("review evidence author family does not match lifecycle")
            if details["reviewer_family"] == details["author_family"]:
                raise LifecycleError("review evidence is not outside the author model family")
            if details["verdict"] != "pass":
                raise LifecycleError("review evidence verdict must be pass")
        if record["type"] == "behavior_proof":
            reference = _validate_behavior_proof_reference_shape(record["details"])
            if subject["commit"] is None or reference["target_sha"] != subject["commit"]:
                raise LifecycleError("behavior-proof receipt target SHA does not match its evidence subject")
        if "supersedes_evidence_id" in record["details"]:
            target_id = record["details"]["supersedes_evidence_id"]
            if not isinstance(target_id, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", target_id):
                raise LifecycleError("supersedes_evidence_id must be sha256:<64 lowercase hex>")
            target = earlier_evidence.get(target_id)
            if target is None:
                raise LifecycleError("supersedes_evidence_id must reference an existing earlier evidence record")
            if target_id in superseded_ids:
                raise LifecycleError("evidence record already has a superseder")
            if (
                target["ac_id"] != record["ac_id"]
                or target["type"] != record["type"]
                or not _same_repository(target["subject"]["repository"], subject["repository"])
                or any(target["subject"][key] != subject[key] for key in ("issue", "pr"))
            ):
                raise LifecycleError("superseding evidence must have the same criterion, type, repository, issue, and PR")
            if _utc_timestamp(record["recorded_at"]) <= _utc_timestamp(target["recorded_at"]):
                raise LifecycleError("superseding evidence recorded_at must be strictly later than its target")
            superseded_ids.add(target_id)
        earlier_evidence[record["id"]] = record
    for evidence_id in ledger["remaining_scope"]["evidence_ids"]:
        if evidence_id not in evidence_ids:
            raise LifecycleError("remaining-scope evidence ID is not present in the evidence ledger")
        if evidence_id in superseded_ids:
            raise LifecycleError("remaining-scope evidence ID references a superseded record")
    remaining = ledger["remaining_scope"]
    if remaining["status"] == "none":
        if remaining["follow_up_issue"] is not None or remaining["follow_up_stream_epic"] is not None:
            raise LifecycleError("remaining scope none cannot carry a follow-up issue")
    elif remaining["status"] == "open":
        if not remaining["summary"].strip():
            raise LifecycleError("open remaining scope requires a summary")
    else:
        if not remaining["summary"].strip() or not remaining["follow_up_issue"]:
            raise LifecycleError("transferred scope requires a summary and follow-up issue")
        if not remaining["follow_up_stream_epic"] or not remaining["evidence_ids"]:
            raise LifecycleError("transferred scope requires one stream epic and evidence")
    observation_ids: set[str] = set()
    for receipt in ledger["observation_receipts"]:
        if receipt["id"] != digest(_receipt_event_payload(receipt)):
            raise LifecycleError("observation receipt digest is invalid")
        if receipt["id"] in observation_ids:
            raise LifecycleError("duplicate observation receipt")
        observation_ids.add(receipt["id"])
    mutation_ids: set[str] = set()
    for receipt in ledger["mutation_receipts"]:
        if receipt["id"] != digest(_receipt_event_payload(receipt)):
            raise LifecycleError("mutation receipt digest is invalid")
        if receipt["id"] in mutation_ids:
            raise LifecycleError("duplicate mutation receipt event")
        mutation_ids.add(receipt["id"])
    return ledger


def _normalized_issue_state(issue: Mapping[str, Any]) -> str:
    """Issue state as reconcile and correction history both read it.

    A hermetic receipt keeps the caller's spelling, so ``closed`` and ``CLOSED``
    are one state.
    """
    return str(issue.get("state") or "").upper()


def correct_evidence_types(
    payload: Mapping[str, Any], *, ac_id: str, required_evidence: list[str],
    actor: str, reason: str, issue: Mapping[str, Any], now: str,
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    """Append one policy correction; retain snapshots, evidence and receipts."""
    ledger = validate_lifecycle(payload)
    actor = _clean_text(actor, "correction actor", maximum=200)
    reason = _clean_text(reason, "correction reason")
    if (
        not required_evidence or len(set(required_evidence)) != len(required_evidence)
        or any(kind not in EVIDENCE_TYPES for kind in required_evidence)
    ):
        raise EvidencePolicyError("AC_INVALID_EVIDENCE_TYPES", "use a non-empty unique list of supported types")
    targets = [item for item in ledger["ac_snapshot"]["criteria"] if item["id"] == ac_id]
    if not targets:
        raise EvidencePolicyError("AC_UNKNOWN_CRITERION", ac_id)
    criterion = targets[0]
    observed = [issue]
    observed.extend(
        receipt["observation"].get("github", {}).get("issue", {})
        for receipt in ledger["observation_receipts"]
    )
    for index, item in enumerate(observed):
        if item.get("number") != ledger["identity"]["github_issue_number"]:
            if index == 0:
                raise EvidencePolicyError("AC_ISSUE_UNREAD", "authoritative issue number does not match")
            continue
        state = _normalized_issue_state(item)
        if index > 0 and state not in {"OPEN", "CLOSED"}:
            continue
        if state == "CLOSED":
            if item.get("state_reason") == "COMPLETED":
                raise EvidencePolicyError("AC_ISSUE_COMPLETED", "completed issues cannot change evidence policy")
            if item.get("state_reason") != "NOT_PLANNED":
                raise EvidencePolicyError("AC_ISSUE_UNREAD", "closed issue completion reason is unknown")
        elif state != "OPEN":
            raise EvidencePolicyError("AC_ISSUE_UNREAD", "issue state is unknown")
        if index == 0:
            parsed = parse_issue_acceptance_criteria(item.get("body", ""))
        else:
            parsed = [
                {"id": match.group("id"), "checked": match.group("checked").lower() == "x"}
                for line in str(item.get("body") or "").splitlines()
                if (match := _match_ac_checkbox_line(line)) is not None
            ]
        if any(ac["id"] == ac_id and ac["checked"] for ac in parsed):
            raise EvidencePolicyError("AC_ALREADY_CHECKED", f"{ac_id} has been observed checked")
        if index == 0 and [{"id": ac["id"], "text": ac["text"]} for ac in parsed] != [
            {"id": ac["id"], "text": ac["text"]} for ac in ledger["ac_snapshot"]["criteria"]
        ]:
            raise EvidencePolicyError("AC_SNAPSHOT_MISMATCH", "authoritative issue criteria differ from the stored snapshot")
    history = ledger.get("evidence_type_corrections", [])
    if criterion["required_evidence"] == required_evidence:
        if history and all(history[-1][key] == value for key, value in {
            "ac_id": ac_id, "new_types": required_evidence, "actor": actor, "reason": reason,
        }.items()):
            return ledger, history[-1], True
        raise EvidencePolicyError("AC_POLICY_UNCHANGED", "criterion already requires these evidence types")
    earliest = max(
        _utc_timestamp(ledger["updated_at"]),
        _utc_timestamp(history[-1]["recorded_at"] if history else ledger["ac_snapshot"]["finalized_at"]),
    )
    if _utc_timestamp(now) < earliest:
        raise EvidencePolicyError("AC_CORRECTION_BACKDATED", "correction predates the ledger or prior correction")
    old = deepcopy(ledger["ac_snapshot"])
    old_types = list(criterion["required_evidence"])
    criterion["required_evidence"] = list(required_evidence)
    ledger["ac_snapshot"]["content_hash"] = ac_content_hash(ledger["ac_snapshot"]["criteria"])
    material = {
        "ac_id": ac_id, "actor": actor, "reason": reason, "recorded_at": now,
        "old_types": old_types, "new_types": list(required_evidence),
        "old_snapshot": old, "new_snapshot": deepcopy(ledger["ac_snapshot"]),
    }
    record = {"id": digest(material), **material}
    ledger.setdefault("evidence_type_corrections", []).append(record)
    ledger["updated_at"] = now
    return validate_lifecycle(ledger), record, False


def bind_pr(payload: Mapping[str, Any], *, pr_number: int, now: str) -> dict[str, Any]:
    ledger = validate_lifecycle(payload)
    if pr_number < 1:
        raise LifecycleError("PR number must be positive")
    existing = ledger["pr"]["number"]
    if existing is not None and existing != pr_number:
        raise LifecycleError("lifecycle is already bound to a different PR")
    if existing == pr_number:
        return ledger
    ledger["pr"] = {
        "number": pr_number,
        "url": _pr_url(ledger["identity"]["repository"], pr_number),
    }
    ledger["updated_at"] = now
    return validate_lifecycle(ledger)


def add_evidence(
    payload: Mapping[str, Any],
    *,
    ac_id: str,
    evidence_type: str,
    summary: str,
    url: str | None,
    commit: str | None,
    details: Mapping[str, Any] | None,
    recorded_at: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    ledger = validate_lifecycle(payload)
    if evidence_type not in EVIDENCE_TYPES:
        raise LifecycleError(f"unsupported evidence type: {evidence_type}")
    if ac_id not in {item["id"] for item in ledger["ac_snapshot"]["criteria"]}:
        raise LifecycleError(f"unknown acceptance criterion: {ac_id}")
    pr_number = ledger["pr"]["number"]
    if pr_number is None:
        raise LifecycleError("bind the lifecycle to a PR before recording evidence")
    if commit is not None and not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise LifecycleError("evidence commit must be a full lowercase Git SHA")
    record: dict[str, Any] = {
        "ac_id": ac_id,
        "type": evidence_type,
        "summary": _clean_text(summary, "evidence summary"),
        "url": url,
        "subject": {
            "repository": ledger["identity"]["repository"],
            "issue": ledger["identity"]["github_issue_number"],
            "pr": pr_number,
            "commit": commit,
        },
        "details": deepcopy(dict(details or {})),
        "recorded_at": recorded_at,
    }
    record["id"] = digest(record)
    for existing in ledger["evidence"]:
        if existing["id"] == record["id"]:
            return ledger, existing
    if (
        "supersedes_evidence_id" in record["details"]
        and _utc_timestamp(recorded_at) < _utc_timestamp(ledger["updated_at"])
    ):
        raise LifecycleError("new superseding evidence recorded_at must not predate ledger updated_at")
    ledger["evidence"].append(record)
    ledger["updated_at"] = recorded_at
    return validate_lifecycle(ledger), record


def set_remaining_scope(
    payload: Mapping[str, Any],
    *,
    status: str,
    summary: str = "",
    follow_up_issue: int | None = None,
    follow_up_stream_epic: int | None = None,
    evidence_ids: list[str] | None = None,
    now: str,
) -> dict[str, Any]:
    ledger = validate_lifecycle(payload)
    if status not in {"none", "open", "transferred"}:
        raise LifecycleError("remaining scope status must be none, open, or transferred")
    ledger["remaining_scope"] = {
        "status": status,
        "summary": " ".join(summary.split()),
        "follow_up_issue": follow_up_issue,
        "follow_up_stream_epic": follow_up_stream_epic,
        "evidence_ids": list(evidence_ids or []),
    }
    ledger["updated_at"] = now
    return validate_lifecycle(ledger)


def canonical_state_root(repo_root: Path) -> Path:
    """Return the configured durable state for the selected repository."""
    try:
        return state_root().resolve()
    except (MachineryConfigError, OSError, RuntimeError) as exc:
        raise LifecycleError(f"cannot resolve canonical state root: {exc}") from exc


def lifecycle_path(repo_root: Path, identity: Mapping[str, Any]) -> Path:
    canonical = task_identity.validate_identity(identity)
    issue = canonical.get("github_issue_number")
    if issue is None:
        raise LifecycleError("lifecycle path requires a GitHub issue")
    return issue_lifecycle_path(canonical_state_root(repo_root), canonical["repository"], issue)


def issue_lifecycle_path(root: Path, repository: str, issue: int) -> Path:
    """Locate an issue's canonical ledger under an already selected state root."""
    repository_digest = hashlib.sha256(repository.encode("utf-8")).hexdigest()[:16]
    return root / ".agent" / "task-lifecycle" / repository_digest / f"issue-{issue}.json"


def load_lifecycle(path: Path) -> dict[str, Any]:
    try:
        payload = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=512)
    except FileNotFoundError as exc:
        raise LifecycleError(f"lifecycle ledger not found: {path}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise LifecycleError(f"cannot read lifecycle ledger {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise LifecycleError("lifecycle ledger must contain a JSON object")
    return validate_lifecycle(payload)


def _require_not_direct_task_store(path: Path, *, label: str = "lifecycle ledger") -> None:
    try:
        require_not_direct_task_store_path(path, label=label)
    except ValueError as exc:
        raise LifecycleError(str(exc)) from None


def _validate_lifecycle_write_path(path: Path | str, *, label: str) -> None:
    """Refuse a lifecycle write path that is malformed, has a ``..`` component or targets the task store.

    Writers create, stage and publish through ``path`` itself, so a later lookup through the
    same spelling finds what was written. A ``..`` component is refused because lexical
    normalisation (``realpath``, or ``tempfile.mkstemp``'s ``abspath`` of ``dir``) collapses
    ``missing/..`` or ``symlink/..`` where the kernel does not, which can move the write away
    from where ``path`` resolves. No caller needs one: ``lifecycle_path`` builds from a resolved
    state root, and ``task_closeout`` checks a mutating ``--state-file`` here before resolving it.
    A string keeps a trailing ``/``, ``/.`` or ``/..`` that ``Path`` would drop, so it is checked
    as given. A component the kernel cannot follow is refused too, so a caller that resolves the
    path first never writes where its own spelling cannot be read back, and so is an existing
    directory at the target.
    """
    raw = os.fspath(path)
    reason = write_path_spelling_error(raw)
    if reason is None and ".." in raw.split(os.sep):
        reason = "'..' component"
    if reason is not None:
        raise LifecycleError(f"invalid {label} path ({reason} refused): {raw!r}")
    _require_not_direct_task_store(Path(raw), label=label)
    if not kernel_follows_write_path(raw):
        raise LifecycleError(
            f"invalid {label} path (a directory at the target, or a component the kernel cannot follow, "
            f"refused): {raw!r}"
        )


def write_lifecycle(path: Path, payload: Mapping[str, Any]) -> None:
    _validate_lifecycle_write_path(path, label="lifecycle ledger")
    ledger = validate_lifecycle(payload)
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(ledger, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    closed_fd = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            closed_fd = True
            handle.write(encoded)
            handle.flush()
        os.replace(tmp_path, path)
    finally:
        if not closed_fd:
            with suppress(OSError):
                os.close(fd)
        tmp_path.unlink(missing_ok=True)


@contextmanager
def lifecycle_lock(path: Path, *, blocking: bool = True) -> Iterator[None]:
    """Hold the ledger's exclusive lock; non-blocking callers refuse a held lock."""
    _validate_lifecycle_write_path(path, label="lifecycle ledger")
    lock_path = path.with_suffix(path.suffix + ".lock")
    _validate_lifecycle_write_path(lock_path, label="lifecycle lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise EvidencePolicyError(
                "LIFECYCLE_LOCK_HELD", f"another process holds the lifecycle lock: {lock_path}"
            ) from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def predecessor_archive_path(path: Path, raw: bytes) -> tuple[Path, str]:
    """Return the content-addressed archive path and digest for predecessor bytes.

    Archives live in a ``predecessors/`` subdirectory so the ``issue-*.json``
    scans of the canonical ledger directory never mistake one for a live ledger.
    """
    hexdigest = hashlib.sha256(raw).hexdigest()
    return path.parent / "predecessors" / f"{path.stem}.{hexdigest[:16]}.json", "sha256:" + hexdigest


def archive_predecessor(raw: bytes, archive_path: Path, archive_sha256: str) -> None:
    """Store predecessor bytes once, never overwriting a different archive."""
    _validate_lifecycle_write_path(archive_path, label="predecessor archive")
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{archive_path.name}.", suffix=".tmp", dir=archive_path.parent)
    tmp_path = Path(tmp_name)
    closed_fd = False
    try:
        with os.fdopen(fd, "wb") as handle:
            closed_fd = True
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        with suppress(FileExistsError):
            os.link(tmp_path, archive_path)
    finally:
        if not closed_fd:
            with suppress(OSError):
                os.close(fd)
        tmp_path.unlink(missing_ok=True)
    stored = archive_path.read_bytes()
    if stored != raw or "sha256:" + hashlib.sha256(stored).hexdigest() != archive_sha256:
        raise EvidencePolicyError(
            "PREDECESSOR_ARCHIVE_CONFLICT", f"archive {archive_path} does not hold the predecessor bytes"
        )


def bind_successor(
    predecessor: Mapping[str, Any],
    *,
    identity: Mapping[str, Any],
    author_family: str,
    ac_snapshot: Mapping[str, Any],
    required_checks: list[str],
    pr_number: int | None,
    archive_path: Path,
    archive_sha256: str,
    now: str,
    predecessor_pr: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a successor ledger for the same issue task, refusing any policy drift.

    The successor starts with no evidence or receipts; the archived predecessor
    keeps them. A new PR may bind an unbound ledger or replace a PR that a
    repository-qualified GitHub read confirms is closed unmerged. A remaining-scope
    disposition is carried unchanged unless it cites predecessor evidence.
    """
    prior = validate_lifecycle(predecessor)
    successor = task_identity.validate_identity(identity)
    previous = prior["identity"]
    if not _same_repository(successor["repository"], previous["repository"]):
        raise EvidencePolicyError(
            "SUCCESSOR_REPOSITORY_MISMATCH",
            f"successor repository {successor['repository']!r} differs from the predecessor's {previous['repository']!r}",
        )
    for field, code in (
        ("github_issue_number", "SUCCESSOR_ISSUE_MISMATCH"),
        ("stream_epic", "SUCCESSOR_STREAM_MISMATCH"),
    ):
        if successor.get(field) != previous.get(field):
            raise EvidencePolicyError(
                code, f"successor {field} {successor.get(field)!r} differs from the predecessor's {previous.get(field)!r}"
            )
    if not _issue_url_matches(successor, successor["github_issue_url"]):
        raise EvidencePolicyError("SUCCESSOR_ISSUE_MISMATCH", "successor issue URL does not match its issue")
    if not _same_repository(_epic_repository(successor), _epic_repository(previous)):
        raise EvidencePolicyError("SUCCESSOR_STREAM_MISMATCH", "successor stream epic repository differs")
    if same_task_identity(successor, previous):
        raise EvidencePolicyError(
            "SUCCESSOR_IDENTITY_UNCHANGED", "the successor identity equals the predecessor's; use init --reuse"
        )
    bound_pr = prior["pr"]["number"]
    replacing_pr = pr_number is not None and bound_pr is not None and pr_number != bound_pr
    if replacing_pr and not (
        isinstance(predecessor_pr, Mapping)
        and type(predecessor_pr.get("number")) is int
        and predecessor_pr["number"] == bound_pr
        and _github_path(predecessor_pr.get("html_url"), previous["repository"]) == f"pull/{bound_pr}"
        and predecessor_pr.get("state") == "closed"
        and predecessor_pr.get("merged") is False
        and "merged_at" in predecessor_pr
        and predecessor_pr["merged_at"] is None
    ):
        raise EvidencePolicyError(
            "SUCCESSOR_PR_MISMATCH",
            f"successor PR #{pr_number} differs from the predecessor's PR #{bound_pr}, "
            "which GitHub did not confirm is closed unmerged",
        )
    if ac_snapshot["content_hash"] != prior["ac_snapshot"]["content_hash"]:
        raise EvidencePolicyError(
            "AC_SNAPSHOT_MISMATCH", "successor binding requires the stored AC snapshot and effective policy"
        )
    checks = sorted(_clean_text(value, "required check", maximum=200) for value in required_checks)
    if successor["terminal_goal"] != prior["terminal_goal"] or checks != sorted(prior["required_checks"]):
        raise EvidencePolicyError(
            "SUCCESSOR_POLICY_MISMATCH", "successor terminal goal and required checks must equal the predecessor's"
        )
    if prior["remaining_scope"]["evidence_ids"]:
        raise EvidencePolicyError(
            "SUCCESSOR_REMAINING_SCOPE_RECORDED",
            "the predecessor's remaining scope cites predecessor evidence the successor ledger does not hold; "
            "the predecessor ledger is unchanged; escalate this refusal to claude-cto for a decision",
        )
    if " ".join(str(author_family or "").split()) != prior["author_family"]:
        raise EvidencePolicyError(
            "SUCCESSOR_AUTHOR_FAMILY_MISMATCH",
            f"successor author family must equal the predecessor's {prior['author_family']!r}; "
            "a cross-family takeover needs a CTO decision",
        )
    ledger = build_lifecycle(
        # A successor changes the thread; the issue's durable ledger keeps its original spelling.
        {**successor, **{key: previous[key] for key in _REPOSITORY_IDENTITY_FIELDS}},
        author_family=prior["author_family"],
        ac_snapshot=prior["ac_snapshot"],
        required_checks=list(prior["required_checks"]),
        now=now,
        pr_number=bound_pr if pr_number is None else pr_number,
    )
    if bound_pr is not None and not replacing_pr:
        ledger["pr"] = deepcopy(prior["pr"])
    ledger["remaining_scope"] = deepcopy(prior["remaining_scope"])
    if prior.get("evidence_type_corrections"):
        ledger["evidence_type_corrections"] = deepcopy(prior["evidence_type_corrections"])
    ledger["predecessor_ledger"] = {
        "archive_path": str(archive_path),
        "sha256": archive_sha256,
        "bound_at": now,
    }
    if replacing_pr:
        ledger["predecessor_ledger"]["pr_replacement"] = {
            "predecessor_pr": bound_pr,
            "reason": "predecessor_closed_unmerged",
        }
    return validate_lifecycle(ledger)


def carrier_projection(payload: Mapping[str, Any], *, state_file: str | None = None) -> dict[str, Any]:
    ledger = validate_lifecycle(payload)
    receipts = ledger["observation_receipts"]
    return {
        "schema_version": "task-lifecycle-carrier.v1",
        "lifecycle_id": ledger["lifecycle_id"],
        "identity": ledger["identity"],
        "terminal_goal": ledger["terminal_goal"],
        "pr": ledger["pr"],
        "ac_snapshot": ledger["ac_snapshot"],
        "remaining_scope": ledger["remaining_scope"],
        "current_state": ledger["current_state"],
        "latest_receipt_id": receipts[-1]["id"] if receipts else None,
        "state_file": state_file,
    }


def render_carrier_prompt(carrier: Mapping[str, Any]) -> str:
    return (
        "\n[task lifecycle — authoritative carrier]\n"
        "This task is bound to the following shared lifecycle ledger. Preserve it through "
        "delegation and final receipts; do not infer completion from worker status alone.\n"
        f"{json.dumps(dict(carrier), ensure_ascii=False, sort_keys=True)}\n"
    )


def _run_git(repo_root: Path, args: list[str]) -> str:
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
            timeout=DEFAULT_GIT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise LifecycleError(f"git {' '.join(args)} timed out after {DEFAULT_GIT_TIMEOUT_SECONDS}s") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "git command failed").strip()
        raise LifecycleError(f"git {' '.join(args)} failed: {detail}")
    return completed.stdout.strip()


def protected_paths(paths: list[str]) -> list[str]:
    return sorted(
        {path for path in paths if any(fnmatch.fnmatch(path, pattern) for pattern in PROTECTED_PATH_PATTERNS)}
    )


def _verified_publisher_merge(repo_root: Path, sha: str, parents: list[str]) -> bool:
    """Prove a clean two-parent merge signed by the pinned GitHub publisher key."""
    if len(parents) != 2:
        return False
    try:
        gpg = shutil.which("gpg")
        if not gpg:
            return False
        with tempfile.TemporaryDirectory(prefix="github-web-flow-") as key_home:
            # An explicit home and no-options isolate both keys and configuration
            # from the caller. Import the complete published file; the pin below
            # still admits only the selected signing key.
            gpg_command = [
                gpg, "--no-options", "--homedir", key_home, "--batch",
                "--no-autostart", "--no-auto-key-retrieve", "--no-auto-key-import",
            ]
            subprocess.run(
                [*gpg_command, "--import", str(GITHUB_WEB_FLOW_KEY_FILE)],
                capture_output=True, check=True, timeout=DEFAULT_GIT_TIMEOUT_SECONDS,
            )
            verifier = Path(key_home) / "verify-gpg"
            verifier.write_text(
                "#!/bin/sh\nexec " + shlex.join(gpg_command) + ' "$@"\n', encoding="utf-8",
            )
            verifier.chmod(0o700)
            signature = _run_git(repo_root, [
                "-c", "gpg.format=openpgp", "-c", f"gpg.program={verifier}",
                "-c", f"gpg.openpgp.program={verifier}",
                "show", "-s", "--format=%G?%x1f%GF", sha,
            ])
        # U is cryptographically valid with unknown key trust. The fingerprint
        # pin supplies identity trust; missing, bad, expired and revoked fail.
        if signature not in {
            f"G\x1f{GITHUB_WEB_FLOW_FINGERPRINT}",
            f"U\x1f{GITHUB_WEB_FLOW_FINGERPRINT}",
        }:
            return False
        clean_tree = _run_git(repo_root, ["merge-tree", "--write-tree", "--no-messages", *parents])
        return clean_tree == _run_git(repo_root, ["show", "-s", "--format=%T", sha])
    except (LifecycleError, OSError, subprocess.SubprocessError):
        # Conflicts, unavailable objects/keys and unsupported Git prove no exemption.
        return False


def _same_checkout(recorded: str, observed: str) -> bool:
    if os.path.normpath(recorded) == os.path.normpath(observed):
        return True
    try:
        return Path(recorded).resolve() == Path(observed).resolve()
    except OSError:
        return False


def _publish_branch_authorizes(local: Mapping[str, Any]) -> bool:
    """Whether this checkout's dispatch record publishes its branch as the claimed one.

    A ``--branch`` takeover keeps its own worktree branch and records the PR
    branch as ``publish_branch``. That pair is the only unequal match. A missing,
    unreadable or disagreeing record leaves the check false.
    """
    claimed = local.get("branch")
    actual = local.get("actual_worktree_branch")
    worktree = local.get("worktree")
    if not isinstance(worktree, str):
        return False
    if (
        not isinstance(claimed, str)
        or not claimed
        or not isinstance(actual, str)
        or not actual
        or actual == claimed
        or "/.worktrees/dispatch/" not in worktree.replace("\\", "/")
    ):
        return False
    task_id = Path(worktree).name
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", task_id):
        return False
    try:
        from lu_machinery.common.task_store_paths import tasks_dir
        from lu_machinery.orchestration.task_record_store import locate_task_record, parse_task_record

        path = locate_task_record(tasks_dir(), task_id)
        if path is None:
            return False
        record = parse_task_record(path, path.read_bytes())
    except (OSError, ValueError, RecursionError):
        return False
    if not isinstance(record, dict) or record.get("task_id") != task_id:
        return False
    recorded = record.get("worktree_path") or record.get("cwd")
    if not isinstance(recorded, str) or not _same_checkout(recorded, worktree):
        return False
    return record.get("worktree_branch") == actual and record.get("publish_branch") == claimed


def task_commit_range(repo_root: Path, head_sha: str, base_sha: str | None = None) -> str:
    """Exclude integrated main history, retaining a proven linear FF range."""
    main_base = _run_git(repo_root, ["merge-base", "origin/main", head_sha])
    if base_sha:
        _run_git(repo_root, ["merge-base", "--is-ancestor", base_sha, head_sha])
        if main_base == head_sha:
            # After a fast-forward landing main no longer marks the fork. A
            # linear dispatch range cannot contain imported merge history.
            dispatch_range = f"{base_sha}..{head_sha}"
            if _run_git(repo_root, ["rev-list", "--merges", dispatch_range]):
                raise LifecycleError("task range is ambiguous after main absorbed a merge-bearing head")
            return dispatch_range
    return f"{main_base}..{head_sha}"


def _primary_checkout(root: Path) -> Path:
    """Return the non-bare checkout whose common Git directory owns ``root``.

    The state root may be a separate plain directory, so it never stands in for
    the checkout. A root outside Git, or a common directory that is not a
    checkout's ``.git`` (bare or separate-git-dir), fails closed.
    """
    try:
        common = Path(_run_git(root, ["rev-parse", "--path-format=absolute", "--git-common-dir"]))
    except (LifecycleError, OSError) as exc:
        raise LifecycleError(f"primary checkout unknown for {root}: {exc}") from exc
    if common.name != ".git" or not common.is_dir():
        raise LifecycleError(f"primary checkout unknown for {root}: common Git directory {common} is not a checkout's .git")
    return common.parent.resolve()


def observe_local_git(
    repo_root: Path,
    *,
    head_sha: str | None,
    branch: str | None,
    worktree: str | None,
    base_sha: str | None = None,
) -> dict[str, Any]:
    """Collect deterministic local Git/worktree closeout facts.

    Missing post-merge refs are expected.  Pre-merge hygiene remains durable in
    the earlier observation receipt; post-merge collection focuses on cleanup.
    """
    root = repo_root.resolve()
    primary = _primary_checkout(root)
    primary_clean = not bool(_run_git(primary, ["status", "--short"]))
    worktree_rows = _run_git(primary, ["worktree", "list", "--porcelain"]).splitlines()
    worktree_records: list[dict[str, str]] = []
    current_record: dict[str, str] = {}
    for line in [*worktree_rows, ""]:
        if not line:
            if current_record:
                worktree_records.append(current_record)
                current_record = {}
            continue
        key, _, value = line.partition(" ")
        current_record[key] = value
    resolved_worktree = str(Path(worktree).resolve()) if worktree else None
    selected_worktree = next(
        (
            record
            for record in worktree_records
            if resolved_worktree and str(Path(record.get("worktree", "")).resolve()) == resolved_worktree
        ),
        None,
    )
    worktree_present = selected_worktree is not None
    actual_worktree_branch = (
        str(selected_worktree.get("branch") or "").removeprefix("refs/heads/") if selected_worktree else None
    ) or None
    worktree_branch_matches = bool(
        worktree_present and actual_worktree_branch and (not branch or actual_worktree_branch == branch)
    )
    dispatch_worktree_used = bool(
        worktree_present
        and resolved_worktree
        and "/.worktrees/dispatch/" in resolved_worktree.replace("\\", "/")
        and Path(resolved_worktree).resolve() != primary
    )
    local_branch_present = False
    remote_branch_present = False
    if branch:
        local_branch_present = bool(_run_git(primary, ["for-each-ref", "--format=%(refname)", f"refs/heads/{branch}"]))
        remote_branch_present = bool(
            _run_git(primary, ["for-each-ref", "--format=%(refname)", f"refs/remotes/origin/{branch}"])
        )

    commits: list[dict[str, Any]] = []
    changed_paths: list[str] = []
    if head_sha:
        try:
            commit_range = task_commit_range(root, head_sha, base_sha)
            # Rename detection would hide a deleted learner path behind an exempt
            # destination. Both sides stay on the list, matching pr_file_paths (#12653).
            changed_raw = _run_git(root, ["diff", "--name-only", "--no-renames", commit_range])
            changed_paths = [line for line in changed_raw.splitlines() if line]
            log = _run_git(root, ["log", "--format=%H%x1f%s%x1f%P%x1f%B%x1e", commit_range])
            for record in log.split("\x1e"):
                if not record.strip() or "\x1f" not in record:
                    continue
                sha, subject, parent_shas, message = record.strip().split("\x1f", 3)
                parents = parent_shas.split()
                trailers = [
                    line.strip() for line in message.splitlines() if line.strip().lower().startswith("x-agent:")
                ]
                second_parent_on_main = False
                if len(parents) == 2:
                    try:
                        _run_git(root, ["merge-base", "--is-ancestor", parents[1], "origin/main"])
                        second_parent_on_main = True
                    except LifecycleError:
                        # Unproven ancestry must not waive commit attribution.
                        pass
                verified_publisher_merge = bool(
                    not trailers
                    and branch
                    and subject == f"Merge branch 'main' into {branch}"
                    and second_parent_on_main
                    and _verified_publisher_merge(root, sha, parents)
                )
                commits.append({
                    "sha": sha,
                    "subject": subject,
                    "parents": parents,
                    "second_parent_on_main": second_parent_on_main,
                    "verified_publisher_merge": verified_publisher_merge,
                    "x_agent_trailers": trailers,
                })
        except LifecycleError:
            # The immutable pre-merge receipt remains the authority for hygiene
            # when squash merge/branch deletion makes the old comparison absent.
            pass
    result = {
        "primary_checkout": str(primary),
        "primary_clean": primary_clean,
        "dispatch_worktree_used": dispatch_worktree_used,
        "worktree": resolved_worktree,
        "worktree_present": worktree_present,
        "actual_worktree_branch": actual_worktree_branch,
        "worktree_branch_matches": worktree_branch_matches,
        "branch": branch,
        "local_branch_present": local_branch_present,
        "remote_branch_present": remote_branch_present,
        "commits": commits,
        "changed_paths": changed_paths,
        "forbidden_paths": protected_paths(changed_paths),
    }
    if worktree_present and not result["worktree_branch_matches"] and _publish_branch_authorizes(result):
        result["worktree_branch_matches"] = True
    return result


def _observation_material(observation: Any) -> Any:
    if isinstance(observation, dict):
        return {
            key: _observation_material(value)
            for key, value in observation.items()
            if key not in {"observed_at", "generated_at"}
        }
    if isinstance(observation, list):
        return [_observation_material(value) for value in observation]
    return observation


def _ledger_projection_material(ledger: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "lifecycle_id": ledger["lifecycle_id"],
        "terminal_goal": ledger["terminal_goal"],
        "pr": ledger["pr"],
        "ac_hash": ledger["ac_snapshot"]["content_hash"],
        "evidence_ids": [item["id"] for item in ledger["evidence"]],
        "remaining_scope": ledger["remaining_scope"],
        "required_checks": ledger["required_checks"],
    }


def _review_comment_path(url: object, subject: Mapping[str, Any]) -> str | None:
    """Bind a review link to the exact PR, keeping its comment fragment verbatim."""
    path = _github_path(url, subject["repository"])
    number = subject["pr"]
    if path is None or number is None:
        return None
    pr_path, _, fragment = path.partition("#")
    return path if fragment and pr_path == f"pull/{number}" else None


def _seat_identity(seats: Any, subject: Mapping[str, Any]) -> tuple | None:
    if not isinstance(seats, (list, tuple)):
        return None
    rows = []
    for seat in seats:
        if not isinstance(seat, Mapping):
            return None
        chunks = []
        for chunk in seat.get("chunks") or []:
            if not isinstance(chunk, Mapping):
                return None
            comment_path = _review_comment_path(chunk.get("comment_url"), subject)
            if comment_path is None:
                return None
            chunks.append((
                comment_path,
                chunk.get("task"),
                chunk.get("model"),
                chunk.get("sha"),
                tuple(chunk.get("coverage") or ()),
                chunk.get("verdict"),
            ))
        rows.append(
            (
                seat.get("family"),
                seat.get("harness"),
                tuple(seat.get("denominator") or ()),
                tuple(seat.get("coverage") or ()),
                tuple(sorted(chunks)),
            )
        )
    return tuple(sorted(rows, key=lambda row: str(row[0])))


def _ukrainian_behavior_proof_error(
    receipt: Mapping[str, Any],
    *,
    subject: Mapping[str, Any],
    head_sha: str | None,
    comments: Sequence[Mapping[str, Any]] | None,
    authenticated_login: str | None,
    review_comment_paths: set[str],
) -> str | None:
    if "reviewer" in receipt or "reviewer_payload" in receipt:
        return "ukrainian behavior-proof receipt carries a singular reviewer"
    if not isinstance(comments, Sequence) or not authenticated_login:
        return "ukrainian behavior-proof receipt has no authoritative PR comments"
    from lu_machinery.orchestration.integration_sweep import contributing_ukrainian_chunks

    provenance = contributing_ukrainian_chunks(
        comments, str(head_sha or ""), authenticated_login, learner_content=True,
    )
    if provenance["refused"]:
        return f"ukrainian behavior-proof seat quorum is not approved: {provenance['refused']}"
    receipt_seats = _seat_identity(receipt.get("ukrainian_seat_verdicts"), subject)
    if receipt_seats is None or receipt_seats != _seat_identity(provenance["seats"], subject):
        return "ukrainian behavior-proof receipt does not match the recorded seat chunks"
    author = receipt.get("author") if isinstance(receipt.get("author"), Mapping) else {}
    if list(author.get("models") or []) != list(provenance["author_models"]):
        return "ukrainian behavior-proof author models do not match the recorded comments"
    if list(author.get("families") or []) != list(provenance["author_families"]):
        return "ukrainian behavior-proof author families do not match the recorded comments"
    chunk_urls = [
        chunk["comment_url"]
        for seat in provenance["seats"]
        for chunk in seat["chunks"]
    ]
    if any(_review_comment_path(url, subject) not in review_comment_paths for url in chunk_urls):
        return "ukrainian behavior-proof chunks lack separate review evidence"
    return None


def _behavior_proof_reference_error(
    record: Mapping[str, Any],
    *,
    head_sha: str | None,
    comments: Sequence[Mapping[str, Any]] | None = None,
    authenticated_login: str | None = None,
    review_comment_paths: set[str] | None = None,
    changed_paths: Sequence[str] | None = None,
    accepted_notes: list[dict[str, Any]] | None = None,
) -> str | None:
    try:
        reference = _validate_behavior_proof_reference_shape(record["details"])
    except LifecycleError as exc:
        return str(exc)
    target_sha = reference["target_sha"]
    if head_sha and target_sha != head_sha:
        return "behavior-proof receipt is not bound to the current PR head"
    path = Path(reference["receipt_path"]).expanduser()
    try:
        receipt_bytes = path.read_bytes()
        receipt = json_depth.loads(receipt_bytes, max_depth=512)
    except (OSError, json.JSONDecodeError) as exc:
        return f"behavior-proof receipt is unreadable: {exc}"
    actual_digest = "sha256:" + hashlib.sha256(receipt_bytes).hexdigest()
    if actual_digest != reference["receipt_sha256"]:
        return "behavior-proof receipt digest does not match the referenced file"
    if not isinstance(receipt, dict) or receipt.get("schema_version") != "code-review-receipt.v1":
        return "behavior-proof reference is not a canonical code-review receipt"
    target = receipt.get("target")
    if not isinstance(target, dict):
        return "behavior-proof receipt has no canonical target"
    if target.get("head_sha") != target_sha:
        return "behavior-proof receipt target SHA does not match the evidence reference"
    if target.get("input_sha256") != reference["input_sha256"]:
        return "behavior-proof receipt target-input fingerprint does not match the reference"
    clean = (
        receipt.get("final_disposition") == "clean" and receipt.get("exit_code") == 0
        and not receipt.get("findings") and not receipt.get("unverified_follow_up_notes")
    )
    approved_nonblocking = False
    if receipt.get("final_disposition") == "actionable" and receipt.get("exit_code") == 1:
        payload = receipt.get("reviewer_payload")
        findings = receipt.get("findings")
        approved_nonblocking = (
            isinstance(payload, dict)
            and isinstance(payload.get("overall"), dict)
            and payload["overall"].get("correctness") == "correct"
            and isinstance(findings, list)
            and bool(findings)
            and all(isinstance(finding, dict) and "id" in finding for finding in findings)
            and [finding["id"] for finding in findings] == payload.get("finding_ids")
            and all(
                finding_supports_approval(finding)
                for finding in findings
            )
            and receipt.get("unverified_follow_up_notes", []) == unverified_follow_up_notes(findings)
        )
    if "error" not in receipt or receipt["error"] is not None or not (clean or approved_nonblocking):
        return "behavior-proof receipt is not a clean or approved non-blocking canonical closeout"
    if changed_paths is not None:
        if (
            not isinstance(changed_paths, Sequence)
            or isinstance(changed_paths, (str, bytes))
            or not all(isinstance(path, str) for path in changed_paths)
        ):
            return "behavior-proof learner-content file list is unreadable"
        from lu_machinery.orchestration.integration_sweep import requires_ukrainian_behavior_receipt

        subject_repo = record["subject"].get("repository") if isinstance(record.get("subject"), Mapping) else None
        if (
            requires_ukrainian_behavior_receipt(changed_paths, repository=subject_repo)
            and receipt.get("review_profile") != "ukrainian"
        ):
            return "learner-content change requires a ukrainian behavior-proof receipt"
    if receipt.get("review_profile") == "ukrainian":
        seat_error = _ukrainian_behavior_proof_error(
            receipt,
            subject=record["subject"],
            head_sha=head_sha,
            comments=comments,
            authenticated_login=authenticated_login,
            review_comment_paths=review_comment_paths or set(),
        )
        if seat_error:
            return seat_error
    else:
        author = receipt.get("author") or {}
        reviewer = receipt.get("reviewer") or {}
        if not author.get("family") or not reviewer.get("family"):
            return "behavior-proof receipt lacks concrete author/reviewer families"
        if str(author["family"]).lower() == str(reviewer["family"]).lower():
            return "behavior-proof receipt is not outside the author model family"
    proof = receipt.get("behavior_proof")
    if not isinstance(proof, dict) or proof.get("schema_version") != "behavior-proof.v1":
        return "behavior-proof receipt lacks the canonical behavior-proof.v1 envelope"
    for surface_name in ("source_aware", "source_blind"):
        surface = proof.get(surface_name)
        if not isinstance(surface, dict) or surface.get("status") not in {"pass", "n/a"}:
            return f"behavior-proof receipt has no passing/applicable {surface_name} surface"
        if surface["status"] == "n/a":
            reason = str(surface.get("reason") or surface.get("rationale") or "").strip()
            if not reason:
                return f"behavior-proof receipt has an unexplained n/a {surface_name} surface"
        if surface["status"] == "pass":
            clauses = surface.get("clauses")
            if not isinstance(clauses, list) or not any(
                isinstance(clause, dict) and clause.get("target_input_sha256") == reference["input_sha256"]
                for clause in clauses
            ):
                return f"behavior-proof receipt {surface_name} clauses are not target-bound"
    if accepted_notes is not None and approved_nonblocking:
        accepted_notes.extend(unverified_follow_up_notes(receipt["findings"]))
    return None


def _evidence_status(
    ledger: Mapping[str, Any],
    *,
    head_sha: str | None,
    comment_urls: set[str],
    comments: Sequence[Mapping[str, Any]] | None = None,
    authenticated_login: str | None = None,
    changed_paths: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Validate rows independently, then retire errors only at valid chain tips."""
    valid: dict[str, set[str]] = {}
    errors: dict[str, str] = {}
    notes_by_evidence: dict[str, list[dict[str, Any]]] = {}
    subject = {"repository": ledger["identity"]["repository"], "pr": ledger["pr"]["number"]}
    comment_paths = {path for url in comment_urls if (path := _review_comment_path(url, subject)) is not None}
    review_paths = {
        path
        for item in ledger["evidence"] if item["type"] == "review"
        if (path := _review_comment_path(item.get("url"), subject)) is not None
    }
    for record in ledger["evidence"]:
        kind = record["type"]
        commit = record["subject"]["commit"]
        if kind in CURRENT_HEAD_EVIDENCE and head_sha and commit != head_sha:
            errors[record["id"]] = f"{record['ac_id']}: {kind} evidence is not bound to current PR head"
            continue
        if kind == "behavior_proof":
            notes: list[dict[str, Any]] = []
            reference_error = _behavior_proof_reference_error(
                record,
                head_sha=head_sha,
                comments=comments,
                authenticated_login=authenticated_login,
                review_comment_paths=review_paths,
                changed_paths=changed_paths,
                accepted_notes=notes,
            )
            if reference_error:
                errors[record["id"]] = f"{record['ac_id']}: {reference_error}"
                continue
            notes_by_evidence[record["id"]] = [
                {"evidence_id": record["id"], "ac_id": record["ac_id"], **note}
                for note in notes
            ]
        if kind == "review" and _review_comment_path(record["url"], subject) not in comment_paths:
            errors[record["id"]] = f"{record['ac_id']}: review receipt URL is absent from authoritative PR comments"
            continue

    superseders = {
        record["details"]["supersedes_evidence_id"]: record["id"]
        for record in ledger["evidence"]
        if "supersedes_evidence_id" in record["details"]
    }
    # Validation guarantees earlier-only links and at most one superseder.
    # Reverse ledger order resolves every chain in linear time without recursion.
    tips: dict[str, str] = {}
    for record in reversed(ledger["evidence"]):
        record_id = record["id"]
        successor = superseders.get(record_id)
        tips[record_id] = tips[successor] if successor else record_id
    retired = {record_id: error for record_id, error in errors.items() if tips[record_id] not in errors}
    valid_ids: set[str] = set()
    for record in ledger["evidence"]:
        if record["id"] not in superseders and record["id"] not in errors:
            valid_ids.add(record["id"])
            valid.setdefault(record["ac_id"], set()).add(record["type"])
    return {
        "valid_evidence": valid,
        "valid_evidence_ids": valid_ids,
        "invalid_evidence": [error for record_id, error in errors.items() if record_id not in retired],
        "superseded_evidence_ids": [record["id"] for record in ledger["evidence"] if record["id"] in superseders],
        "retired_evidence_errors": retired,
        "unverified_follow_up_notes": [
            note for record_id, notes in notes_by_evidence.items()
            if record_id in valid_ids for note in notes
        ],
    }


def _criteria_due_blockers(
    ledger: Mapping[str, Any],
    valid_evidence: Mapping[str, set[str]],
    *,
    target_state: str,
) -> list[str]:
    target_rank = STATE_RANK[target_state]
    blockers: list[str] = []
    for item in ledger["ac_snapshot"]["criteria"]:
        if not item["applicable"] or STATE_RANK[item["due_state"]] > target_rank:
            continue
        missing = sorted(set(item["required_evidence"]) - valid_evidence.get(item["id"], set()))
        if missing:
            blockers.append(f"{item['id']}: missing typed evidence {', '.join(missing)}")
    return blockers


def _latest_premerge_local(
    ledger: Mapping[str, Any], *, head_sha: str | None = None, branch: str | None = None,
) -> Mapping[str, Any] | None:
    for receipt in reversed(ledger["observation_receipts"]):
        observation = receipt.get("observation") or {}
        local = observation.get("local")
        if not isinstance(local, dict):
            continue
        if "recovered_from_preserved" in local:
            from lu_machinery.orchestration.lifecycle_observation import recovery_refusal

            if recovery_refusal(ledger, local, head_sha=head_sha, branch=branch):
                continue
        else:
            # Local-only captures have no PR object. Git log starts at the
            # observed head. Preserved recoveries use their own ancestry proof.
            captured_pr = (observation.get("github") or {}).get("pr") or {}
            if branch and (local.get("branch") != branch or captured_pr.get("head_branch", branch) != branch):
                continue
            if head_sha and (
                not local.get("commits") or local["commits"][0].get("sha") != head_sha
                or captured_pr.get("head_sha", head_sha) != head_sha
            ):
                continue
        authorized = bool(local.get("worktree_branch_matches")) or _publish_branch_authorizes(local)
        if (
            local.get("dispatch_worktree_used")
            and local.get("worktree_present")
            and authorized
            and local.get("commits")
        ):
            if not local.get("worktree_branch_matches"):
                # Keep the stored receipt unchanged. Readiness sees the mapping.
                local = {**local, "worktree_branch_matches": True}
            return local
    return None


def _local_readiness(local: Mapping[str, Any], *, prior: Mapping[str, Any] | None = None) -> list[str]:
    blockers: list[str] = []
    if local.get("primary_clean") is not True:
        blockers.append("primary checkout is not clean")
    if prior is not None:
        recorded = prior.get("primary_checkout")
        if recorded == ".":
            # Host-independent captures are relative to the Git checkout,
            # never the shared state directory or an arbitrary current path.
            from lu_machinery.orchestration.lifecycle_observation import _REPOSITORY_ROOT

            root = _REPOSITORY_ROOT.get()
            recorded = None
            if root is not None:
                with suppress(LifecycleError, OSError):
                    recorded = str(_primary_checkout(root))
        if not recorded or recorded != local.get("primary_checkout"):
            blockers.append("primary checkout does not match the implementation observation")
    implementation = prior if prior is not None else local
    if not implementation.get("dispatch_worktree_used"):
        blockers.append("implementation was not observed in a dispatch worktree")
    if not implementation.get("worktree_present"):
        blockers.append("the claimed dispatch worktree was absent from git worktree list")
    if not implementation.get("worktree_branch_matches"):
        blockers.append("the claimed dispatch worktree branch did not match Git authority")
    commits = implementation.get("commits") or []
    if not commits:
        blockers.append("no task commits were available for X-Agent validation")
    if prior is not None and local.get("commits"):
        commits = [*commits, *local["commits"]]
    for commit in commits:
        trailers = commit.get("x_agent_trailers") or []
        if (
            not trailers
            and implementation.get("branch")
            and commit.get("subject") == f"Merge branch 'main' into {implementation['branch']}"
            and len(commit.get("parents") or []) == 2
            and commit.get("second_parent_on_main") is True
            and commit.get("verified_publisher_merge") is True
        ):
            continue
        if len(trailers) != 1 or not str(trailers[0]).split(":", 1)[-1].strip():
            blockers.append(f"commit {commit.get('sha', 'unknown')} lacks exactly one valid X-Agent trailer")
    forbidden = implementation.get("forbidden_paths") or []
    if prior is not None and local.get("forbidden_paths"):
        forbidden = [*forbidden, *local["forbidden_paths"]]
    if forbidden:
        blockers.append(f"forbidden/generated paths changed: {', '.join(forbidden)}")
    return blockers


def _review_passed(ledger: Mapping[str, Any], valid_evidence_ids: set[str]) -> bool:
    return any(record["type"] == "review" and record["id"] in valid_evidence_ids for record in ledger["evidence"])


def _checks_status(required: list[str], checks: list[Mapping[str, Any]]) -> tuple[bool, bool, list[str]]:
    """A required name fails when any row that survives the shared collapse is red or pending."""
    named, _other = group_collapsed_by_name([dict(check) for check in checks if isinstance(check, Mapping)])
    missing = [name for name in required if name not in named]
    pending = [
        name for name in required if name in named and any(row.get("status") != "COMPLETED" for row in named[name])
    ]
    failed = [
        name
        for name in required
        if name in named
        and any(
            row.get("status") == "COMPLETED" and row.get("conclusion") not in {"SUCCESS", "NEUTRAL", "SKIPPED"}
            for row in named[name]
        )
    ]
    return not (missing or pending or failed), bool(pending or missing), failed


def evaluate(payload: Mapping[str, Any], observation: Mapping[str, Any]) -> dict[str, Any]:
    ledger = validate_lifecycle(payload)
    if observation.get("schema_version") != OBSERVATION_SCHEMA_VERSION:
        raise LifecycleError("unsupported closeout observation schema")
    github = observation.get("github")
    local = observation.get("local")
    if not isinstance(github, Mapping) or not isinstance(local, Mapping):
        raise LifecycleError("observation requires github and local objects")
    issue = github.get("issue") or {}
    pr = github.get("pr") or {}
    identity = ledger["identity"]
    hard: list[str] = []
    waiting: list[str] = []
    actions: list[str] = []
    last_success = "ISSUE_LINKED"

    if github.get("error"):
        hard.append(f"GitHub observation failed: {github['error']}")

    if not _same_repository(github.get("repository"), identity["repository"]):
        hard.append("authoritative GitHub repository does not match task identity")
    registered_epics = github.get("registered_stream_epics")
    epic_repository = github.get("stream_epic_repository")
    if epic_repository is None:
        epic_repository = identity["repository"]
    if issue.get("number") != identity["github_issue_number"]:
        hard.append("authoritative GitHub issue does not match task identity")
    if not _issue_url_matches(identity, issue.get("url")):
        hard.append("authoritative GitHub issue URL does not match task identity")
    if not repository_identity_valid(epic_repository) or not stream_epic_url_matches(identity, epic_repository):
        membership = _membership_refusal("identity stream epic URL does not match the registered repository and number")
    else:
        membership = resolve_membership(
            issue_number=identity["github_issue_number"],
            stream_epic=identity["stream_epic"],
            native_parent_epic=issue.get("parent_epic"),
            repository=identity["repository"],
            native_parent_repository=issue.get("parent_repository"),
            epic_repository=epic_repository,
            registered_epics=registered_epics,
            membership_report=github.get("membership_audit"),
            allow_dispatch_fallback=str(pr.get("state") or "").upper() == "MERGED",
        )
    if not membership["valid"]:
        hard.append(
            f"issue membership does not resolve to the identity's exact registered stream epic: {membership['reason']}"
        )

    issue_criteria: list[dict[str, Any]] = []
    try:
        issue_criteria = parse_issue_acceptance_criteria(str(issue.get("body") or ""))
    except LifecycleError as exc:
        hard.append(str(exc))
    if issue_criteria:
        snapshot_projection = [{"id": item["id"], "text": item["text"]} for item in ledger["ac_snapshot"]["criteria"]]
        issue_projection = [{"id": item["id"], "text": item["text"]} for item in issue_criteria]
        if issue_projection != snapshot_projection:
            hard.append("issue acceptance criteria drift from the immutable AC snapshot")
        else:
            last_success = "ACS_FINALIZED"

    expected_pr = ledger["pr"]["number"]
    head_sha = pr.get("head_sha") if isinstance(pr, Mapping) else None
    raw_comments = [comment for comment in github.get("comments") or [] if isinstance(comment, Mapping)]
    comment_urls = {str(comment.get("url")) for comment in raw_comments if comment.get("url")}
    login = github.get("authenticated_login")
    changed_paths = pr.get("files") if isinstance(pr, Mapping) and "files" in pr else None
    if changed_paths is None and isinstance(local, Mapping) and isinstance(local.get("changed_paths"), list):
        changed_paths = local.get("changed_paths")
    evidence_status = _evidence_status(
        ledger,
        head_sha=head_sha,
        comment_urls=comment_urls,
        comments=raw_comments,
        authenticated_login=login if isinstance(login, str) else None,
        changed_paths=changed_paths,
    )
    valid_evidence = evidence_status["valid_evidence"]
    valid_evidence_ids = evidence_status["valid_evidence_ids"]
    hard.extend(evidence_status["invalid_evidence"])

    branch = pr.get("head_branch")
    for receipt in ledger["observation_receipts"]:
        recovered = (receipt.get("observation") or {}).get("local") or {}
        if "recovered_from_preserved" in recovered:
            from lu_machinery.orchestration.lifecycle_observation import recovery_refusal

            refusal = recovery_refusal(ledger, recovered, head_sha=head_sha, branch=branch)
            if refusal:
                hard.append(refusal)
    prior_local = None
    if head_sha and branch and (
        not local.get("worktree_present") or local.get("worktree") == local.get("primary_checkout")
        or (not local.get("commits") and local.get("worktree_branch_matches"))
    ):
        prior_local = _latest_premerge_local(ledger, head_sha=head_sha, branch=branch)
    readiness_blockers = _local_readiness(local, prior=prior_local)
    # A portable capture can attest implementation facts, but only a
    # successful current observation names the absolute Git primary.
    primary = local.get("primary_checkout")
    if not isinstance(primary, str) or not Path(primary).is_absolute() or local.get("error"):
        readiness_blockers.append("current primary checkout could not be verified")
    if prior_local is not None:
        if local.get("branch") != branch:
            readiness_blockers.append("observed branch does not match the PR head branch")
        if local.get("commits") and local["commits"][0].get("sha") != head_sha:
            readiness_blockers.append("observed commits do not match the PR head")
    readiness_blockers.extend(_criteria_due_blockers(ledger, valid_evidence, target_state="IMPLEMENTATION_READY"))
    if not readiness_blockers and last_success == "ACS_FINALIZED":
        last_success = "IMPLEMENTATION_READY"
    elif last_success == "ACS_FINALIZED":
        hard.extend(readiness_blockers)

    if expected_pr is None:
        waiting.append("PR is not yet bound to the lifecycle ledger")
        actions.append("bind the exact PR number")
    elif pr.get("number") != expected_pr or _github_path(pr.get("url"), identity["repository"]) != f"pull/{expected_pr}":
        hard.append("authoritative PR does not match the lifecycle binding")
    else:
        pr_state = str(pr.get("state") or "").upper()
        if pr_state == "OPEN":
            last_success = "PR_OPEN"
            if pr.get("is_draft"):
                waiting.append("PR remains a draft")
                actions.append("mark the PR ready for review before requesting the gate")
        requested_changes = bool(pr.get("requested_changes"))
        if requested_changes:
            last_success = "CHANGES_REQUESTED"
            hard.append("unresolved requested changes remain on the PR")
            actions.append("address requested changes and obtain fresh current-head review")
        elif pr_state == "OPEN":
            review_ok = _review_passed(ledger, valid_evidence_ids)
            if not review_ok:
                last_success = "REVIEW_REQUESTED"
                waiting.append("independent outside-author-family review is pending")
                actions.append("record a current-head outside-family review receipt")
            else:
                review_due = _criteria_due_blockers(ledger, valid_evidence, target_state="REVIEW_PASSED")
                if review_due:
                    hard.extend(review_due)
                else:
                    last_success = "REVIEW_PASSED"
                    auto_enabled = pr.get("auto_merge_enabled_at")
                    review_times = [
                        record["recorded_at"]
                        for record in ledger["evidence"]
                        if record["type"] == "review" and record["id"] in valid_evidence_ids
                    ]
                    if auto_enabled and review_times and _utc_timestamp(auto_enabled) < max(
                        _utc_timestamp(recorded_at) for recorded_at in review_times
                    ):
                        hard.append("auto-merge was armed before the verified review gate")
                checks_ok, checks_waiting, checks_failed = _checks_status(
                    ledger["required_checks"], list(pr.get("checks") or [])
                )
                if checks_failed:
                    hard.append(f"required CI failed: {', '.join(checks_failed)}")
                elif checks_waiting:
                    waiting.append("required CI is pending")
                elif checks_ok:
                    ci_due = _criteria_due_blockers(ledger, valid_evidence, target_state="CI_PASSED")
                    if ci_due:
                        hard.extend(ci_due)
                    else:
                        last_success = "CI_PASSED"
                        waiting.append("reviewed green PR remains open")
                        actions.append("arm or await auto-merge, then reconcile the merged PR")

        if pr_state == "MERGED":
            review_ok = _review_passed(ledger, valid_evidence_ids)
            checks_ok, checks_waiting, checks_failed = _checks_status(
                ledger["required_checks"], list(pr.get("checks") or [])
            )
            if not review_ok:
                hard.append("merged PR lacks verified current-head outside-family review")
            else:
                auto_enabled = pr.get("auto_merge_enabled_at")
                review_times = [
                    record["recorded_at"]
                    for record in ledger["evidence"]
                    if record["type"] == "review" and record["id"] in valid_evidence_ids
                ]
                if auto_enabled and review_times and _utc_timestamp(auto_enabled) < max(
                    _utc_timestamp(recorded_at) for recorded_at in review_times
                ):
                    hard.append("auto-merge was armed before the verified review gate")
            if checks_failed:
                hard.append(f"merged PR has failed required CI: {', '.join(checks_failed)}")
            elif checks_waiting:
                waiting.append("merged PR still has pending required CI")
            if not pr.get("merge_sha"):
                hard.append("GitHub reports merged PR without a merge commit")
            elif review_ok and checks_ok:
                review_due = _criteria_due_blockers(ledger, valid_evidence, target_state="REVIEW_PASSED")
                ci_due = _criteria_due_blockers(ledger, valid_evidence, target_state="CI_PASSED")
                merged_due = _criteria_due_blockers(ledger, valid_evidence, target_state="MERGED")
                boundary_due = list(dict.fromkeys([*review_due, *ci_due, *merged_due]))
                if boundary_due:
                    hard.extend(boundary_due)
                else:
                    last_success = "MERGED"
        elif pr_state == "CLOSED":
            hard.append("PR closed without merge")

    goal = ledger["terminal_goal"]
    deployments = github.get("deployments") or []
    deployed = any(
        item.get("state") == "SUCCESS" and item.get("sha") in {pr.get("merge_sha"), pr.get("head_sha")}
        for item in deployments
        if isinstance(item, Mapping)
    )
    if last_success == "MERGED" and goal in {"deploy", "certify"}:
        if deployed:
            deploy_due = _criteria_due_blockers(ledger, valid_evidence, target_state="DEPLOYED")
            if deploy_due:
                hard.extend(deploy_due)
            else:
                last_success = "DEPLOYED"
        else:
            waiting.append("terminal goal requires deployment")
            actions.append("deploy the merged commit and record authoritative evidence")
    certified = any(
        record["type"] == "certification" and record["id"] in valid_evidence_ids
        for record in ledger["evidence"]
    )
    if last_success == "DEPLOYED" and goal == "certify":
        if certified:
            certify_due = _criteria_due_blockers(ledger, valid_evidence, target_state="CERTIFIED")
            if certify_due:
                hard.extend(certify_due)
            else:
                last_success = "CERTIFIED"
        else:
            waiting.append("terminal goal requires certification")
            actions.append("record certification evidence bound to the deployed commit")

    remote_goal_state = {"merge": "MERGED", "deploy": "DEPLOYED", "certify": "CERTIFIED"}[goal]
    goal_reached = STATE_RANK.get(last_success, -1) >= STATE_RANK[remote_goal_state]
    remaining = ledger["remaining_scope"]
    if remaining["status"] == "open":
        hard.append("remaining scope is open and has not been transferred")
        actions.append("create and reciprocally link a single-stream follow-up issue")
    elif remaining["status"] == "transferred":
        follow_up = github.get("follow_up") or {}
        if follow_up.get("number") != remaining["follow_up_issue"]:
            hard.append("authoritative follow-up issue does not match transferred scope")
        follow_up_membership = resolve_membership(
            issue_number=remaining["follow_up_issue"],
            stream_epic=remaining["follow_up_stream_epic"],
            native_parent_epic=follow_up.get("parent_epic"),
            repository=identity["repository"],
            native_parent_repository=follow_up.get("parent_repository"),
            epic_repository=epic_repository,
            registered_epics=registered_epics,
            membership_report=github.get("membership_audit"),
        )
        if not follow_up_membership["valid"]:
            hard.append(
                "follow-up issue membership does not resolve to the transferred "
                f"stream epic: {follow_up_membership['reason']}"
            )
        if not follow_up.get("reciprocal_links_verified"):
            hard.append("original and follow-up issues are not reciprocally linked")

    checked = {item["id"]: item["checked"] for item in issue_criteria}
    preclose_missing = _criteria_due_blockers(ledger, valid_evidence, target_state=remote_goal_state)
    preclose_unchecked = [
        item["id"]
        for item in ledger["ac_snapshot"]["criteria"]
        if item["applicable"]
        and STATE_RANK[item["due_state"]] <= STATE_RANK[remote_goal_state]
        and not checked.get(item["id"], False)
    ]
    if _normalized_issue_state(issue) == "CLOSED":
        if not goal_reached or preclose_missing or preclose_unchecked or remaining["status"] == "open":
            hard.append("issue closed before terminal goal and pre-close AC proof were complete")
        else:
            last_success = "ISSUE_CLOSED"
            close_due = _criteria_due_blockers(ledger, valid_evidence, target_state="ISSUE_CLOSED")
            if close_due:
                hard.extend(close_due)
    elif goal_reached:
        waiting.append("merged/deployed work is not yet reconciled to an actually closed issue")
        if not github.get("error"):
            actions.append("sync evidenced AC checkboxes, then explicitly close the issue")

    cleanup_ok = (
        not local.get("worktree_present")
        and not local.get("local_branch_present")
        and not local.get("remote_branch_present")
    )
    if last_success == "ISSUE_CLOSED":
        if cleanup_ok:
            cleanup_due = _criteria_due_blockers(ledger, valid_evidence, target_state="CLEANED_UP")
            all_unchecked = [
                item["id"]
                for item in ledger["ac_snapshot"]["criteria"]
                if item["applicable"] and not checked.get(item["id"], False)
            ]
            if cleanup_due:
                hard.extend(cleanup_due)
            if all_unchecked:
                hard.append(f"applicable issue ACs remain unchecked: {', '.join(all_unchecked)}")
            if not cleanup_due and not all_unchecked:
                last_success = "CLEANED_UP"
        else:
            waiting.append("merged task branch or dispatch worktree still requires cleanup")
            actions.append("remove the exact worktree and local/remote task branches")

    if hard and not actions:
        actions.append(f"owner {ledger['author_family']}: resolve the listed hard blockers and reconcile again")
    if hard:
        state = "BLOCKED_WITH_RECEIPT"
        disposition = "blocked"
    else:
        state = last_success
        if state == "CLEANED_UP":
            disposition = "complete"
        elif waiting:
            disposition = "waiting"
        else:
            disposition = "ready"
    return {
        "state": state,
        "last_success_state": last_success,
        "disposition": disposition,
        "hard_blockers": list(dict.fromkeys(hard)),
        "waiting": list(dict.fromkeys(waiting)),
        "next_actions": list(dict.fromkeys(actions)),
        "valid_evidence": {key: sorted(value) for key, value in valid_evidence.items()},
        "superseded_evidence_ids": evidence_status["superseded_evidence_ids"],
        "retired_evidence_errors": evidence_status["retired_evidence_errors"],
        "unverified_follow_up_notes": evidence_status["unverified_follow_up_notes"],
        "preclose_missing_evidence": preclose_missing,
        "preclose_unchecked": preclose_unchecked,
        "goal_reached": goal_reached,
        "membership": membership,
    }


def reconcile(
    payload: Mapping[str, Any],
    observation: Mapping[str, Any],
    *,
    now: str,
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    ledger = validate_lifecycle(payload)
    result = evaluate(ledger, observation)
    observation_digest = digest(_observation_material(observation))
    receipt_material = {
        "observation_digest": observation_digest,
        "observed_at": str(observation.get("observed_at") or now),
        "owner": ledger["author_family"],
        "state": result["state"],
        "disposition": result["disposition"],
        "hard_blockers": result["hard_blockers"],
        "waiting": result["waiting"],
        "next_actions": result["next_actions"],
        "observation": {
            **deepcopy(dict(observation)),
            "projection": {
                "last_success_state": result["last_success_state"],
                "goal_reached": result["goal_reached"],
                "valid_evidence": result["valid_evidence"],
                "unverified_follow_up_notes": result["unverified_follow_up_notes"],
                "membership": result["membership"],
            },
        },
    }
    replay_key = digest(
        {
            "observation": observation_digest,
            "ledger": _ledger_projection_material(ledger),
            "result": {
                key: receipt_material[key]
                for key in ("state", "disposition", "hard_blockers", "waiting", "next_actions")
            },
            "unverified_follow_up_notes": result["unverified_follow_up_notes"],
        }
    )
    for existing in ledger["observation_receipts"]:
        existing_key = (existing.get("observation") or {}).get("replay_key")
        if existing_key == replay_key:
            return ledger, existing, True
    receipt_material["observation"]["replay_key"] = replay_key
    receipt = {"id": digest(receipt_material), **receipt_material}
    ledger["observation_receipts"].append(receipt)
    ledger["current_state"] = result["state"]
    ledger["updated_at"] = now
    return validate_lifecycle(ledger), receipt, False


def mutation_operation_id(payload: Mapping[str, Any], action: str) -> str:
    ledger = validate_lifecycle(payload)
    if action not in {"sync-acs", "arm-auto-merge", "close-issue"}:
        raise LifecycleError(f"unsupported mutation action: {action}")
    return digest(
        {
            "lifecycle_id": ledger["lifecycle_id"],
            "action": action,
            "pr": ledger["pr"],
            "ac_hash": ledger["ac_snapshot"]["content_hash"],
            "evidence_ids": [item["id"] for item in ledger["evidence"]],
            "remaining_scope": ledger["remaining_scope"],
        }
    )


def mutation_status(payload: Mapping[str, Any], operation_id: str) -> str | None:
    ledger = validate_lifecycle(payload)
    events = [event for event in ledger["mutation_receipts"] if event["operation_id"] == operation_id]
    return events[-1]["status"] if events else None


def append_mutation_event(
    payload: Mapping[str, Any],
    *,
    operation_id: str,
    action: str,
    status: str,
    authorized_by: str,
    requested_at: str,
    completed_at: str | None,
    remote_mutation_performed: bool,
    detail: str,
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    ledger = validate_lifecycle(payload)
    event_material = {
        "operation_id": operation_id,
        "action": action,
        "status": status,
        "authorized_by": _clean_text(authorized_by, "mutation authorizer", maximum=200),
        "requested_at": requested_at,
        "completed_at": completed_at,
        "remote_mutation_performed": remote_mutation_performed,
        "detail": " ".join(detail.split()),
    }
    event = {"id": digest(event_material), **event_material}
    for existing in ledger["mutation_receipts"]:
        if existing["id"] == event["id"]:
            return ledger, existing, True
    ledger["mutation_receipts"].append(event)
    ledger["updated_at"] = completed_at or requested_at
    return validate_lifecycle(ledger), event, False


def migrate_legacy(
    payload: Mapping[str, Any],
    *,
    identity: Mapping[str, Any],
    policy: Mapping[str, Mapping[str, Any]],
    issue_body: str,
    required_checks: list[str],
    author_family: str,
    now: str,
) -> dict[str, Any]:
    """Migrate an older unversioned ledger without rewriting proof history."""
    if payload.get("schema_version") == SCHEMA_VERSION:
        return validate_lifecycle(payload)
    snapshot = build_ac_snapshot(issue_body, policy, finalized_at=now)
    migrated = build_lifecycle(
        identity,
        author_family=author_family,
        ac_snapshot=snapshot,
        required_checks=required_checks,
        now=now,
        pr_number=payload.get("pr_number"),
        migration_source=str(payload.get("schema_version") or "unversioned"),
        legacy=True,
    )
    for key in ("evidence", "observation_receipts", "mutation_receipts"):
        value = payload.get(key)
        if isinstance(value, list):
            migrated[key] = deepcopy(value)
    migrated["updated_at"] = now
    return validate_lifecycle(migrated)

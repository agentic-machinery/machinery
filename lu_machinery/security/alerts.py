"""GitHub security-alert watcher and routed fix-brief generator.

Reads the fleet repository registry (``fleet_repos.yaml``), queries the three
GitHub security alert APIs strictly through ``lu_machinery.common.github_client``,
emits JSON and Prometheus textfile metrics, and renders a fix brief + dispatch
command routed through the model catalog without ever dispatching.

The same read also records fleet-security enrollment (machinery#1081): whether
the default branch calls the reusable workflow by full SHA or from its host
repository at the same commit, whether that call's CI
evidence could be read, and any OSS findings the workflow annotations expose.
"""

from __future__ import annotations

import base64
import json
import math
import os
import re
import shlex
import tempfile
import time
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import yaml
from prometheus_client import CollectorRegistry, Gauge, generate_latest, write_to_textfile

from lu_machinery.common import github_client, json_depth
from lu_machinery.orchestration.fleet_repos import (
    ActiveFleetRepo,
    FleetRepo,
    FleetRepoError,
    canonical_repo_key,
    load_fleet_repos,
    resolve_active_fleet_repo,
)
from lu_machinery.review.model_catalog import ModelCatalogError, load_model_catalog, validate_catalog
from lu_machinery.review.role_resolution import RoleCandidate, resolve_role

TOOLS: tuple[str, ...] = ("code_scanning", "dependabot", "secret_scanning")
STANDARD_SEVERITIES: tuple[str, ...] = ("critical", "high", "medium", "low")
SEVERITIES: tuple[str, ...] = (*STANDARD_SEVERITIES, "unknown")

DEFAULT_SECURITY_ROLE = "code_review_critical"
_CODING_ROLES = frozenset({"agentic_coding", "implementation"})

METRIC_OPEN_ALERTS = "lu_security_alerts_open"
METRIC_FEATURE_ENABLED = "lu_security_alerts_feature_enabled"
METRIC_SOURCE_OK = "lu_security_alerts_source_ok"
METRIC_SCAN_TIMESTAMP = "lu_security_alerts_scan_timestamp_seconds"
# New series (machinery#1081). Existing metric names stay stable.
METRIC_FLEET_SECURITY_STATE = "lu_security_alerts_fleet_security_state"
METRIC_FLEET_SECURITY_FINDINGS = "lu_security_alerts_fleet_security_findings"

_FLEET_SECURITY_WORKFLOW_PATH = ".github/workflows/fleet-security.yml"
FLEET_SECURITY_STATES: tuple[str, ...] = (
    "missing_enrollment",
    "inaccessible_evidence",
    "zero_findings",
    "findings",
)
_FLEET_GATE_JOB = "Fleet security gate"
_FLEET_JOB_NAMES: tuple[str, ...] = (
    "actionlint",
    "ShellCheck",
    "zizmor",
    "Secret scan (TruffleHog)",
    "Trivy dependencies and licences",
    "Trivy IaC and misconfiguration",
    "Trivy container image",
    _FLEET_GATE_JOB,
)
_MAX_WORKFLOW_FILES = 100
_MAX_WORKFLOW_BYTES = 1_048_576
_MAX_OSS_FINDINGS = 500

_SCAN_SCHEMA_VERSION = "security-alerts-scan.v1"
_BRIEF_SCHEMA_VERSION = "security-alerts-brief.v1"
_TRIAGE_RUNBOOK_PATH = "docs/runbooks/secret-scanning.md"
_MAX_PAGES = 100
_DEFAULT_TIMEOUT = 30.0
_MAX_MESSAGE_CHARS = 240

_SLUG_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")

_ENDPOINT_SUFFIXES: dict[str, str] = {
    "code_scanning": "code-scanning/alerts?state=open&per_page=100",
    "dependabot": "dependabot/alerts?state=open&per_page=100",
    "secret_scanning": "secret-scanning/alerts?state=open&per_page=100&hide_secret=true",
}
_NUMERIC_REPO_PATH_RE = re.compile(r"^repositories/([0-9]+)/(.+)$")

# Explicit GitHub REST phrases that positively identify a disabled security feature.
# Generic 403/404 responses (permissions, rate limits, missing repository) stay API errors.
_SHARED_DISABLED_PHRASES: tuple[str, ...] = (
    "advanced security must be enabled",
    "advanced security is not enabled",
    "code security must be enabled",
    "code security is not enabled",
)
_TOOL_DISABLED_PHRASES: dict[str, tuple[str, ...]] = {
    "code_scanning": (
        "code scanning is not enabled",
        "code scanning is disabled",
        "no analysis found",
    ),
    "dependabot": (
        "dependabot alerts are disabled",
        "dependabot alerts are not enabled",
        "vulnerability alerts are disabled",
        "vulnerability alerts are not enabled",
    ),
    "secret_scanning": (
        "secret scanning is disabled",
        "secret scanning is not enabled",
    ),
}

_FULL_SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
_ALLOWED_RUN_EVENTS = frozenset({"push", "schedule", "workflow_dispatch"})
_WORKFLOW_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.ya?ml\Z")
_YAML_NAME_RE = re.compile(r"\.ya?ml\Z", re.IGNORECASE)
_BRANCH_RE = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._/-]{0,250}\Z")
_REF_RE = re.compile(r"[A-Za-z0-9._/-]{1,128}\Z")
_CHECK_RUN_URL_RE = re.compile(r"^https://api\.github\.com/repos/([^/]+)/([^/]+)/check-runs/([0-9]+)/?\Z")

_SEVERITY_MAP: dict[str, str] = {
    "critical": "critical",
    "high": "high",
    "error": "high",
    "medium": "medium",
    "moderate": "medium",
    "warning": "medium",
    "low": "low",
    "note": "low",
}


class SecurityAlertsError(RuntimeError):
    """Fail-closed error for security-alert scanning, routing, or output."""

    def __init__(self, message: str, *, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


@dataclass(frozen=True)
class WorkerSelection:
    role: str
    seat: str
    route_name: str
    model_id: str
    wire_id: str
    family: str
    route: str
    transport: str
    effort: str
    argv: tuple[str, ...]
    catalog_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "seat": self.seat,
            "route_name": self.route_name,
            "model_id": self.model_id,
            "wire_id": self.wire_id,
            "family": self.family,
            "route": self.route,
            "transport": self.transport,
            "effort": self.effort,
            "argv": list(self.argv),
            "catalog_digest": self.catalog_digest,
        }


@dataclass(frozen=True)
class BriefResult:
    repo_key: str
    github: str
    generated_at: str
    worker: WorkerSelection
    alerts: Mapping[str, Any]
    fleet_security: Mapping[str, Any]
    owned_paths: tuple[str, ...]
    dispatch_argv: tuple[str, ...]
    dispatch_command: str
    brief_markdown: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": _BRIEF_SCHEMA_VERSION,
            "repo": self.repo_key,
            "github": self.github,
            "generated_at": self.generated_at,
            "worker": self.worker.to_dict(),
            "alerts": dict(self.alerts),
            "fleet_security": dict(self.fleet_security),
            "owned_paths": list(self.owned_paths),
            "dispatch_argv": list(self.dispatch_argv),
            "dispatch_command": self.dispatch_command,
            "brief_markdown": self.brief_markdown,
        }


def _validate_timeout(timeout: float) -> float:
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise SecurityAlertsError("timeout must be a positive finite number", exit_code=2)
    return float(timeout)


def validate_output_path(path: Path | str, *, label: str) -> Path:
    raw = str(path)
    if not raw or not raw.strip():
        raise SecurityAlertsError(f"{label} must be a non-empty path", exit_code=2)
    if "\x00" in raw or any(unicodedata.category(ch) in {"Cc", "Cf", "Zl", "Zp"} for ch in raw):
        raise SecurityAlertsError(f"{label} contains unsafe control or format characters", exit_code=2)
    dest = Path(raw)
    if dest.is_symlink():
        raise SecurityAlertsError(f"{label} refuses symlink destination", exit_code=2)
    if dest.exists() and not dest.is_file():
        raise SecurityAlertsError(f"{label} must be a regular file path", exit_code=2)
    if dest.parent.exists() and (dest.parent.is_symlink() or not dest.parent.is_dir()):
        raise SecurityAlertsError(f"{label} parent must be a real directory", exit_code=2)
    return dest


def _validate_task_id(task_id: str) -> str:
    if not isinstance(task_id, str) or not _TASK_ID_RE.fullmatch(task_id):
        raise SecurityAlertsError("task_id must match [A-Za-z0-9][A-Za-z0-9._-]{0,127}", exit_code=2)
    return task_id


def _validate_prompt_file_arg(prompt_file: str) -> str:
    if not isinstance(prompt_file, str) or not prompt_file.strip():
        raise SecurityAlertsError("prompt_file must be a non-empty string", exit_code=2)
    if "\x00" in prompt_file or any(unicodedata.category(ch) in {"Cc", "Cf", "Zl", "Zp"} for ch in prompt_file):
        raise SecurityAlertsError("prompt_file contains unsafe control or format characters", exit_code=2)
    return f"./{prompt_file}" if prompt_file.startswith("-") else prompt_file


def _sanitize_text(value: Any, *, max_chars: int = _MAX_MESSAGE_CHARS) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = _ANSI_RE.sub("", value)
    cleaned = "".join(
        " " if ch in "\r\n\t" else ch
        for ch in cleaned
        if unicodedata.category(ch) not in {"Cc", "Cf", "Zl", "Zp"}
    )
    collapsed = " ".join(cleaned.split())
    if len(collapsed) > max_chars:
        return collapsed[: max_chars - 3].rstrip() + "..."
    return collapsed


def _sanitize_md_cell(value: Any, *, max_chars: int = _MAX_MESSAGE_CHARS) -> str:
    return _sanitize_text(value, max_chars=max_chars).replace("|", "\\|").replace("`", "'")


def _caller_cell(value: Any) -> str:
    """Render a finding's caller in the brief's findings table. A bare job name has none."""
    return _sanitize_md_cell(value) or "-"


def _gate_job_cell(value: Any) -> str:
    """Render the gate job id that identifies a finding's caller; anything but an id is ``-``."""
    return str(value) if type(value) is int and value > 0 else "-"


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _safe_owned_path(raw: Any) -> str | None:
    """Validate one alert-derived repository-relative path for ``--owned-path``."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if (
        not text
        or text in {"?"}
        or text.startswith(("/", "\\", "-"))
        or "\\" in text
        or "\x00" in text
        or "`" in text
        or "|" in text
    ):
        return None
    if any(unicodedata.category(ch) in {"Cc", "Cf", "Zl", "Zp"} for ch in text):
        return None
    parts = text.split("/")
    if any(part in {"", ".", ".."} or part.casefold() == ".git" for part in parts):
        return None
    return "/".join(parts)


def _repo_endpoint(active: ActiveFleetRepo, tool: str) -> str:
    parts = _split_slug(active.active_github)
    if parts is None:
        raise SecurityAlertsError(f"invalid GitHub repository slug for {active.repo.key!r}")
    owner, name = (quote(part, safe="") for part in parts)
    return f"repos/{owner}/{name}/{_ENDPOINT_SUFFIXES[tool]}"


def _is_feature_disabled(tool: str, status: int, error: str | None, value: Any) -> bool:
    if error == "github_rate_limited" or status not in {403, 404}:
        return False
    if not isinstance(value, Mapping):
        return False
    message = value.get("message")
    if not isinstance(message, str) or not message.strip():
        return False
    lowered = message.strip().lower()
    if "rate limit" in lowered:
        return False
    phrases = (*_SHARED_DISABLED_PHRASES, *_TOOL_DISABLED_PHRASES[tool])
    return any(phrase in lowered for phrase in phrases)


def _error_code(result: github_client.Result) -> str:
    if result.error == "github_rate_limited":
        return f"github_rate_limited:{result.reason}" if result.reason else "github_rate_limited"
    if result.error == "github_http_error":
        return f"github_http_{result.status}"
    if result.error:
        return str(result.error)
    return f"github_http_{result.status}"


def _normalize_severity(tool: str, alert: Mapping[str, Any]) -> str:
    if tool == "code_scanning":
        rule = alert.get("rule")
        if isinstance(rule, Mapping):
            for field in ("security_severity_level", "severity"):
                raw = rule.get(field)
                if isinstance(raw, str):
                    mapped = _SEVERITY_MAP.get(raw.strip().lower())
                    if mapped is not None:
                        return mapped
        return "unknown"
    if tool == "dependabot":
        for container_key in ("security_vulnerability", "security_advisory"):
            container = alert.get(container_key)
            if isinstance(container, Mapping):
                raw = container.get("severity")
                if isinstance(raw, str):
                    mapped = _SEVERITY_MAP.get(raw.strip().lower())
                    if mapped is not None:
                        return mapped
        return "unknown"
    if tool == "secret_scanning":
        raw = alert.get("severity")
        if isinstance(raw, str):
            mapped = _SEVERITY_MAP.get(raw.strip().lower())
            if mapped is not None:
                return mapped
        validity = alert.get("validity")
        if isinstance(validity, str) and validity.strip().lower() == "active":
            return "critical"
        return "high"
    return "unknown"


def _fetch_tool_alerts(
    client: Any,
    active: ActiveFleetRepo,
    tool: str,
    *,
    timeout: float,
) -> tuple[str, list[dict[str, Any]] | None, str | None]:
    """Fetch all open alerts for one ``(repo, tool)`` via ``github_client``.

    Returns ``(status, alerts, error_code)`` where ``status`` is one of
    ``"ok"``, ``"not_enabled"``, or ``"error"``.
    """
    try:
        initial_endpoint = _repo_endpoint(active, tool)
    except SecurityAlertsError:
        return "error", None, "invalid_repository_slug"
    slugs = _repo_slugs(active.repo)
    if slugs is None:
        return "error", None, "invalid_repository_slug"
    expected_path = initial_endpoint.split("?", 1)[0]
    expected_tool_suffix = _ENDPOINT_SUFFIXES[tool].split("?", 1)[0]
    endpoint: str | None = initial_endpoint
    known_repo_id: str | None = None
    repo_id_loaded = False

    collected: list[dict[str, Any]] = []
    seen_endpoints: set[str] = set()
    for _ in range(_MAX_PAGES):
        if endpoint is None or endpoint in seen_endpoints:
            return "error", None, "github_pagination_loop"
        seen_endpoints.add(endpoint)
        try:
            result = client.request("GET", endpoint, timeout=timeout, fresh=True)
        except github_client.GitHubRateLimited as exc:
            reason = f":{exc.reason}" if exc.reason else ""
            return "error", None, f"github_rate_limited{reason}"
        except Exception as exc:
            return "error", None, f"github_client_error:{type(exc).__name__}"

        if not isinstance(result, github_client.Result):
            return "error", None, "github_invalid_result"
        if result.error or result.status not in {200, 304}:
            if _is_feature_disabled(tool, result.status, result.error, result.value):
                return "not_enabled", None, None
            return "error", None, _error_code(result)
        if not isinstance(result.value, list) or any(not isinstance(item, dict) for item in result.value):
            return "error", None, "github_invalid_payload"
        collected.extend(result.value)
        headers = {k.lower(): v for k, v in (result.headers or {}).items()}
        next_url = github_client.next_link(headers)
        if not next_url:
            return "ok", collected, None
        split = _split_next_link(next_url)
        if split is None:
            return "error", None, "github_invalid_next_link"
        next_path, next_query = split
        if next_path != expected_path and not _repo_path_matches(next_path, slugs, expected_tool_suffix):
            numeric_match = _NUMERIC_REPO_PATH_RE.fullmatch(next_path)
            if not numeric_match or numeric_match.group(2) != expected_tool_suffix:
                return "error", None, "github_invalid_next_link"
            if not repo_id_loaded:
                known_repo_id = _load_repo_numeric_id(client, active.active_github, timeout)
                repo_id_loaded = True
            if known_repo_id is None or numeric_match.group(1) != known_repo_id:
                return "error", None, "github_invalid_next_link"
        if tool == "secret_scanning":
            query = parse_qs(next_query, keep_blank_values=True)
            if query.get("hide_secret") != ["true"]:
                return "error", None, "github_invalid_next_link"
        endpoint = f"{next_path}?{next_query}" if next_query else next_path
    return "error", None, "github_pagination_limit"


def _summarize_alerts(tool: str, alerts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    counts = {severity: 0 for severity in SEVERITIES}
    for alert in alerts:
        counts[_normalize_severity(tool, alert)] += 1
    return {
        "status": "ok",
        "total": len(alerts),
        "by_severity": counts,
    }


def _fleet_record(
    state: str,
    *,
    reason: str | None = None,
    callers: Sequence[Mapping[str, str]] | None = None,
    rejected_pins: Sequence[Mapping[str, str]] | None = None,
    runs: Sequence[Mapping[str, Any]] | None = None,
    findings: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "state": state,
        "reason": reason,
        "callers": [dict(item) for item in callers or ()],
        "rejected_pins": [dict(item) for item in rejected_pins or ()],
        "runs": [dict(item) for item in runs or ()],
        "findings": [dict(item) for item in findings or ()],
    }


def _github_get(client: Any, endpoint: str, timeout: float) -> github_client.Result:
    try:
        result = client.request("GET", endpoint, timeout=timeout, fresh=True)
    except github_client.GitHubRateLimited as exc:
        return github_client.Result(status=429, error="github_rate_limited", reason=exc.reason)
    except Exception as exc:
        return github_client.Result(status=0, error=f"github_client_error:{type(exc).__name__}")
    if not isinstance(result, github_client.Result):
        return github_client.Result(status=0, error="github_invalid_result")
    return result


def _split_slug(slug: Any) -> tuple[str, str] | None:
    if not isinstance(slug, str) or not slug.isascii():
        return None
    parts = slug.split("/")
    if len(parts) != 2 or not all(_SLUG_SEGMENT_RE.fullmatch(part) and part not in {".", ".."} for part in parts):
        return None
    return parts[0], parts[1]


def _repo_slugs(repo: FleetRepo) -> tuple[str, ...] | None:
    """Validated baked slugs of the selected ``FleetRepo``, or None if any slug is invalid."""
    slugs = repo.slugs
    if not slugs or any(_split_slug(slug) is None for slug in slugs):
        return None
    return slugs


def _slug_matches(candidate: Any, allowed_slugs: Sequence[str]) -> bool:
    """Whether *candidate* is a validated ASCII ``owner/name`` matching one of *allowed_slugs* case-insensitively."""
    parts = _split_slug(candidate)
    if parts is None:
        return False
    folded = f"{parts[0]}/{parts[1]}".casefold()
    for slug in allowed_slugs:
        allowed_parts = _split_slug(slug)
        if allowed_parts is not None and f"{allowed_parts[0]}/{allowed_parts[1]}".casefold() == folded:
            return True
    return False


def _repo_path_matches(path: str, allowed_slugs: Sequence[str], suffix: str) -> bool:
    """Whether *path* is ``repos/<owner>/<name>/<suffix>`` for one of *allowed_slugs* (ASCII case-insensitive slug, exact suffix)."""
    if not path.startswith("repos/"):
        return False
    rest = path.removeprefix("repos/")
    expected_suffix = f"/{suffix}"
    if len(rest) <= len(expected_suffix) or not rest.endswith(expected_suffix):
        return False
    slug = rest[: len(rest) - len(expected_suffix)]
    return _slug_matches(slug, allowed_slugs)


def _run_html_url_matches(html_url: Any, allowed_slugs: Sequence[str], run_id: int) -> bool:
    """Whether *html_url* is ``https://github.com/<owner>/<name>/actions/runs/<run_id>`` for one of *allowed_slugs*."""
    prefix = "https://github.com/"
    suffix = f"/actions/runs/{run_id}"
    if (
        not isinstance(html_url, str)
        or len(html_url) <= len(prefix) + len(suffix)
        or not html_url.startswith(prefix)
        or not html_url.endswith(suffix)
    ):
        return False
    slug = html_url[len(prefix) : len(html_url) - len(suffix)]
    return _slug_matches(slug, allowed_slugs)


def _fleet_security_host(
    repos: Mapping[str, FleetRepo] | None, *, registry_path: Path | None = None,
) -> ActiveFleetRepo | None:
    try:
        active = resolve_active_fleet_repo("machinery", repos=repos, registry_path=registry_path)
    except FleetRepoError:
        return None
    if _repo_slugs(active.repo) is None:
        return None
    return active


def _repo_numeric_id(document: Mapping[str, Any]) -> str | None:
    repo_id = document.get("id")
    if type(repo_id) is not int or repo_id <= 0:
        return None
    return str(repo_id)


def _load_repo_numeric_id(client: Any, github: str, timeout: float) -> str | None:
    slug = _split_slug(github)
    if slug is None:
        return None
    owner, name = slug
    described = _github_get(client, _repo_api(owner, name, "").rstrip("/"), timeout)
    if described.error or described.status not in {200, 304} or not isinstance(described.value, Mapping):
        return None
    return _repo_numeric_id(described.value)


def _safe_branch(value: Any) -> str | None:
    if not isinstance(value, str) or not _BRANCH_RE.fullmatch(value):
        return None
    if value.startswith("/") or value.endswith("/") or "//" in value or ".." in value.split("/"):
        return None
    return value


def _repo_api(owner: str, name: str, suffix: str) -> str:
    return f"repos/{quote(owner, safe='')}/{quote(name, safe='')}/{suffix}"


def _split_next_link(next_url: str) -> tuple[str, str] | None:
    """Return ``(path, query)`` for a GitHub API link, or None when it must not be followed."""
    if not isinstance(next_url, str) or not next_url or any(ch in next_url for ch in "\\\n\r\t "):
        return None
    try:
        parsed = urlsplit(next_url)
    except ValueError:
        return None
    if parsed.fragment or parsed.scheme != "https" or parsed.netloc != "api.github.com":
        return None
    path = parsed.path.lstrip("/")
    if path.startswith("api/v3/"):
        path = path.removeprefix("api/v3/")
    if not path or ".." in path.split("/"):
        return None
    return path, parsed.query


def _accept_next_link(
    owner: str,
    name: str,
    next_url: str,
    expected_path: str,
    required_repo_id: str | None,
    *,
    allowed_slugs: Sequence[str] | None = None,
) -> str | None:
    """Return the next endpoint, or None when the link is not this repository's page."""
    split = _split_next_link(next_url)
    if split is None:
        return None
    path, query = split
    prefix = _repo_api(owner, name, "")
    if not expected_path.startswith(prefix):
        return None
    suffix = expected_path.removeprefix(prefix)
    slugs = tuple(allowed_slugs) if allowed_slugs is not None else (f"{owner}/{name}",)
    numeric = _NUMERIC_REPO_PATH_RE.fullmatch(path)
    if numeric:
        if numeric.group(2) != suffix or required_repo_id is None or numeric.group(1) != required_repo_id:
            return None
    elif not _repo_path_matches(path, slugs, suffix):
        # The next page may name either baked slug of the selected repository row.
        return None
    return f"{path}?{query}" if query else path


def _collect_pages(
    client: Any,
    endpoint: str,
    *,
    timeout: float,
    owner: str,
    name: str,
    expected_path: str,
    required_repo_id: str | None,
    allowed_slugs: Sequence[str] | None = None,
) -> tuple[list[github_client.Result], str | None]:
    pages: list[github_client.Result] = []
    seen: set[str] = set()
    current: str | None = endpoint
    for _ in range(_MAX_PAGES):
        if current is None or current in seen:
            return [], "github_pagination_loop"
        seen.add(current)
        result = _github_get(client, current, timeout)
        if result.error or result.status not in {200, 304}:
            return [], _error_code(result)
        pages.append(result)
        headers = {key.lower(): value for key, value in (result.headers or {}).items()}
        next_url = github_client.next_link(headers)
        if not next_url:
            return pages, None
        current = _accept_next_link(
            owner,
            name,
            next_url,
            expected_path,
            required_repo_id,
            allowed_slugs=allowed_slugs,
        )
        if current is None:
            return [], "github_invalid_next_link"
    return [], "github_pagination_limit"


def _oss_severity(raw: str) -> str:
    lowered = raw.strip().lower()
    if lowered in {"info", "style"}:
        return "low"
    return _SEVERITY_MAP.get(lowered, "unknown")


class _UnreadableAnnotation(Exception):
    """An annotation looked like a finding but its location could not be read."""


# Failure annotations that are not findings: the runner's line for a failed step, the gate's
# line for a scanner job that failed, and the TruffleHog count header. They are skipped only
# because _read_caller_evidence checks every job conclusion against its findings and the
# gate's failure lines against the failed scanner jobs.
_GATE_FAILURE_LINE_RE = re.compile(r"Job [A-Za-z0-9_-]+ finished with result failure, expected success")
_CONTEXT_ANNOTATION_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"Process completed with exit code [0-9]{1,3}\."),
    _GATE_FAILURE_LINE_RE,
    re.compile(r"TruffleHog reported [0-9]+ finding\(s\)\. Secret values are redacted from this log\."),
)
_AGGREGATE_FINDING_RE = re.compile(
    r"fleet-security-finding/v1 (zizmor|trufflehog|trivy-fs|trivy-iac|trivy-image)"
    r" (critical|high|medium|low|unknown) ([1-9][0-9]{0,8})"
)
_AGGREGATE_JOB_NAMES = {
    "zizmor": "zizmor",
    "trufflehog": "Secret scan (TruffleHog)",
    "trivy-fs": "Trivy dependencies and licences",
    "trivy-iac": "Trivy IaC and misconfiguration",
    "trivy-image": "Trivy container image",
}


def _is_context_annotation(message: Any) -> bool:
    return isinstance(message, str) and any(pattern.fullmatch(message) for pattern in _CONTEXT_ANNOTATION_RES)


def _split_licence_target(body: str) -> tuple[str, bool]:
    """Return the target and whether it is unambiguous.

    A package and a path can both contain `` in ``. One separator is the
    workflow's package/target split. More than one is shown in full and is
    not an owned path.
    """
    package, separator, target = body.partition(" in ")
    if not separator or not package or not target:
        raise _UnreadableAnnotation
    return target, " in " not in target


def _line_number(raw: str) -> int | None:
    """Return a 1-based line, or None for ``0``.

    The workflow writes ``0`` when the scanner gave no line (``int_or_zero``),
    so ``0`` is a finding without a line, not an unreadable one.
    """
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 9:
        raise _UnreadableAnnotation
    number = int(raw)
    return number if number >= 1 else None


def _finding(
    *,
    scanner: str,
    rule: str,
    severity: str,
    raw_path: str,
    line: int | None,
    message: str,
    repository_file: bool,
) -> dict[str, Any]:
    safe_path = _safe_owned_path(raw_path) if repository_file else None
    location = _sanitize_text(raw_path) or "unknown"
    if line is not None:
        location = f"{location}:{line}"
    return {
        "scanner": scanner,
        "rule": _sanitize_text(rule) or "unknown",
        "severity": severity if severity in SEVERITIES else "unknown",
        "path": safe_path,
        "line": line,
        "location": location,
        "message": _sanitize_text(message),
    }


def _parse_oss_finding(message: Any) -> dict[str, Any] | None:
    """Parse one fleet-security finding annotation, including a public aggregate."""
    if not isinstance(message, str) or not message.strip():
        return None
    if any(unicodedata.category(ch) in {"Cc", "Cf", "Zl", "Zp"} for ch in message):
        return None
    text = message.strip()
    matched = _AGGREGATE_FINDING_RE.fullmatch(text)
    if matched:
        scanner, severity, count = matched.groups()
        return {
            **_finding(
                scanner=scanner,
                rule="aggregate",
                severity=severity,
                raw_path="withheld",
                line=None,
                message=text,
                repository_file=False,
            ),
            "finding_count": int(count),
        }
    matched = re.fullmatch(r"actionlint \[([^\]]+)\] at (.+):([^:\s]+):([^:\s]+)", text)
    if matched:
        _line_number(matched.group(4))
        return _finding(
            scanner="actionlint",
            rule=matched.group(1),
            severity="unknown",
            raw_path=matched.group(2),
            line=_line_number(matched.group(3)),
            message=text,
            repository_file=True,
        )
    matched = re.fullmatch(r"ShellCheck (SC\S+) \(([^)]+)\) at (.+):([^:\s]+):([^:\s]+)", text)
    if matched:
        _line_number(matched.group(5))
        return _finding(
            scanner="shellcheck",
            rule=matched.group(1),
            severity=_oss_severity(matched.group(2)),
            raw_path=matched.group(3),
            line=_line_number(matched.group(4)),
            message=text,
            repository_file=True,
        )
    matched = re.fullmatch(r"zizmor (\S+) severity=(\S+) confidence=\S+ at (.+)", text)
    if matched:
        return _finding(
            scanner="zizmor",
            rule=matched.group(1),
            severity=_oss_severity(matched.group(2)),
            raw_path=matched.group(3),
            line=None,
            message=text,
            repository_file=True,
        )
    matched = re.fullmatch(r"TruffleHog (\S+) verified=(\S+) (.+):([^:\s]+) commit=\S+", text)
    if matched:
        verified = matched.group(2).strip().lower()
        severity = "critical" if verified == "true" else "high" if verified == "false" else "unknown"
        line_raw = matched.group(4)
        return _finding(
            scanner="trufflehog",
            rule=matched.group(1),
            severity=severity,
            raw_path=matched.group(3),
            line=None if line_raw == "?" else _line_number(line_raw),
            message=text,
            repository_file=True,
        )
    matched = re.fullmatch(
        r"Trivy vuln (\S+) \(([^)]+)\) (\S+) (\S*) \(fixed: [^)]*\) in (.+)",
        text,
    )
    if matched:
        return _finding(
            scanner="trivy-fs",
            rule=matched.group(1),
            severity=_oss_severity(matched.group(2)),
            raw_path=matched.group(5),
            line=None,
            message=text,
            repository_file=True,
        )
    matched = re.fullmatch(r"Trivy licence (.+?) \(([^/\s]+)/([^)]+)\) (.+)", text)
    if matched:
        target, own_path = _split_licence_target(matched.group(4))
        return _finding(
            scanner="trivy-fs",
            rule=matched.group(1),
            severity=_oss_severity(matched.group(3)),
            raw_path=target,
            line=None,
            message=text,
            repository_file=own_path,
        )
    matched = re.fullmatch(r"Trivy misconfig (\S+) \(([^)]+)\) in (.+)", text)
    if matched:
        return _finding(
            scanner="trivy-fs",
            rule=matched.group(1),
            severity=_oss_severity(matched.group(2)),
            raw_path=matched.group(3),
            line=None,
            message=text,
            repository_file=True,
        )
    matched = re.fullmatch(r"Trivy IaC (\S+) \(([^)]+)\) at (.+):([^:\s]+)", text)
    if matched:
        return _finding(
            scanner="trivy-iac",
            rule=matched.group(1),
            severity=_oss_severity(matched.group(2)),
            raw_path=matched.group(3),
            line=_line_number(matched.group(4)),
            message=text,
            repository_file=True,
        )
    matched = re.fullmatch(
        r"Trivy image vuln (\S+) \(([^)]+)\) (\S+) (\S*) \(fixed: [^)]*\) in (.+)",
        text,
    )
    if matched:
        return _finding(
            scanner="trivy-image",
            rule=matched.group(1),
            severity=_oss_severity(matched.group(2)),
            raw_path=matched.group(5),
            line=None,
            message=text,
            repository_file=False,
        )
    matched = re.fullmatch(r"Trivy image licence (.+?) \(([^/\s]+)/([^)]+)\) (.+)", text)
    if matched:
        target, _own_path = _split_licence_target(matched.group(4))
        return _finding(
            scanner="trivy-image",
            rule=matched.group(1),
            severity=_oss_severity(matched.group(3)),
            raw_path=target,
            line=None,
            message=text,
            repository_file=False,
        )
    return None


def _fleet_job_caller(name: str) -> tuple[str | None, str] | None:
    """Return ``(caller, job)`` for a fleet-security job name, or None for any other job.

    GitHub names a reusable workflow's job ``<caller> / <job>``, so one run that calls
    fleet-security twice holds two sets of jobs. A bare job name has no caller (None),
    which keeps it apart from an empty ``<caller>``.
    """
    for job_name in _FLEET_JOB_NAMES:
        if name == job_name:
            return None, job_name
        suffix = f" / {job_name}"
        if name.endswith(suffix):
            return name[: -len(suffix)], job_name
    return None


_COMPLETED_READS_NAME = "completed-security-reads.json"
_COMPLETED_READS_VERSION = 2
_COMPLETED_READS_MAX_BYTES = 2_000_000
_READ_KEY_SEP = "\x1f"


class CompletedReadCache:
    """Completed workflow bodies and check-run annotations reused across scans.

    A workflow body is keyed by the blob SHA from the fresh directory listing.
    Annotations are keyed by repository, workflow path, run id, run attempt
    and check id, and only when the stored job conclusion still matches. A new
    run id drops the previous run's rows for that workflow. A missing SHA,
    a missing run id, a missing attempt, an error, or an unfinished conclusion is a miss and is
    not stored. Open alert lists are never stored here. A corrupt or unreadable
    file is a miss; it does not fail the scan.
    """

    def __init__(self, path: Path | None) -> None:
        self._path: Path | None = path
        self._workflows: dict[str, str] = {}
        self._annotations: dict[str, dict[str, Any]] = {}
        self._dirty = False
        self._load()

    @classmethod
    def for_client(cls, client: Any) -> CompletedReadCache:
        cache_dir = getattr(client, "cache_dir", None)
        path: Path | None = None
        if isinstance(cache_dir, Path):
            try:
                candidate = cache_dir / _COMPLETED_READS_NAME
                # The client may create its cache directory on the first request,
                # after this object is built. Remember the path and create the
                # directory on save. A symlink is never followed.
                if not (
                    cache_dir.is_symlink()
                    or candidate.is_symlink()
                    or (cache_dir.exists() and not cache_dir.is_dir())
                ):
                    path = candidate
            except OSError:
                path = None
        return cls(path)

    def workflow_text(self, owner: str, name: str, workflow_path: str, sha: str) -> str | None:
        if not isinstance(sha, str) or _FULL_SHA_RE.fullmatch(sha) is None:
            return None
        text = self._workflows.get(_READ_KEY_SEP.join((owner, name, workflow_path, sha)))
        if not isinstance(text, str) or len(text.encode("utf-8")) > _MAX_WORKFLOW_BYTES:
            return None
        return text

    def store_workflow(self, owner: str, name: str, workflow_path: str, sha: str, text: str) -> None:
        if _FULL_SHA_RE.fullmatch(sha) is None or len(text.encode("utf-8")) > _MAX_WORKFLOW_BYTES:
            return
        prefix = _READ_KEY_SEP.join((owner, name, workflow_path, ""))
        key = prefix + sha
        for old in [item for item in self._workflows if item.startswith(prefix) and item != key]:
            del self._workflows[old]
            self._dirty = True
        if self._workflows.get(key) == text:
            return
        self._workflows[key] = text
        self._dirty = True

    def annotation_pages(
        self,
        owner: str,
        name: str,
        workflow_path: str,
        run_id: int,
        attempt: int,
        check_id: int,
        conclusion: str,
    ) -> list[list[Any]] | None:
        if (
            type(run_id) is not int
            or run_id <= 0
            or type(attempt) is not int
            or attempt <= 0
            or type(check_id) is not int
            or check_id <= 0
        ):
            return None
        if conclusion not in {"success", "failure"}:
            return None
        row = self._annotations.get(
            _READ_KEY_SEP.join((owner, name, workflow_path, str(run_id), str(attempt), str(check_id)))
        )
        if not isinstance(row, dict) or row.get("conclusion") != conclusion:
            return None
        pages = row.get("pages")
        if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
            return None
        try:
            copied = json_depth.loads(json.dumps(pages), max_depth=512)
        except (TypeError, ValueError, RecursionError):
            return None
        if not isinstance(copied, list) or not all(isinstance(page, list) for page in copied):
            return None
        return copied

    def store_annotations(
        self,
        owner: str,
        name: str,
        workflow_path: str,
        run_id: int,
        attempt: int,
        check_id: int,
        conclusion: str,
        pages: Sequence[Sequence[Any]],
    ) -> None:
        if (
            type(run_id) is not int
            or run_id <= 0
            or type(attempt) is not int
            or attempt <= 0
            or type(check_id) is not int
            or check_id <= 0
        ):
            return
        if conclusion not in {"success", "failure"}:
            return
        values = [list(page) for page in pages]
        if not all(all(isinstance(row, Mapping) for row in page) for page in values):
            return
        try:
            copied = json_depth.loads(json.dumps(values), max_depth=512)
        except (TypeError, ValueError, RecursionError):
            return
        prefix = _READ_KEY_SEP.join((owner, name, workflow_path, ""))
        generation = _READ_KEY_SEP.join((owner, name, workflow_path, str(run_id), str(attempt), ""))
        key = generation + str(check_id)
        # A new workflow run starts again at attempt 1, so the run id is part
        # of the generation. Older generations for this workflow are never
        # looked up again, and keeping them hits the size cap.
        for old in [
            item for item in self._annotations if item.startswith(prefix) and not item.startswith(generation)
        ]:
            del self._annotations[old]
            self._dirty = True
        row = {"conclusion": conclusion, "pages": copied}
        if self._annotations.get(key) == row:
            return
        self._annotations[key] = row
        self._dirty = True

    def save(self) -> None:
        if not self._dirty or self._path is None:
            return
        try:
            directory = self._path.parent
            if directory.is_symlink() or self._path.is_symlink():
                return
            if not directory.exists():
                directory.mkdir(mode=0o700)
            if not directory.is_dir():
                return
            payload = json.dumps(
                {"version": _COMPLETED_READS_VERSION, "workflows": self._workflows, "annotations": self._annotations},
                separators=(",", ":"),
            ).encode("utf-8")
            if len(payload) > _COMPLETED_READS_MAX_BYTES:
                return
            fd, tmp_name = tempfile.mkstemp(prefix=".completed-reads-", dir=directory)
            tmp_path = Path(tmp_name)
            written = False
            try:
                os.fchmod(fd, 0o600)
                os.write(fd, payload)
                os.close(fd)
                fd = -1
                if self._path.is_symlink():
                    return
                os.replace(tmp_path, self._path)
                written = True
            finally:
                if fd >= 0:
                    os.close(fd)
                if not written:
                    tmp_path.unlink(missing_ok=True)
            self._dirty = False
        except OSError:
            return

    def _load(self) -> None:
        if self._path is None:
            return
        try:
            if self._path.is_symlink() or not self._path.is_file():
                return
            fd = os.open(self._path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError:
            return
        try:
            with os.fdopen(fd, "r", encoding="utf-8") as handle:
                raw = handle.read(_COMPLETED_READS_MAX_BYTES + 1)
        except OSError:
            return
        if len(raw.encode("utf-8")) > _COMPLETED_READS_MAX_BYTES:
            return
        try:
            payload = json_depth.loads(raw, max_depth=512)
        except (json.JSONDecodeError, RecursionError):
            return
        if not isinstance(payload, dict) or payload.get("version") != _COMPLETED_READS_VERSION:
            return
        workflows = payload.get("workflows")
        annotations = payload.get("annotations")
        if not isinstance(workflows, dict) or not isinstance(annotations, dict):
            return
        for key, text in workflows.items():
            if isinstance(key, str) and isinstance(text, str) and len(text.encode("utf-8")) <= _MAX_WORKFLOW_BYTES:
                self._workflows[key] = text
        for key, row in annotations.items():
            if not isinstance(key, str) or not isinstance(row, dict):
                continue
            conclusion = row.get("conclusion")
            pages = row.get("pages")
            if conclusion not in {"success", "failure"} or not isinstance(pages, list):
                continue
            if not all(isinstance(page, list) and all(isinstance(item, dict) for item in page) for page in pages):
                continue
            self._annotations[key] = {"conclusion": conclusion, "pages": pages}


def _decode_workflow(document: Mapping[str, Any]) -> tuple[str | None, str | None]:
    if document.get("type") != "file" or document.get("encoding") != "base64":
        return None, "workflow_file_unreadable"
    size = document.get("size")
    if type(size) is not int or size < 0:
        return None, "workflow_file_unreadable"
    if size > _MAX_WORKFLOW_BYTES:
        return None, "pagination_limit"
    content = document.get("content")
    if not isinstance(content, str) or len(content) > _MAX_WORKFLOW_BYTES * 2:
        return None, "workflow_file_unreadable"
    try:
        raw = base64.b64decode("".join(content.split()), validate=True)
    except (ValueError, TypeError):
        return None, "workflow_file_unreadable"
    if len(raw) != size:
        return None, "workflow_file_unreadable"
    if len(raw) > _MAX_WORKFLOW_BYTES:
        return None, "pagination_limit"
    try:
        return raw.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, "workflow_file_unreadable"


def _read_workflow_callers(
    client: Any,
    owner: str,
    name: str,
    branch: str,
    timeout: float,
    fleet_workflow: str,
    *,
    allow_same_commit: bool,
    reads: CompletedReadCache,
) -> tuple[list[dict[str, str]], list[dict[str, str]], str | None]:
    """Return ``(callers, rejected_pins, error)``. A 404 directory is an empty caller list."""
    endpoint = _repo_api(owner, name, f"contents/.github/workflows?ref={quote(branch, safe='')}")
    listed = _github_get(client, endpoint, timeout)
    # A 404 from the contents API carries github_http_error. The repository was already
    # readable, so a missing workflows directory is missing enrollment, not an API failure.
    if listed.status == 404 and listed.error != "github_rate_limited":
        return [], [], None
    if listed.error or listed.status not in {200, 304} or not isinstance(listed.value, list):
        reason = _error_code(listed) if listed.error or listed.status not in {200, 304} else "github_invalid_payload"
        return [], [], reason
    files: list[str] = []
    blob_shas: dict[str, str] = {}
    seen: set[str] = set()
    for item in listed.value:
        if not isinstance(item, Mapping):
            return [], [], "github_invalid_payload"
        filename = item.get("name")
        path = item.get("path")
        kind = item.get("type")
        if not isinstance(filename, str) or not isinstance(path, str) or not isinstance(kind, str):
            return [], [], "github_invalid_payload"
        if not _YAML_NAME_RE.search(filename):
            continue
        expected = f".github/workflows/{filename}"
        if filename in seen or not _WORKFLOW_NAME_RE.fullmatch(filename) or kind != "file" or path != expected:
            return [], [], "workflow_file_unreadable"
        seen.add(filename)
        files.append(filename)
        blob_sha = item.get("sha")
        if isinstance(blob_sha, str) and _FULL_SHA_RE.fullmatch(blob_sha):
            blob_shas[filename] = blob_sha
    if len(files) > _MAX_WORKFLOW_FILES:
        return [], [], "pagination_limit"

    callers: list[dict[str, str]] = []
    rejected: list[dict[str, str]] = []
    total_decoded = 0
    for filename in files:
        workflow_path = f".github/workflows/{filename}"
        listed_sha = blob_shas.get(filename)
        text = reads.workflow_text(owner, name, workflow_path, listed_sha) if listed_sha else None
        store_sha: str | None = None
        if text is None:
            file_endpoint = _repo_api(
                owner,
                name,
                f"contents/.github/workflows/{quote(filename, safe='')}?ref={quote(branch, safe='')}",
            )
            document = _github_get(client, file_endpoint, timeout)
            if document.error or document.status not in {200, 304} or not isinstance(document.value, Mapping):
                return [], [], "workflow_file_unreadable"
            text, decode_error = _decode_workflow(document.value)
            if text is None:
                return [], [], decode_error or "workflow_file_unreadable"
            file_sha = document.value.get("sha")
            if listed_sha and isinstance(file_sha, str) and file_sha == listed_sha:
                store_sha = listed_sha
        total_decoded += len(text.encode("utf-8"))
        if total_decoded > _MAX_WORKFLOW_BYTES:
            return [], [], "pagination_limit"
        file_callers, file_rejected, pin_error = _pins_in_workflow(
            text, workflow_path, fleet_workflow, allow_same_commit=allow_same_commit,
        )
        if pin_error:
            return [], [], pin_error
        if store_sha is not None:
            reads.store_workflow(owner, name, workflow_path, store_sha, text)
        for row in file_callers:
            if row not in callers:
                callers.append(row)
        for row in file_rejected:
            if row not in rejected:
                rejected.append(row)
    return callers, rejected, None


def _pins_in_workflow(
    text: str, workflow_path: str, fleet_workflow: str, *, allow_same_commit: bool,
) -> tuple[list[dict[str, str]], list[dict[str, str]], str | None]:
    """Read job-level ``uses`` values. A line inside a script is not a caller."""
    try:
        document = yaml.safe_load(text)
    except Exception:
        return [], [], "workflow_file_unreadable"
    if document is None:
        return [], [], None
    if not isinstance(document, Mapping):
        return [], [], "workflow_file_unreadable"
    jobs = document.get("jobs")
    if jobs is None:
        return [], [], None
    if not isinstance(jobs, Mapping):
        return [], [], "workflow_file_unreadable"
    callers: list[dict[str, str]] = []
    rejected: list[dict[str, str]] = []
    for job in jobs.values():
        if not isinstance(job, Mapping):
            return [], [], "workflow_file_unreadable"
        uses = job.get("uses")
        if uses is None:
            continue
        if not isinstance(uses, str):
            return [], [], "workflow_file_unreadable"
        if uses == f"./{_FLEET_SECURITY_WORKFLOW_PATH}":
            if allow_same_commit:
                callers.append({"path": workflow_path, "pin": "same_commit"})
            else:
                rejected.append({"path": workflow_path, "ref": uses, "reason": "local_workflow_copy"})
            continue
        target, separator, ref = uses.partition("@")
        if not separator or target != fleet_workflow:
            continue
        if _FULL_SHA_RE.fullmatch(ref):
            callers.append({"path": workflow_path, "pin": ref})
        else:
            shown = ref if _REF_RE.fullmatch(ref) else "unparsed-ref"
            rejected.append({"path": workflow_path, "ref": shown})
    return callers, rejected, None


def _workflow_run_path_matches(path: Any, filename: str) -> bool:
    expected = f".github/workflows/{filename}"
    if not isinstance(path, str):
        return False
    if path == expected:
        return True
    prefix = expected + "@"
    if not path.startswith(prefix):
        return False
    return _REF_RE.fullmatch(path[len(prefix) :]) is not None


def _run_record(
    owner: str,
    name: str,
    filename: str,
    run: Mapping[str, Any],
    branch: str,
    *,
    allowed_slugs: Sequence[str] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    run_id = run.get("id")
    if type(run_id) is not int or run_id <= 0:
        return None, "github_invalid_payload"
    if not _workflow_run_path_matches(run.get("path"), filename) or run.get("head_branch") != branch:
        return None, "github_invalid_payload"
    if run.get("status") != "completed":
        return None, "github_invalid_payload"
    event = run.get("event")
    head_repository = run.get("head_repository")
    full_name = head_repository.get("full_name") if isinstance(head_repository, Mapping) else None
    if not isinstance(event, str) or not isinstance(full_name, str):
        return None, "github_invalid_payload"
    slugs = tuple(allowed_slugs) if allowed_slugs is not None else (f"{owner}/{name}",)
    if event not in _ALLOWED_RUN_EVENTS or not _slug_matches(full_name, slugs):
        return None, "run_not_on_default_branch"
    head_sha = run.get("head_sha")
    safe_sha = head_sha if isinstance(head_sha, str) and _FULL_SHA_RE.fullmatch(head_sha) else None
    html_url = run.get("html_url")
    return {
        "path": f".github/workflows/{filename}",
        "run_id": run_id,
        "head_sha": safe_sha,
        "conclusion": _sanitize_text(run.get("conclusion")) or None,
        "html_url": html_url if _run_html_url_matches(html_url, slugs, run_id) else None,
    }, None


def _annotation_endpoint(
    owner: str,
    name: str,
    check_run_url: Any,
    *,
    allowed_slugs: Sequence[str] | None = None,
) -> str | None:
    if not isinstance(check_run_url, str):
        return None
    slugs = tuple(allowed_slugs) if allowed_slugs is not None else (f"{owner}/{name}",)
    matched = _CHECK_RUN_URL_RE.fullmatch(check_run_url)
    if not matched or not _slug_matches(f"{matched.group(1)}/{matched.group(2)}", slugs):
        return None
    return _repo_api(owner, name, f"check-runs/{matched.group(3)}/annotations?per_page=100")


def _check_run_id(check_run_url: Any) -> int | None:
    if not isinstance(check_run_url, str):
        return None
    matched = _CHECK_RUN_URL_RE.fullmatch(check_run_url)
    if not matched or not matched.group(3).isdigit():
        return None
    value = int(matched.group(3))
    return value if value > 0 else None


def _read_caller_evidence(
    client: Any,
    owner: str,
    name: str,
    branch: str,
    caller: Mapping[str, str],
    timeout: float,
    required_repo_id: str | None,
    *,
    allowed_slugs: Sequence[str] | None = None,
    reads: CompletedReadCache,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], str | None]:
    filename = caller["path"].rsplit("/", 1)[-1]
    runs_endpoint = _repo_api(
        owner,
        name,
        "actions/workflows/"
        f"{quote(filename, safe='')}/runs?branch={quote(branch, safe='')}&status=completed&per_page=1",
    )
    runs_result = _github_get(client, runs_endpoint, timeout)
    if runs_result.error or runs_result.status not in {200, 304} or not isinstance(runs_result.value, Mapping):
        reason = _error_code(runs_result) if runs_result.error or runs_result.status not in {200, 304} else "github_invalid_payload"
        return None, [], reason
    total = runs_result.value.get("total_count")
    workflow_runs = runs_result.value.get("workflow_runs")
    if type(total) is not int or total < 0 or not isinstance(workflow_runs, list):
        return None, [], "github_invalid_payload"
    if total == 0:
        if workflow_runs:
            return None, [], "github_invalid_payload"
        return None, [], "no_completed_run"
    if not workflow_runs or not isinstance(workflow_runs[0], Mapping):
        return None, [], "github_invalid_payload"
    raw_attempt = workflow_runs[0].get("run_attempt")
    run_attempt = raw_attempt if type(raw_attempt) is int and raw_attempt > 0 else None
    record, run_error = _run_record(owner, name, filename, workflow_runs[0], branch, allowed_slugs=allowed_slugs)
    if run_error or record is None:
        return None, [], run_error or "github_invalid_payload"
    run_id = record["run_id"]
    jobs_path = _repo_api(owner, name, f"actions/runs/{run_id}/jobs")
    pages, page_error = _collect_pages(
        client,
        f"{jobs_path}?per_page=100",
        timeout=timeout,
        owner=owner,
        name=name,
        expected_path=jobs_path,
        required_repo_id=required_repo_id,
        allowed_slugs=allowed_slugs,
    )
    if page_error:
        return None, [], page_error
    jobs: list[Mapping[str, Any]] = []
    declared_total: int | None = None
    for page in pages:
        body = page.value
        if not isinstance(body, Mapping) or not isinstance(body.get("jobs"), list):
            return None, [], "github_invalid_payload"
        page_total = body.get("total_count")
        if type(page_total) is not int or page_total < 0:
            return None, [], "github_invalid_payload"
        if declared_total is None:
            declared_total = page_total
        elif declared_total != page_total:
            return None, [], "github_invalid_payload"
        for job in body["jobs"]:
            if not isinstance(job, Mapping):
                return None, [], "github_invalid_payload"
            jobs.append(job)
    if declared_total is None or len(jobs) != declared_total:
        return None, [], "github_invalid_payload"
    seen_job_ids: set[int] = set()
    for job in jobs:
        job_id = job.get("id")
        if type(job_id) is not int or job_id in seen_job_ids:
            return None, [], "github_invalid_payload"
        seen_job_ids.add(job_id)
    # A workflow file that calls fleet-security more than once runs one set of fleet jobs per
    # caller job. Each set is checked as its own run: one gate, its own scanner jobs, its own
    # failure lines. Every set must pass, so one unreadable set refuses the whole repository.
    groups: dict[str | None, list[tuple[str, Mapping[str, Any]]]] = {}
    for job in jobs:
        job_name = job.get("name")
        matched = _fleet_job_caller(job_name) if isinstance(job_name, str) else None
        if matched is not None:
            groups.setdefault(matched[0], []).append((matched[1], job))
    # Job names alone cannot tell a mangled gate name from another workflow's job that shares a
    # scanner's name, so every set needs its own gate or the run is refused.
    gate_conclusions: dict[str | None, str] = {}
    gate_job_ids: dict[str | None, int] = {}
    for caller_name, group in groups.items():
        gates = [job for job_name, job in group if job_name == _FLEET_GATE_JOB]
        if len(gates) != 1:
            return record, [], "no_fleet_security_jobs"
        conclusion = gates[0].get("conclusion")
        if not isinstance(conclusion, str):
            return None, [], "github_invalid_payload"
        gate_conclusions[caller_name] = conclusion
        # Job ids were checked above to be distinct integers, so each caller has its own id.
        gate_job_ids[caller_name] = gates[0]["id"]
    if not gate_conclusions:
        return record, [], "no_fleet_security_jobs"
    # Each finding names its caller by its gate job id, which no name can imitate, and by its
    # sanitized name. Two callers whose names read the same once sanitized, in the record or in
    # a Markdown cell, are refused all the same, and so is a caller whose name is empty once
    # sanitized: it reads as a bare job name.
    caller_labels = {caller_name: _sanitize_text(caller_name) for caller_name in gate_conclusions}
    if any(caller_name is not None and not label for caller_name, label in caller_labels.items()) or len(
        {_caller_cell(label) for label in caller_labels.values()}
    ) != len(caller_labels):
        return record, [], "caller_names_ambiguous"
    # The run's gate result is success only when every caller's gate succeeded. Otherwise it is
    # the first, in sorted order, of the conclusions that refuse the run, else failure.
    refusing = sorted(value for value in gate_conclusions.values() if value not in {"success", "failure"})
    run_gate = refusing[0] if refusing else "failure" if "failure" in gate_conclusions.values() else "success"
    record = {**record, "gate_conclusion": run_gate}
    # A cancelled, timed-out or skipped gate never checked the scanner jobs.
    if refusing:
        return record, [], "run_not_success"
    findings: list[dict[str, Any]] = []
    for caller_name, gate_conclusion in gate_conclusions.items():
        group = groups[caller_name]
        caller_findings: list[dict[str, Any]] = []
        failed_scanners = 0
        gate_failure_lines = 0
        for job_name, job in group:
            is_gate = job_name == _FLEET_GATE_JOB
            conclusion = job.get("conclusion")
            if not is_gate:
                # A skipped scanner did not run. The gate's result lines say whether that skip was expected.
                if conclusion == "skipped":
                    continue
                # A cancelled, timed-out or unfinished scanner may have stopped part-way through its targets.
                if conclusion not in {"success", "failure"}:
                    return record, [], "scanner_incomplete"
                if conclusion == "failure":
                    failed_scanners += 1
            annotations_endpoint = _annotation_endpoint(
                owner, name, job.get("check_run_url"), allowed_slugs=allowed_slugs
            )
            if annotations_endpoint is None:
                return None, [], "annotations_unreadable"
            expected_annotations = annotations_endpoint.split("?", 1)[0]
            check_id = _check_run_id(job.get("check_run_url"))
            conclusion_text = conclusion if isinstance(conclusion, str) else None
            cached_pages = None
            if run_attempt is not None and check_id is not None and conclusion_text in {"success", "failure"}:
                cached_pages = reads.annotation_pages(
                    owner, name, caller["path"], run_id, run_attempt, check_id, conclusion_text,
                )
            if cached_pages is not None:
                annotation_pages = [github_client.Result(status=200, value=page) for page in cached_pages]
                annotation_error = None
            else:
                annotation_pages, annotation_error = _collect_pages(
                    client,
                    annotations_endpoint,
                    timeout=timeout,
                    owner=owner,
                    name=name,
                    expected_path=expected_annotations,
                    required_repo_id=required_repo_id,
                    allowed_slugs=allowed_slugs,
                )
            if annotation_error:
                return None, [], annotation_error
            job_findings = 0
            aggregate_seen = False
            for annotation_page in annotation_pages:
                rows = annotation_page.value
                if not isinstance(rows, list):
                    return None, [], "github_invalid_payload"
                for row in rows:
                    if not isinstance(row, Mapping):
                        return None, [], "github_invalid_payload"
                    level = row.get("annotation_level", "")
                    if not isinstance(level, str):
                        return None, [], "annotations_unreadable"
                    if level in {"warning", "notice"}:
                        continue
                    if _is_context_annotation(row.get("message")):
                        if is_gate and _GATE_FAILURE_LINE_RE.fullmatch(row["message"]):
                            gate_failure_lines += 1
                        continue
                    try:
                        parsed = _parse_oss_finding(row.get("message"))
                    except _UnreadableAnnotation:
                        parsed = None
                    if parsed is None:
                        return record, [], "annotations_unreadable"
                    if "finding_count" in parsed:
                        if job_findings or _AGGREGATE_JOB_NAMES[parsed["scanner"]] != job_name:
                            return record, [], "annotations_unreadable"
                        aggregate_seen = True
                    elif aggregate_seen:
                        return record, [], "annotations_unreadable"
                    caller_findings.append(
                        {
                            **parsed,
                            "caller": caller_labels[caller_name] or None,
                            "caller_gate_job_id": gate_job_ids[caller_name],
                        }
                    )
                    job_findings += 1
                    if len(findings) + len(caller_findings) > _MAX_OSS_FINDINGS:
                        return None, [], "pagination_limit"
            if (
                cached_pages is None
                and run_attempt is not None
                and check_id is not None
                and conclusion_text in {"success", "failure"}
            ):
                reads.store_annotations(
                    owner,
                    name,
                    caller["path"],
                    run_id,
                    run_attempt,
                    check_id,
                    conclusion_text,
                    [page.value for page in annotation_pages],
                )
            # A scanner that failed without a finding line failed for another reason. Its evidence is
            # missing, so another job's findings must not read as the complete list.
            if not is_gate and conclusion == "failure" and job_findings == 0:
                return record, [], "scanner_failed_without_findings"
            # Every fleet scanner exits non-zero on a finding, so a successful job with one is inconsistent.
            if not is_gate and conclusion == "success" and job_findings:
                return record, [], "scanner_conclusion_mismatch"
        if caller_findings:
            # The gate must have run its check and named each failed scanner, which also confirms
            # that every skipped scanner was expected to skip.
            if gate_conclusion != "failure" or gate_failure_lines != failed_scanners:
                return record, [], "run_not_success"
        elif gate_conclusion != "success":
            return record, [], "run_not_success"
        findings.extend(caller_findings)
    return record, findings, None


def read_fleet_security(
    client: Any,
    repo: FleetRepo,
    *,
    timeout: float,
    repos: Mapping[str, FleetRepo] | None = None,
    registry_path: Path | None = None,
    reads: CompletedReadCache | None = None,
) -> dict[str, Any]:
    """Read one repository's fleet-security enrollment and CI evidence.

    ``missing_enrollment``, ``inaccessible_evidence`` and ``zero_findings`` are
    distinct. A 404 on the repository itself is inaccessible evidence: the
    caller could not be shown to be absent. Findings come only from redacted
    annotations the workflow already emits.
    """
    owns_reads = reads is None
    if reads is None:
        reads = CompletedReadCache.for_client(client)
    try:
        return _read_fleet_security(
            client, repo, timeout=timeout, repos=repos, registry_path=registry_path, reads=reads,
        )
    finally:
        if owns_reads:
            reads.save()


def _read_fleet_security(
    client: Any,
    repo: FleetRepo,
    *,
    timeout: float,
    repos: Mapping[str, FleetRepo] | None = None,
    registry_path: Path | None = None,
    reads: CompletedReadCache,
) -> dict[str, Any]:
    try:
        active = resolve_active_fleet_repo(repo.key, repos={repo.key: repo}, registry_path=registry_path)
    except FleetRepoError:
        return _fleet_record("inaccessible_evidence", reason="active_repository_unavailable")
    slug = _split_slug(active.active_github)
    allowed_slugs = _repo_slugs(repo)
    if slug is None or allowed_slugs is None:
        return _fleet_record("inaccessible_evidence", reason="invalid_repository")
    host = _fleet_security_host(repos, registry_path=registry_path)
    if host is None:
        return _fleet_record("inaccessible_evidence", reason="machinery_repository_unavailable")
    owner, name = slug
    described = _github_get(client, _repo_api(owner, name, "").rstrip("/"), timeout)
    if described.error or described.status not in {200, 304} or not isinstance(described.value, Mapping):
        reason = _error_code(described) if described.error or described.status not in {200, 304} else "github_invalid_payload"
        return _fleet_record("inaccessible_evidence", reason=reason)
    branch = _safe_branch(described.value.get("default_branch"))
    if branch is None:
        return _fleet_record("inaccessible_evidence", reason="invalid_default_branch")
    repo_id = _repo_numeric_id(described.value)
    allow_same_commit = _slug_matches(active.active_github, host.repo.slugs) and (
        host.repo.repository_id is None or repo_id == str(host.repo.repository_id)
    )
    callers, rejected, list_error = _read_workflow_callers(
        client, owner, name, branch, timeout, f"{host.active_github}/{_FLEET_SECURITY_WORKFLOW_PATH}",
        allow_same_commit=allow_same_commit,
        reads=reads,
    )
    if list_error:
        return _fleet_record("inaccessible_evidence", reason=list_error, rejected_pins=rejected)
    if not callers:
        return _fleet_record("missing_enrollment", rejected_pins=rejected)
    runs: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for caller in callers:
        # Two pins in one workflow file share one Actions run. Read that run once.
        if caller["path"] in seen_paths:
            continue
        seen_paths.add(caller["path"])
        record, caller_findings, evidence_error = _read_caller_evidence(
            client, owner, name, branch, caller, timeout, repo_id, allowed_slugs=allowed_slugs, reads=reads,
        )
        if evidence_error:
            return _fleet_record(
                "inaccessible_evidence",
                reason=evidence_error,
                callers=callers,
                rejected_pins=rejected,
                runs=[*runs, record] if record is not None else runs,
            )
        if record is not None:
            runs.append(record)
        findings.extend(caller_findings)
        if len(findings) > _MAX_OSS_FINDINGS:
            return _fleet_record(
                "inaccessible_evidence",
                reason="pagination_limit",
                callers=callers,
                rejected_pins=rejected,
                runs=runs,
            )
    if findings:
        return _fleet_record("findings", callers=callers, rejected_pins=rejected, runs=runs, findings=findings)
    return _fleet_record("zero_findings", callers=callers, rejected_pins=rejected, runs=runs)


def scan_fleet_alerts(
    *,
    registry_path: Path | None = None,
    repos: Mapping[str, FleetRepo] | None = None,
    client: Any = None,
    timeout: float = _DEFAULT_TIMEOUT,
    clock: Any = time.time,
) -> dict[str, Any]:
    """Scan open alerts across all non-opted-out repositories in ``fleet_repos.yaml``."""
    checked_timeout = _validate_timeout(timeout)
    catalog = dict(repos) if repos is not None else load_fleet_repos(registry_path)
    gh = client if client is not None else github_client.GitHubClient()
    reads = CompletedReadCache.for_client(gh)
    scanned_epoch = float(clock())
    scanned_at = datetime.fromtimestamp(scanned_epoch, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    repositories: dict[str, dict[str, Any]] = {}
    all_ok = True

    try:
        return _scan_fleet_alerts(
            catalog, gh, reads, checked_timeout=checked_timeout, registry_path=registry_path,
            scanned_at=scanned_at, scanned_epoch=scanned_epoch, repositories=repositories, all_ok=all_ok,
        )
    finally:
        reads.save()


def _scan_fleet_alerts(
    catalog: Mapping[str, FleetRepo],
    gh: Any,
    reads: CompletedReadCache,
    *,
    checked_timeout: float,
    registry_path: Path | None,
    scanned_at: str,
    scanned_epoch: float,
    repositories: dict[str, dict[str, Any]],
    all_ok: bool,
) -> dict[str, Any]:
    for key, repo in catalog.items():
        if not repo.security_alerts:
            continue
        try:
            active = resolve_active_fleet_repo(key, repos=catalog, registry_path=registry_path)
        except FleetRepoError:
            reason = "active_repository_unavailable"
            all_ok = False
            repositories[key] = {
                "github": None,
                "source_ok": False,
                "tools": {
                    tool: {"status": "error", "total": None, "by_severity": None, "error": reason}
                    for tool in TOOLS
                },
                "fleet_security": _fleet_record("inaccessible_evidence", reason=reason),
            }
            continue
        tools_payload: dict[str, dict[str, Any]] = {}
        repo_ok = True
        for tool in TOOLS:
            status, alerts, err = _fetch_tool_alerts(gh, active, tool, timeout=checked_timeout)
            if status == "ok" and alerts is not None:
                tools_payload[tool] = _summarize_alerts(tool, alerts)
            elif status == "not_enabled":
                tools_payload[tool] = {
                    "status": "not_enabled",
                    "total": None,
                    "by_severity": None,
                }
            else:
                repo_ok = False
                all_ok = False
                tools_payload[tool] = {
                    "status": "error",
                    "total": None,
                    "by_severity": None,
                    "error": err or "github_error",
                }
        repositories[key] = {
            "github": active.active_github,
            "source_ok": repo_ok,
            "tools": tools_payload,
            "fleet_security": read_fleet_security(
                gh, repo, timeout=checked_timeout, repos=catalog, registry_path=registry_path, reads=reads,
            ),
        }

    return {
        "schema_version": _SCAN_SCHEMA_VERSION,
        "scanned_at": scanned_at,
        "scanned_epoch": scanned_epoch,
        "source_ok": all_ok,
        "repositories": repositories,
    }


def _build_prometheus_registry(scan_result: Mapping[str, Any]) -> CollectorRegistry:
    registry = CollectorRegistry()
    open_gauge = Gauge(
        METRIC_OPEN_ALERTS,
        "Open GitHub security alerts per registered fleet repository, tool, and severity.",
        ("repo", "tool", "severity"),
        registry=registry,
    )
    enabled_gauge = Gauge(
        METRIC_FEATURE_ENABLED,
        "Whether a GitHub security alert feature is enabled (1) or not enabled (0) for a repository.",
        ("repo", "tool"),
        registry=registry,
    )
    source_ok_gauge = Gauge(
        METRIC_SOURCE_OK,
        "Whether all GitHub security alert API queries succeeded for a repository (1=ok, 0=error).",
        ("repo",),
        registry=registry,
    )
    ts_gauge = Gauge(
        METRIC_SCAN_TIMESTAMP,
        "Unix epoch timestamp of the last completed fleet security-alert scan.",
        registry=registry,
    )
    fleet_state_gauge = Gauge(
        METRIC_FLEET_SECURITY_STATE,
        "Fleet-security enrollment state for a repository (1 for the observed state only).",
        ("repo", "state"),
        registry=registry,
    )
    fleet_findings_gauge = Gauge(
        METRIC_FLEET_SECURITY_FINDINGS,
        "OSS findings from the latest fleet-security run. Omitted unless the state is findings.",
        ("repo", "scanner", "severity"),
        registry=registry,
    )
    scanned_epoch = scan_result.get("scanned_epoch")
    if isinstance(scanned_epoch, (int, float)) and not isinstance(scanned_epoch, bool) and math.isfinite(scanned_epoch):
        ts_gauge.set(float(scanned_epoch))

    repositories = scan_result.get("repositories")
    if not isinstance(repositories, Mapping):
        raise SecurityAlertsError("scan result is missing repositories mapping")

    for repo_key, repo_entry in sorted(repositories.items()):
        if not isinstance(repo_entry, Mapping):
            continue
        source_ok_gauge.labels(repo=repo_key).set(1 if repo_entry.get("source_ok") is True else 0)
        tools = repo_entry.get("tools")
        if not isinstance(tools, Mapping):
            continue
        for tool in TOOLS:
            entry = tools.get(tool)
            if not isinstance(entry, Mapping):
                continue
            status = entry.get("status")
            if status == "ok":
                enabled_gauge.labels(repo=repo_key, tool=tool).set(1)
                by_sev = entry.get("by_severity")
                if not isinstance(by_sev, Mapping):
                    continue
                for severity in STANDARD_SEVERITIES:
                    open_gauge.labels(repo=repo_key, tool=tool, severity=severity).set(int(by_sev.get(severity, 0)))
                unknown_count = int(by_sev.get("unknown", 0))
                if unknown_count > 0:
                    open_gauge.labels(repo=repo_key, tool=tool, severity="unknown").set(unknown_count)
            elif status == "not_enabled":
                enabled_gauge.labels(repo=repo_key, tool=tool).set(0)
            # On "error": emit neither open count nor feature_enabled so errors are never read as 0.
        fleet = repo_entry.get("fleet_security")
        if isinstance(fleet, Mapping) and fleet.get("state") in FLEET_SECURITY_STATES:
            fleet_state_gauge.labels(repo=repo_key, state=str(fleet["state"])).set(1)
            if fleet.get("state") == "findings" and isinstance(fleet.get("findings"), list):
                counts: dict[tuple[str, str], int] = {}
                for item in fleet["findings"]:
                    if not isinstance(item, Mapping):
                        continue
                    scanner_name = item.get("scanner")
                    finding_severity = item.get("severity")
                    if not isinstance(scanner_name, str) or scanner_name not in {
                        "actionlint",
                        "shellcheck",
                        "zizmor",
                        "trufflehog",
                        "trivy-fs",
                        "trivy-iac",
                        "trivy-image",
                    }:
                        continue
                    if not isinstance(finding_severity, str) or finding_severity not in SEVERITIES:
                        continue
                    counts[(scanner_name, finding_severity)] = counts.get((scanner_name, finding_severity), 0) + 1
                for (scanner_name, finding_severity), count in sorted(counts.items()):
                    fleet_findings_gauge.labels(
                        repo=repo_key, scanner=scanner_name, severity=finding_severity
                    ).set(count)
    return registry


def render_prometheus_metrics(scan_result: Mapping[str, Any]) -> str:
    """Render Prometheus text 0.0.4 exposition from a ``scan_fleet_alerts`` payload."""
    return generate_latest(_build_prometheus_registry(scan_result)).decode("utf-8")


def write_prometheus_textfile(path: Path | str, scan_result: Mapping[str, Any]) -> Path:
    """Atomically write Prometheus textfile metrics to ``path`` (refuses symlinks)."""
    dest = validate_output_path(path, label="--metrics-file")
    if not dest.parent.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.parent.is_symlink() or not dest.parent.is_dir():
        raise SecurityAlertsError("--metrics-file parent must be a real directory", exit_code=2)
    registry = _build_prometheus_registry(scan_result)
    write_to_textfile(str(dest), registry)
    return dest


def select_security_worker(
    *,
    catalog: dict[str, Any] | None = None,
    health: dict[str, Any] | None = None,
    role: str = DEFAULT_SECURITY_ROLE,
) -> WorkerSelection:
    """Select a security-qualified coding worker purely from the model catalog."""
    try:
        validated = validate_catalog(catalog) if catalog is not None else load_model_catalog()
        resolution = resolve_role(role, catalog=validated, purpose="launch", health=health)
    except ModelCatalogError as exc:
        raise SecurityAlertsError(f"catalog routing failed: {exc}") from exc

    models = validated["models"]
    eligible: list[tuple[int, int, RoleCandidate]] = []
    for index, candidate in enumerate(resolution.candidates):
        if candidate.exclusion_reasons:
            continue
        if candidate.health == "unhealthy":
            continue
        model_spec = models.get(candidate.model_id, {})
        if model_spec.get("lifecycle") != "active":
            continue
        model_roles = set(model_spec.get("roles", ()))
        if not (model_roles & _CODING_ROLES):
            continue
        eligible.append((candidate.health_rank, index, candidate))

    if not eligible:
        raise SecurityAlertsError(f"no eligible security worker route resolved for catalog role {role!r}")

    _, _, picked = min(eligible, key=lambda item: (item[0], item[1]))
    return WorkerSelection(
        role=role,
        seat=picked.seat,
        route_name=picked.route_name,
        model_id=picked.model_id,
        wire_id=picked.wire_id,
        family=picked.family,
        route=picked.route,
        transport=picked.transport,
        effort=picked.effort,
        argv=picked.argv,
        catalog_digest=resolution.catalog_digest,
    )


def _extract_code_scanning_item(alert: Mapping[str, Any]) -> tuple[dict[str, Any], str | None]:
    number = alert.get("number")
    rule = _as_mapping(alert.get("rule"))
    rule_id = _sanitize_text(rule.get("id") or rule.get("name") or "unknown")
    tool = _as_mapping(alert.get("tool"))
    tool_name = _sanitize_text(tool.get("name") or "unknown")
    instance = _as_mapping(alert.get("most_recent_instance"))
    location = _as_mapping(instance.get("location"))
    raw_path = location.get("path")
    owned = _safe_owned_path(raw_path)
    start_line = location.get("start_line")
    line_str = str(start_line) if type(start_line) is int and start_line > 0 else "?"
    display_path = _sanitize_text(raw_path) if isinstance(raw_path, str) and raw_path.strip() else "unknown"
    path_line = f"{display_path}:{line_str}"
    msg_obj = _as_mapping(instance.get("message"))
    message = _sanitize_text(msg_obj.get("text") or rule.get("description") or "")
    item = {
        "number": number if type(number) is int else None,
        "rule": rule_id,
        "severity": _normalize_severity("code_scanning", alert),
        "tool": tool_name,
        "path_line": path_line,
        "message": message,
    }
    return item, owned


def _extract_dependabot_item(alert: Mapping[str, Any]) -> tuple[dict[str, Any], str | None]:
    number = alert.get("number")
    advisory = _as_mapping(alert.get("security_advisory"))
    vuln = _as_mapping(alert.get("security_vulnerability"))
    dep = _as_mapping(alert.get("dependency"))
    pkg = _as_mapping(dep.get("package"))
    rule_id = _sanitize_text(advisory.get("ghsa_id") or advisory.get("cve_id") or "unknown")
    ecosystem = _sanitize_text(pkg.get("ecosystem") or "")
    pkg_name = _sanitize_text(pkg.get("name") or "unknown")
    package_label = f"{ecosystem}/{pkg_name}" if ecosystem else pkg_name
    manifest_raw = dep.get("manifest_path")
    owned = _safe_owned_path(manifest_raw)
    manifest = _sanitize_text(manifest_raw) if isinstance(manifest_raw, str) and manifest_raw.strip() else "unknown"
    patched_obj = _as_mapping(vuln.get("first_patched_version"))
    patched = _sanitize_text(patched_obj.get("identifier") or "none")
    summary = _sanitize_text(advisory.get("summary") or "")
    item = {
        "number": number if type(number) is int else None,
        "rule": rule_id,
        "severity": _normalize_severity("dependabot", alert),
        "package": package_label,
        "manifest_path": manifest,
        "patched_version": patched,
        "summary": summary,
    }
    return item, owned


def _extract_secret_scanning_item(alert: Mapping[str, Any]) -> dict[str, Any]:
    # OPSEC: never read or render the ``secret`` value field.
    number = alert.get("number")
    secret_type = _sanitize_text(alert.get("secret_type_display_name") or alert.get("secret_type") or "unknown")
    validity = _sanitize_text(alert.get("validity") or "unknown")
    return {
        "number": number if type(number) is int else None,
        "rule": secret_type,
        "severity": _normalize_severity("secret_scanning", alert),
        "validity": validity,
    }


def _build_dispatch_argv(
    worker: WorkerSelection,
    *,
    repo_key: str,
    task_id: str,
    prompt_file: str,
    owned_paths: Sequence[str],
) -> tuple[str, ...]:
    argv = list(worker.argv)
    if "--effort" not in argv:
        argv.extend(["--effort", worker.effort])
    argv.extend(
        [
            "--mode",
            "workspace-write",
            "--worktree",
            "--repo",
            repo_key,
            "--task-id",
            task_id,
            "--prompt-file",
            prompt_file,
            "--research-role",
            "implementation",
        ]
    )
    for path in owned_paths:
        argv.extend(["--owned-path", path])
    return tuple(argv)


def _render_fleet_section(fleet: Mapping[str, Any], *, fleet_workflow: str | None = None) -> list[str]:
    state = fleet.get("state")
    lines = ["", "## Fleet Security", ""]
    if state == "missing_enrollment":
        lines.append("State: `missing_enrollment`.")
        lines.append(
            "The default branch has no eligible call to "
            f"`{fleet_workflow or _FLEET_SECURITY_WORKFLOW_PATH}`."
        )
        rejected = fleet.get("rejected_pins")
        if isinstance(rejected, list) and rejected:
            lines.append("These refs are not enrollment:")
            for item in rejected:
                if isinstance(item, Mapping):
                    line = f"- `{_sanitize_md_cell(item.get('path'))}` at `{_sanitize_md_cell(item.get('ref'))}`"
                    if item.get("reason"):
                        line += f" (`{_sanitize_md_cell(item.get('reason'))}`)"
                    lines.append(line)
        return lines
    if state == "inaccessible_evidence":
        lines.append("State: `inaccessible_evidence`.")
        lines.append(
            f"Enrollment or CI evidence could not be read (`{_sanitize_md_cell(fleet.get('reason'))}`)."
        )
        callers = fleet.get("callers")
        if isinstance(callers, list):
            for caller in callers:
                if isinstance(caller, Mapping):
                    lines.append(
                        f"- Caller `{_sanitize_md_cell(caller.get('path'))}` pin "
                        f"`{_sanitize_md_cell(caller.get('pin'))}`"
                    )
        return lines
    if state == "zero_findings":
        lines.append("State: `zero_findings`.")
        lines.append(
            "The Fleet security gate on the latest completed default-branch run succeeded and "
            "recorded no OSS finding annotations."
        )
    elif state == "findings":
        lines.append("State: `findings`.")
        lines.append("OSS scanner annotations from the latest completed default-branch run:")
    else:
        lines.append("State: `inaccessible_evidence`.")
        lines.append("The fleet-security record was missing or malformed.")
        return lines
    callers = fleet.get("callers")
    if isinstance(callers, list):
        for caller in callers:
            if isinstance(caller, Mapping):
                lines.append(
                    f"- Caller `{_sanitize_md_cell(caller.get('path'))}` pin `{_sanitize_md_cell(caller.get('pin'))}`"
                )
    runs = fleet.get("runs")
    if isinstance(runs, list):
        for run in runs:
            if not isinstance(run, Mapping):
                continue
            url = run.get("html_url")
            url_text = f" {url}" if isinstance(url, str) and url.startswith("https://github.com/") else ""
            lines.append(
                f"- Run `{run.get('run_id')}` gate `{_sanitize_md_cell(run.get('gate_conclusion'))}` "
                f"head `{_sanitize_md_cell(run.get('head_sha'))}`{url_text}"
            )
    finding_rows = fleet.get("findings") if state == "findings" else []
    if state == "findings":
        lines.extend(
            [
                "",
                "| Caller | Scanner | Rule | Severity | Location | Message |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
        )
        if isinstance(finding_rows, list):
            for item in finding_rows:
                if not isinstance(item, Mapping):
                    continue
                lines.append(
                    f"| `{_caller_cell(item.get('caller'))}` gate job `{_gate_job_cell(item.get('caller_gate_job_id'))}` | "
                    f"`{_sanitize_md_cell(item.get('scanner'))}` | `{_sanitize_md_cell(item.get('rule'))}` | "
                    f"`{_sanitize_md_cell(item.get('severity'))}` | `{_sanitize_md_cell(item.get('location'))}` | "
                    f"{_sanitize_md_cell(item.get('message'))} |"
                )
    return lines


def _render_brief_markdown(
    *,
    active: ActiveFleetRepo,
    generated_at: str,
    worker: WorkerSelection,
    alerts_payload: Mapping[str, Any],
    fleet_security: Mapping[str, Any],
    fleet_workflow: str | None,
    owned_paths: Sequence[str],
    dispatch_command: str,
) -> str:
    cs = alerts_payload["code_scanning"]
    dep = alerts_payload["dependabot"]
    sec = alerts_payload["secret_scanning"]

    routing_line = (
        f"Catalog routing: role=`{worker.role}`, seat=`{worker.seat}/{worker.route_name}`, "
        f"model=`{worker.model_id}` (wire `{worker.wire_id}`, family `{worker.family}`, "
        f"route `{worker.route}`, effort `{worker.effort}`)"
    )
    lines: list[str] = [
        f"# Security Alert Fix Brief — `{active.repo.key}` (`{active.active_github}`)",
        "",
        f"Generated: `{generated_at}`",
        routing_line,
        f"Catalog digest: `{worker.catalog_digest}`",
        "",
        "## Live Alert Summary",
        "",
        "| Tool | Status | Open alerts |",
        "| --- | --- | --- |",
    ]
    for tool_name, entry in (("code_scanning", cs), ("dependabot", dep), ("secret_scanning", sec)):
        count_text = str(entry["total"]) if entry["status"] == "ok" else entry["status"]
        lines.append(f"| `{tool_name}` | `{entry['status']}` | {count_text} |")

    lines.extend(["", "## Code Scanning Alerts", ""])
    if cs["status"] != "ok":
        lines.append(f"Feature status: `{cs['status']}` (not zero).")
    elif not cs["items"]:
        lines.append("No open code-scanning alerts.")
    else:
        lines.extend(
            [
                "| Alert | Rule | Severity | Location (`path:line`) | Tool | Message |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
        )
        for item in cs["items"]:
            num = item["number"] if item["number"] is not None else "?"
            lines.append(
                f"| #{num} | `{_sanitize_md_cell(item['rule'])}` | `{item['severity']}` | "
                f"`{_sanitize_md_cell(item['path_line'])}` | `{_sanitize_md_cell(item['tool'])}` | "
                f"{_sanitize_md_cell(item['message'])} |"
            )

    lines.extend(["", "## Dependabot Alerts", ""])
    if dep["status"] != "ok":
        lines.append(f"Feature status: `{dep['status']}` (not zero).")
    elif not dep["items"]:
        lines.append("No open Dependabot alerts.")
    else:
        lines.extend(
            [
                "| Alert | Advisory | Severity | Package | Manifest | Patched | Summary |",
                "| --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for item in dep["items"]:
            num = item["number"] if item["number"] is not None else "?"
            lines.append(
                f"| #{num} | `{_sanitize_md_cell(item['rule'])}` | `{item['severity']}` | "
                f"`{_sanitize_md_cell(item['package'])}` | `{_sanitize_md_cell(item['manifest_path'])}` | "
                f"`{_sanitize_md_cell(item['patched_version'])}` | {_sanitize_md_cell(item['summary'])} |"
            )

    lines.extend(["", "## Secret Scanning Alerts", ""])
    if sec["status"] != "ok":
        lines.append(f"Feature status: `{sec['status']}` (not zero).")
    elif not sec["items"]:
        lines.append("No open secret-scanning alerts.")
    else:
        lines.extend(
            [
                "| Alert | Secret type | Severity | Validity |",
                "| --- | --- | --- | --- |",
            ]
        )
        for item in sec["items"]:
            num = item["number"] if item["number"] is not None else "?"
            lines.append(
                f"| #{num} | `{_sanitize_md_cell(item['rule'])}` | `{item['severity']}` | "
                f"`{_sanitize_md_cell(item['validity'])}` |"
            )
        opsec_note = (
            "OPSEC: Never print, commit, or paste secret values. Follow `docs/runbooks/secret-scanning.md` "
            "and escalate real exposed credentials to the operator via the private channel; agents never "
            "rotate, revoke, or rewrite Git history."
        )
        lines.extend(["", opsec_note])

    lines.extend(_render_fleet_section(fleet_security, fleet_workflow=fleet_workflow))

    lines.extend(["", "## Suggested Owned Paths", ""])
    if owned_paths:
        for path in owned_paths:
            lines.append(f"- `{_sanitize_md_cell(path)}`")
    else:
        lines.append("- None derived from open alerts (confirm scope before dispatch).")

    rule_root_cause = (
        "- Fix the underlying vulnerability at its root cause first. Never silence a real defect with "
        "`# nosemgrep`, `# noqa`, ignore patterns, or a false-positive triage row."
    )
    rule_fleet = (
        "- For a fleet-security finding, fix the cited file at the cited line. Do not weaken the scanner "
        "or add a blanket ignore. A missing caller and an unreadable run are not a clean scan."
    )
    rule_dependabot = "- For Dependabot alerts, upgrade or pin past the patched version and update lockfiles cleanly."
    rule_secret = (
        "- For secret-scanning alerts, stop on any possible real credential and escalate counts and alert "
        "numbers to the operator through the private channel per `docs/runbooks/secret-scanning.md`."
    )
    rule_triage = (
        "- Only write a triage row when positive SARIF and code-flow evidence proves an alert is a false "
        "positive, test-only fixture, or accepted won't-fix."
    )
    rule_verify = (
        "- Run targeted verification checks and Ruff, push the head, run cross-family `review-loop` with "
        "`--risk critical`, wait for green CI Gate on the same head, land through the merge queue, and "
        "complete closeout."
    )
    triage_intro = (
        f"When a code-scanning alert is genuinely not a bug, add or revise exactly one four-column Markdown "
        f"table row in `{_TRIAGE_RUNBOOK_PATH}` in the same PR:"
    )
    preflight_col13 = (
        "- Column 1 is the plain integer alert number (no `#`), column 2 is the backticked `rule.id`, "
        "column 3 is the backticked `path:start_line` matching every open branch instance."
    )
    preflight_col4 = (
        "- Column 4 must start with `False positive.` (for reasons `false positive` and `used in tests`; "
        "`used in tests` also requires column 3 to start with `` `tests/ ``) or `Won't fix.` (for `won't fix`)."
    )
    preflight_diff = (
        "- The PR diff must add or modify that exact row; moving an unchanged row or duplicating an alert "
        "number is refused."
    )
    preflight_seat = (
        "- Workers and reviewers cannot run `code-scanning-dismiss`; an interactive seat runs "
        "`code-scanning-dismiss` citing `Alert #N`, a prose explanation, and one canonical same-repository "
        "PR URL (the merged triage PR for default-branch alerts, or the exact-head cross-family-approved "
        "open PR when the alert's active open instances exist only on that open PR)."
    )

    lines.extend(
        [
            "",
            "## Root-Cause Fix Rules",
            "",
            rule_root_cause,
            rule_fleet,
            rule_dependabot,
            rule_secret,
            rule_triage,
            rule_verify,
            "",
            "## Code-Scanning Dismissal Triage Row Format (`code-scanning-dismiss`)",
            "",
            triage_intro,
            "",
            "```markdown",
            "| <alert_number> | `<rule_id>` | `<path>:<start_line>` | False positive. <concrete SARIF/code-flow evidence> |",
            "| <alert_number> | `<rule_id>` | `<path>:<start_line>` | Won't fix. <concrete risk and containment rationale> |",
            "```",
            "",
            "Publisher preflight rules (`lu_machinery.publish code-scanning-dismiss`):",
            preflight_col13,
            preflight_col4,
            preflight_diff,
            preflight_seat,
            "",
            "## Dispatch Command (Not Executed)",
            "",
            "```bash",
            dispatch_command,
            "```",
            "",
        ]
    )
    return "\n".join(lines)


def build_fix_brief(
    repo_key: str,
    *,
    registry_path: Path | None = None,
    repos: Mapping[str, FleetRepo] | None = None,
    client: Any = None,
    catalog: dict[str, Any] | None = None,
    health: dict[str, Any] | None = None,
    role: str = DEFAULT_SECURITY_ROLE,
    task_id: str | None = None,
    prompt_file: str = "<brief-file>",
    include_opted_out: bool = False,
    timeout: float = _DEFAULT_TIMEOUT,
    clock: Any = time.time,
) -> BriefResult:
    """Build a routed fix brief and dispatch command from one repository's live alerts.

    Never dispatches. Fails closed on unknown/opted-out repositories, GitHub API
    errors, or missing catalog worker routes.
    """
    checked_timeout = _validate_timeout(timeout)
    repo_catalog = dict(repos) if repos is not None else load_fleet_repos(registry_path)
    resolved_key = canonical_repo_key(repo_key, repo_catalog)
    repo = repo_catalog[resolved_key]
    if not repo.security_alerts and not include_opted_out:
        raise SecurityAlertsError(
            f"repository {resolved_key!r} has security_alerts opted out in fleet_repos.yaml "
            "(pass --include-opted-out to override)",
            exit_code=2,
        )
    active = resolve_active_fleet_repo(resolved_key, repos=repo_catalog, registry_path=registry_path)

    safe_prompt_file = _validate_prompt_file_arg(prompt_file)
    worker = select_security_worker(catalog=catalog, health=health, role=role)
    gh = client if client is not None else github_client.GitHubClient()
    generated_epoch = float(clock())
    generated_dt = datetime.fromtimestamp(generated_epoch, tz=UTC)
    generated_at = generated_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    effective_task_id = _validate_task_id(
        task_id if task_id is not None else f"sec-{resolved_key}-{generated_dt.strftime('%Y%m%d')}"
    )

    alerts_payload: dict[str, Any] = {}
    owned: set[str] = set()
    errors: list[str] = []

    for tool in TOOLS:
        status, raw_alerts, err = _fetch_tool_alerts(gh, active, tool, timeout=checked_timeout)
        if status == "error":
            errors.append(f"{tool}={err or 'github_error'}")
            continue
        if status == "not_enabled":
            alerts_payload[tool] = {"status": "not_enabled", "total": None, "items": []}
            continue
        assert raw_alerts is not None
        items: list[dict[str, Any]] = []
        if tool == "code_scanning":
            for alert in raw_alerts:
                item, path = _extract_code_scanning_item(alert)
                items.append(item)
                if path:
                    owned.add(path)
            if items:
                owned.add(_TRIAGE_RUNBOOK_PATH)
        elif tool == "dependabot":
            for alert in raw_alerts:
                item, path = _extract_dependabot_item(alert)
                items.append(item)
                if path:
                    owned.add(path)
        elif tool == "secret_scanning":
            for alert in raw_alerts:
                items.append(_extract_secret_scanning_item(alert))
        items.sort(key=lambda entry: (entry.get("number") is None, entry.get("number") or 0))
        alerts_payload[tool] = {"status": "ok", "total": len(items), "items": items}

    if errors:
        raise SecurityAlertsError(
            f"refusing to generate fix brief for {resolved_key!r}: alert API error ({', '.join(errors)})"
        )

    fleet_security = read_fleet_security(gh, repo, timeout=checked_timeout, repos=repo_catalog, registry_path=registry_path)
    if fleet_security.get("state") == "findings":
        for item in fleet_security.get("findings", ()):
            path = item.get("path") if isinstance(item, Mapping) else None
            if isinstance(path, str):
                owned.add(path)

    owned_paths = tuple(sorted(owned))
    dispatch_argv = _build_dispatch_argv(
        worker,
        repo_key=resolved_key,
        task_id=effective_task_id,
        prompt_file=safe_prompt_file,
        owned_paths=owned_paths,
    )
    dispatch_command = shlex.join(dispatch_argv)
    host = _fleet_security_host(repo_catalog, registry_path=registry_path)
    brief_markdown = _render_brief_markdown(
        active=active,
        generated_at=generated_at,
        worker=worker,
        alerts_payload=alerts_payload,
        fleet_security=fleet_security,
        fleet_workflow=f"{host.active_github}/{_FLEET_SECURITY_WORKFLOW_PATH}" if host else None,
        owned_paths=owned_paths,
        dispatch_command=dispatch_command,
    )
    return BriefResult(
        repo_key=resolved_key,
        github=active.active_github,
        generated_at=generated_at,
        worker=worker,
        alerts=alerts_payload,
        fleet_security=fleet_security,
        owned_paths=owned_paths,
        dispatch_argv=dispatch_argv,
        dispatch_command=dispatch_command,
        brief_markdown=brief_markdown,
    )


def write_brief_file(path: Path | str, content: str) -> Path:
    """Atomically write a rendered fix brief to ``path`` (refuses symlinks and directories)."""
    dest = validate_output_path(path, label="--brief-out")
    if not dest.parent.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.parent.is_symlink() or not dest.parent.is_dir():
        raise SecurityAlertsError("--brief-out parent must be a real directory", exit_code=2)
    fd, raw_tmp = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")
    tmp_path = Path(raw_tmp)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return dest


__all__ = [
    "DEFAULT_SECURITY_ROLE",
    "FLEET_SECURITY_STATES",
    "METRIC_FEATURE_ENABLED",
    "METRIC_FLEET_SECURITY_FINDINGS",
    "METRIC_FLEET_SECURITY_STATE",
    "METRIC_OPEN_ALERTS",
    "METRIC_SCAN_TIMESTAMP",
    "METRIC_SOURCE_OK",
    "SEVERITIES",
    "STANDARD_SEVERITIES",
    "TOOLS",
    "BriefResult",
    "FleetRepoError",
    "SecurityAlertsError",
    "WorkerSelection",
    "build_fix_brief",
    "render_prometheus_metrics",
    "scan_fleet_alerts",
    "select_security_worker",
    "write_brief_file",
    "write_prometheus_textfile",
]

"""Typed records and OPSEC helpers for the unified daily intake package."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from lu_machinery.api import opsec_scan
from lu_machinery.control_plane import news_store

INTAKE_SCHEMA_VERSION = "daily-intake.v1"
COVERAGE_SCHEMA_VERSION = "intake-coverage.v1"
TRIAGE_SCHEMA_VERSION = "intake-triage.v1"

COLLECTOR_NAMES: tuple[str, ...] = ("secnews", "advisories", "cli", "kubedojo", "drift")

UNTRUSTED_DATA_START = "<<<BEGIN_UNTRUSTED_EXTERNAL_DATA>>>"
UNTRUSTED_DATA_END = "<<<END_UNTRUSTED_EXTERNAL_DATA>>>"

ImpactLevel = Literal["HIGH", "MEDIUM", "LOW"]
AffectsUs = Literal["yes", "maybe", "no"]
CollectorStatus = Literal["ok", "degraded", "error"]

_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")


def strip_html_text(raw: str) -> str:
    """Convert untrusted HTML/XML fragment text to single-spaced plain text."""
    if not raw:
        return ""
    text = _TAG_RE.sub(" ", raw)
    return _SPACE_RE.sub(" ", text).strip()


def scrub_opsec_text(text: str, *, field_path: str = "summary") -> str:
    """Redact any deployment details (hostnames, IPs, host paths) detected by opsec_scan."""
    if not text:
        return ""
    findings = opsec_scan.scan_text(text, field_path=field_path)
    if not findings:
        return text
    # Replace detected spans from back to front using opsec_scan findings.
    cleaned = text
    # Re-scan iteratively with regex-free safe redaction if needed; opsec_scan reports kinds.
    # For known private patterns (IPs, /home/, /var/, user@host, host:port), replace cleanly.
    cleaned = re.sub(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?\b", "[redacted-ip]", cleaned)
    cleaned = re.sub(r"\[[0-9a-fA-F:]+\](?::\d{1,5})?", "[redacted-ip]", cleaned)
    cleaned = re.sub(
        r"(?:^|(?<=[\s(\"'`]))(?:/(?:home|Users|Volumes|private|opt|srv|tmp|var)/[^\s\"'<>),;]+)",
        "[redacted-path]",
        cleaned,
    )
    cleaned = re.sub(
        r"\b[A-Za-z0-9._-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b",
        "[redacted-address]",
        cleaned,
    )
    cleaned = re.sub(
        r"\b[A-Za-z0-9._-]+@[A-Za-z0-9][A-Za-z0-9._-]*\b",
        "[redacted-host]",
        cleaned,
    )
    cleaned = re.sub(r"(?i)\bssh\s+[A-Za-z0-9][A-Za-z0-9._-]*\b", "ssh [redacted-host]", cleaned)
    if opsec_scan.scan_text(cleaned, field_path=field_path):
        # Fail closed: if an unexpected deployment token remains, replace with a neutral digest note.
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
        return f"[redacted-opsec-text:{digest}]"
    return cleaned


def sanitize_event_key(raw: str, *, fallback_prefix: str = "intake") -> str:
    """Build a news_store-valid event_key."""
    cleaned = re.sub(r"[^A-Za-z0-9._:/-]+", "-", raw.strip()).strip("-")
    if not cleaned or not cleaned[0].isalnum():
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
        cleaned = f"{fallback_prefix}:{digest}"
    cleaned = cleaned[:200]
    return news_store.validate_event_key(cleaned)


def safe_title(raw: str, *, fallback: str = "Untitled intake item") -> str:
    """Sanitize and OPSEC-scrub a news_store title."""
    scrubbed = scrub_opsec_text(strip_html_text(raw), field_path="title")
    candidate = scrubbed[: news_store.MAX_TITLE_LEN]
    try:
        return news_store.sanitize_plain_text(candidate, field="title", max_len=news_store.MAX_TITLE_LEN)
    except ValueError:
        return news_store.sanitize_plain_text(fallback, field="title", max_len=news_store.MAX_TITLE_LEN)


def safe_summary(raw: str) -> str:
    """Sanitize and OPSEC-scrub a news_store summary."""
    scrubbed = scrub_opsec_text(strip_html_text(raw), field_path="summary")
    candidate = scrubbed[: news_store.MAX_SUMMARY_LEN]
    try:
        return news_store.sanitize_plain_text(
            candidate,
            field="summary",
            max_len=news_store.MAX_SUMMARY_LEN,
            allow_empty=True,
            multiline=True,
        )
    except ValueError:
        return ""


@dataclass(frozen=True)
class IntakeItem:
    """One normalized item produced by a deterministic collector."""

    event_key: str
    title: str
    link: str
    source: str
    topic: str
    projects: tuple[str, ...]
    urgency: str
    summary: str
    collector: str
    extra_links: tuple[str, ...] = ()
    published_at: datetime | None = None
    matched_categories: tuple[str, ...] = ()
    advisory_ids: tuple[str, ...] = ()
    severity: str = "unknown"
    in_kev: bool = False
    active_exposure: bool = False
    baseline: bool = False
    untrusted_external_data: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_key": self.event_key,
            "title": self.title,
            "link": self.link,
            "source": self.source,
            "topic": self.topic,
            "projects": list(self.projects),
            "urgency": self.urgency,
            "summary": self.summary,
            "collector": self.collector,
            "extra_links": list(self.extra_links),
            "published_at": self.published_at.isoformat().replace("+00:00", "Z") if self.published_at else None,
            "matched_categories": list(self.matched_categories),
            "advisory_ids": list(self.advisory_ids),
            "severity": self.severity,
            "in_kev": self.in_kev,
            "active_exposure": self.active_exposure,
            "baseline": self.baseline,
            "untrusted_external_data": self.untrusted_external_data,
        }


@dataclass(frozen=True)
class TriageVerdict:
    """Structured triage decision for one newly unseen intake item."""

    event_key: str
    impact: ImpactLevel
    affects_us: AffectsUs
    one_line_summary: str
    suggested_action: str
    provider: str
    model: str
    proposal_only: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_key": self.event_key,
            "impact": self.impact,
            "affects_us": self.affects_us,
            "one_line_summary": self.one_line_summary,
            "suggested_action": self.suggested_action,
            "provider": self.provider,
            "model": self.model,
            "proposal_only": self.proposal_only,
        }


@dataclass(frozen=True)
class CollectorResult:
    """Typed output of a single intake collector."""

    collector: str
    status: CollectorStatus
    items: tuple[IntakeItem, ...] = ()
    errors: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "collector": self.collector,
            "status": self.status,
            "item_count": len(self.items),
            "errors": list(self.errors),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ComponentRecord:
    """One programmatically derived stack component and its mapped intake feed."""

    component: str
    source_file: str
    version: str
    ecosystem: str
    feed: str
    mapped: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "component": self.component,
            "source_file": self.source_file,
            "version": self.version,
            "ecosystem": self.ecosystem,
            "feed": self.feed,
            "mapped": self.mapped,
        }

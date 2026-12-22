"""Typed models, enums, and error types for signal handling (slice 1, #3112)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Any

REGISTRY_SCHEMA_VERSION = "signal-registry.v1"

# "stalled" follows the ownership ladder (#3195): owner, deputy, bot helper, then the operator.
SIGNAL_LEVELS = frozenset({"act-now", "this-week", "stalled", "record-only"})
SIGNAL_MODES = frozenset({"observe", "propose", "act"})
SOURCE_KINDS = frozenset({"ledger", "api", "alert", "timer", "watcher", "ui"})
SURFACE_KINDS = frozenset({"route", "alert", "timer", "watcher", "ui_predicate"})
EGRESS_OWNERS = frozenset({"signal-loop", "alertmanager", "existing-watcher"})

OPAQUE_CATEGORIES = frozenset({
    "ops",
    "telemetry",
    "governance",
    "security",
    "backup",
    "auth",
    "certificate",
    "availability",
    "capacity",
    "learner",
    "lost-data",
})

# #2897 Rule 5: never accepted as a known bug.
NON_ACCEPTABLE_CATEGORIES = frozenset({"learner", "security", "lost-data"})

# Neon condition 2: external email must always stay strictly opaque for these categories.
# Slice 1 uses opaque payloads for ALL external notifications by default (AC-05 / Astra C5).
STRICT_OPAQUE_CATEGORIES = frozenset({
    "security",
    "backup",
    "auth",
    "certificate",
    "availability",
    "capacity",
})

# Slice-1 hard blocklist: these signal IDs or handler targets may never run in `act` mode.
SLICE1_FORBIDDEN_ACT_SIGNALS = frozenset({"review-verdict-unrecorded"})
SLICE1_FORBIDDEN_ACT_PREFIXES = (
    "lu_machinery.review.record_cf_verdict",
    "lu_machinery.dispatcher",
    "lu_machinery.dispatch",
)

# Allowlist of handler callables permitted to run in `act` mode (empty in slice 1:
# adding a new automated command requires security-tier review per design §5).
ALLOWED_ACT_HANDLERS: frozenset[str] = frozenset()

LEDGER_EVENTS = frozenset({
    "observed",
    "decided",
    "intent",
    "acted",
    "verified",
    "resolved",
    "escalated",
    "notified",
    "acknowledged",
    "accepted",
    "reopened",
    "refused",
    "ambiguous",
    "circuit_tripped",
    "circuit_reset",
})

PROBLEM_EVENTS = frozenset({
    "opened",
    "triaged",
    "linked_signal",
    "closed",
    "reopened",
})

PROBLEM_GAP_CLASSES = frozenset({
    "no_signal",
    "signal_wrong",
    "nobody_acted",
    "not_delivered",
})

MAX_KNOWN_BUG_REVIEW_DAYS = 90
MAX_MANUAL_REVIEW_DAYS = 90


class SignalError(RuntimeError):
    """Base error for signal registry, ledger, loop, or notification failures."""


class RegistryValidationError(SignalError):
    """Raised when signals.yaml or an overlay fails schema or semantic validation."""


class ClosureGateError(SignalError):
    """Raised when closing an owner-raised problem lacks any mandatory proof."""


class KnownBugRefusedError(SignalError):
    """Raised when accepting a signal as a known bug violates #2897 Rules 4 or 5."""


class LedgerUnavailableError(SignalError):
    """Raised when the PostgreSQL action ledger cannot be reached or written."""


class OpsecRejectionError(SignalError):
    """Raised when text intended for storage fails OPSEC or secret scanning."""


class ReadingStatus(StrEnum):
    """Tri-state detector result: UNKNOWN is never treated as CLEAR."""

    CLEAR = "clear"
    BREACHED = "breached"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class SignalLimits:
    """Bounded rate/retry limits for one signal handler."""

    max_actions_per_hour: int
    cooldown_s: int
    attempts: int


@dataclass(frozen=True)
class HysteresisConfig:
    """Consecutive-tick persistence requirement before opening or escalating a case."""

    min_consecutive_ticks: int = 1


@dataclass(frozen=True)
class FreshnessConfig:
    """Freshness bound for cached reads; missing or stale readings become UNKNOWN."""

    max_age_s: int


@dataclass(frozen=True)
class VerifyConfig:
    """Post-action verification window."""

    clears_within_s: int


@dataclass(frozen=True)
class SurfaceRef:
    """One monitored surface (API route, alert, timer, watcher branch, or UI predicate)."""

    kind: str
    ref: str


@dataclass(frozen=True)
class ExemptSurface:
    """One explicitly exempt surface with a recorded reason."""

    kind: str
    ref: str
    reason: str


@dataclass(frozen=True)
class SignalSpec:
    """One validated entry in lu_machinery/config/signals.yaml."""

    id: str
    source_kind: str
    source_ref: str
    detector: str | None
    level: str
    opaque_category: str
    owner: str
    handler: str
    mode: str
    limits: SignalLimits
    hysteresis: HysteresisConfig
    verify: VerifyConfig
    escalate_after_s: int
    runbook: str
    review_by: date
    egress_owner: str = "signal-loop"
    escalate_owner_immediately: bool = False
    parent: str | None = None
    freshness: FreshnessConfig | None = None
    manual_reason: str | None = None
    learner_visible: bool = False
    security_sensitive: bool = False
    lost_data_risk: bool = False
    threshold_keys: tuple[str, ...] = ()
    surfaces: tuple[SurfaceRef, ...] = ()

    @property
    def manual_handler(self) -> bool:
        return self.handler == "manual"

    @property
    def allows_known_bug_acceptance(self) -> bool:
        if self.learner_visible or self.security_sensitive or self.lost_data_risk:
            return False
        return self.opaque_category not in NON_ACCEPTABLE_CATEGORIES


@dataclass(frozen=True)
class StallLadder:
    """Who hears about a stalled signal after its owner, and how long each of them has."""

    step_s: int
    deputy: str
    cto_deputy: str
    helper: str


@dataclass(frozen=True)
class SignalRegistry:
    """Validated signal registry (packaged base plus optional private overlay)."""

    schema_version: str
    version_sha256: str
    global_mode: str
    max_actions_per_tick: int
    tick_deadline_s: float
    detector_deadline_s: float
    direct_alert_cooldown_s: int
    signals: tuple[SignalSpec, ...]
    exempt_surfaces: tuple[ExemptSurface, ...]
    thresholds: dict[str, Any] = field(default_factory=dict)
    stall_ladder: StallLadder | None = None

    def by_id(self, signal_id: str) -> SignalSpec | None:
        for spec in self.signals:
            if spec.id == signal_id:
                return spec
        return None


@dataclass(frozen=True)
class SignalReading:
    """One subject reading returned by a detector."""

    subject: str
    status: ReadingStatus
    reason_code: str
    evidence_ref: str | None = None
    observed_at: datetime | None = None
    metric_value: float | None = None
    metric_name: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DetectorOutput:
    """Complete output from one detector execution."""

    signal_id: str
    readings: tuple[SignalReading, ...]
    source_unknown: bool = False
    unknown_reason: str | None = None


@dataclass(frozen=True)
class HandlerOutcome:
    """Structured outcome returned by a coded handler."""

    status: str  # "acted" | "proposed" | "refused" | "ambiguous"
    reason_code: str
    evidence_ref: str | None = None
    destination_receipt: str | None = None
    command_proposed: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CaseState:
    """Current state of one signal case reconstructed strictly from driver_state.signal_action."""

    case_id: str
    case_ref: str
    signal_id: str
    subject: str
    occurrence_id: str
    status: str  # "open" | "acknowledged" | "accepted" | "resolved"
    first_observed_at: datetime
    last_event: str
    last_event_at: datetime
    owner: str | None = None
    acknowledged_by: str | None = None
    follow_through_deadline_at: datetime | None = None
    accepted_review_by: date | None = None
    accepted_return_metric: str | None = None
    accepted_return_threshold: float | None = None
    escalation_stage: int = 0
    failed_escalation_attempts: int = 0
    failed_escalation_attempts_by_stage: tuple[tuple[int, int], ...] = ()
    failed_escalation_events: tuple[tuple[int, datetime], ...] = ()
    post_ack_escalated: bool = False
    reopen_cycle_id: int = 0
    action_attempts: int = 0
    failed_verifications: int = 0
    last_acted_at: datetime | None = None
    last_attempt_at: datetime | None = None
    last_notified_at: datetime | None = None
    last_reason_code: str | None = None
    pending_intent_key: str | None = None
    observed_metric_name: str | None = None

    def failed_attempts_for_stage(self, stage: int, *, since: datetime | None = None) -> int:
        if since is not None:
            return sum(1 for stg, ts in self.failed_escalation_events if stg == stage and ts >= since)
        if self.failed_escalation_events:
            return sum(1 for stg, _ts in self.failed_escalation_events if stg == stage)
        for stg, count in self.failed_escalation_attempts_by_stage:
            if stg == stage:
                return count
        return 0


@dataclass(frozen=True)
class CoverageReport:
    """Separate counts of covered, uncovered (manual/unmapped), and exempt surfaces."""

    covered_coded: tuple[SurfaceRef, ...]
    uncovered_manual: tuple[SurfaceRef, ...]
    unmapped: tuple[SurfaceRef, ...]
    exempt: tuple[ExemptSurface, ...]
    unreadable_inputs: tuple[str, ...]
    duplicate_mappings: tuple[str, ...]
    errors: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not (self.unmapped or self.unreadable_inputs or self.duplicate_mappings or self.errors)

    def summary_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "counts": {
                "covered_coded": len(self.covered_coded),
                "uncovered_manual": len(self.uncovered_manual),
                "unmapped": len(self.unmapped),
                "uncovered_total": len(self.uncovered_manual) + len(self.unmapped),
                "exempt": len(self.exempt),
                "unreadable_inputs": len(self.unreadable_inputs),
                "duplicate_mappings": len(self.duplicate_mappings),
                "errors": len(self.errors),
            },
            "unmapped": [{"kind": s.kind, "ref": s.ref} for s in self.unmapped],
            "unreadable_inputs": list(self.unreadable_inputs),
            "duplicate_mappings": list(self.duplicate_mappings),
            "errors": list(self.errors),
        }

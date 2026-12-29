"""Escalation schedules, Fleet Comms delivery, standalone owner email, fail-closed OPSEC egress, and external heartbeat.

AC-05 & Council conditions:
- Escalation uses Fleet Comms (internal) and the standalone operator notification channel (email) only.
- External notifications carry ONLY level, opaque category, random non-sequential case_ref, and UTC time.
- Every external message passes BOTH ``opsec_scan.scan_text`` (with canaries) AND ``secret_redactor.redact_text``;
  any finding, redaction, or scanner error fails closed to the strictly opaque template.
- Operator-only signals (``escalate_owner_immediately=True``) escalate to the owner immediately.
- Stalled work follows the ownership ladder (#3195): owner, deputy, bot helper, then the operator.
- External dead-man heartbeat sends an empty HEAD/GET request with a non-identifying User-Agent and no body.
"""

from __future__ import annotations

import os
import re
import secrets
import smtplib
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from lu_machinery.api.opsec_scan import scan_text
from lu_machinery.config_layer import load_config_data
from lu_machinery.fleet_comms.authority import DURABLE_CTO_RECIPIENT, AuthorityService, AuthorityServiceError
from lu_machinery.fleet_comms.bottleneck_alerts import ALERT_CHANNEL
from lu_machinery.fleet_comms.paths import default_plane_root
from lu_machinery.secret_redactor import redact_text
from lu_machinery.signals.types import OPAQUE_CATEGORIES, SIGNAL_LEVELS, CaseState, SignalSpec, StallLadder

HEARTBEAT_URL_ENV = "LU_SIGNALS_HEARTBEAT_URL"
HEARTBEAT_USER_AGENT = "signal-loop/1"
HEARTBEAT_TIMEOUT_S = 5.0

SMTP_HOST_ENV = "LU_SIGNALS_SMTP_HOST"
SMTP_PORT_ENV = "LU_SIGNALS_SMTP_PORT"
SMTP_USER_ENV = "LU_SIGNALS_SMTP_USER"
SMTP_PASS_ENV = "LU_SIGNALS_SMTP_PASSWORD"
SMTP_FROM_ENV = "LU_SIGNALS_EMAIL_FROM"
SMTP_TO_ENV = "LU_SIGNALS_EMAIL_TO"
SMTP_STARTTLS_ENV = "LU_SIGNALS_SMTP_STARTTLS"

# The bot gateway's own send command. It stores the message in Fleet Comms and wakes the bot.
BOT_SCRIPT_ENV = "LU_SIGNALS_BOT_SCRIPT"
BOT_CONFIG_ENV = "LU_SIGNALS_BOT_CONFIG"
BOT_BODY_MAX_BYTES = 16 * 1024  # not-a-parameter: the gateway refuses a longer message
_BOT_BODY_CUT = "\n(list cut, the rest is in `signals status`)"

_CASE_REF_RE = re.compile(r"^SIG-[0-9A-F]{12}\Z")
_ACT_NOW_CTO_DELAY_S = 600.0
_ACT_NOW_OWNER_DELAY_S = 1800.0
_ACT_NOW_OWNER_REPEAT_S = 2700.0
_ACT_NOW_MISSED_TARGET_S = 3600.0
_THIS_WEEK_CTO_DELAY_S = 86400.0
_THIS_WEEK_OWNER_DELAY_S = 129600.0
_MAX_FAILED_ESCALATION_RETRIES = 3


@dataclass(frozen=True)
class RenderedExternalAlert:
    """Strictly opaque external notification payload after fail-closed dual scanning."""

    subject: str
    body: str
    failed_closed: bool
    fail_reason: str | None = None


@dataclass(frozen=True)
class DeliveryReceipt:
    """Durable or provider acceptance receipt for one notification attempt."""

    ok: bool
    channel: str
    recipient: str
    receipt_id: str | None
    error: str | None = None
    failed_closed: bool = False


@dataclass(frozen=True)
class EscalationDecision:
    """Next escalation action computed from elapsed time since first_observed_at."""

    should_notify: bool
    stage: int
    target: str  # "owner_lane" | "cto" | "deputy" | "helper" | "owner_channel" | "none"
    reason_code: str
    missed_target: bool = False


class FleetNotifier(Protocol):
    """Internal Fleet Comms notification adapter."""

    def send(
        self,
        *,
        recipient: str,
        channel: str,
        body: str,
        idempotency_key: str,
        correlation_id: str,
    ) -> DeliveryReceipt: ...


class OwnerNotifier(Protocol):
    """External operator notification channel adapter (standalone email in slice 1)."""

    def send(
        self,
        *,
        alert: RenderedExternalAlert,
        case_ref: str,
        idempotency_key: str,
    ) -> DeliveryReceipt: ...


def _fmt_utc(ts: datetime) -> str:
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_level_label(level: str) -> str:
    return level.upper().replace("-", " ") if level in SIGNAL_LEVELS else "ACT NOW"


def _safe_category(category: str) -> str:
    return category if category in OPAQUE_CATEGORIES else "ops"


def _safe_case_ref(case_ref: str) -> str:
    return case_ref if _CASE_REF_RE.fullmatch(case_ref) else "SIG-000000000000"


def render_opaque_external_alert(
    *,
    level: str,
    opaque_category: str,
    case_ref: str,
    occurred_at: datetime,
    candidate_subject: str | None = None,
    candidate_body: str | None = None,
    canaries: object = (),
) -> RenderedExternalAlert:
    """Build an external notification and enforce dual OPSEC + secret scanning (fail closed).

    AC-05 & Astra C5: external messages carry ONLY level, opaque category, random non-sequential
    case reference, and UTC timestamp. Any candidate text (or scanner finding/redaction/exception)
    fails closed to the strictly opaque template.
    """
    lvl = _safe_level_label(level)
    cat = _safe_category(opaque_category)
    ref = _safe_case_ref(case_ref)
    stamp = _fmt_utc(occurred_at)

    canonical_subject = f"{lvl} | {cat} | {ref}"
    canonical_body = f"{lvl} | category={cat} | case={ref} | {stamp} | open Monitor"

    subject = candidate_subject if candidate_subject is not None else canonical_subject
    body = candidate_body if candidate_body is not None else canonical_body

    # Reject any non-canonical enrichment outright so signal names/titles/counts never egress.
    if subject != canonical_subject or body != canonical_body:
        return RenderedExternalAlert(
            subject=canonical_subject,
            body=canonical_body,
            failed_closed=True,
            fail_reason="non_opaque_payload_stripped",
        )

    try:
        clean = _clean_email(subject, body, canaries)
    except Exception:
        # Fail closed on any scanner error.
        fallback_subject = f"{lvl} | ops | {ref}"
        fallback_body = f"{lvl} | category=ops | case={ref} | {stamp} | open Monitor"
        return RenderedExternalAlert(
            subject=fallback_subject,
            body=fallback_body,
            failed_closed=True,
            fail_reason="scanner_error",
        )

    if not clean:
        fallback_subject = f"{lvl} | ops | {ref}"
        fallback_body = f"{lvl} | category=ops | case={ref} | {stamp} | open Monitor"
        return RenderedExternalAlert(
            subject=fallback_subject,
            body=fallback_body,
            failed_closed=True,
            fail_reason="opsec_or_secret_finding",
        )

    return RenderedExternalAlert(subject=subject, body=body, failed_closed=False)


def _clean_email(subject: str, body: str, canaries: object = ()) -> bool:
    return all(not scan_text(value, field_path=field, canaries=canaries) and redact_text(value) == value
               for field, value in (("subject", subject), ("body", body)))


def resolve_lane_recipient(owner_lane: str) -> tuple[str, str]:
    """Map a registered lane name to its Fleet Comms ``(channel, recipient)``."""
    if owner_lane in {"cto", "epics"}:
        return "cto", DURABLE_CTO_RECIPIENT
    try:
        lanes_doc = load_config_data("driver_lanes.json")
        if isinstance(lanes_doc, dict):
            for lane in lanes_doc.get("lanes", ()):
                if isinstance(lane, dict) and owner_lane in {lane.get("name"), lane.get("epic")}:
                    sender = lane.get("sender")
                    if isinstance(sender, str) and sender.strip():
                        return ALERT_CHANNEL, sender.strip()
    except Exception:
        pass
    return "cto", DURABLE_CTO_RECIPIENT


def _pick_highest_due_escalation(
    case: CaseState,
    candidates_desc: list[tuple[int, str, str, bool]],
    *,
    retry_since: datetime | None = None,
) -> EscalationDecision:
    """Select the highest currently-due escalation stage with per-stage retry tracking (F10).

    Selecting the highest due stage first guarantees a newly due failover destination
    (for example CTO at 10m, owner email at 30m, or hourly missed-target at 60m+) is
    never suppressed or skipped because an earlier destination exhausted its retries.
    When ``retry_since`` is provided, retry exhaustion is bounded to the current window
    so a temporary delivery outage cannot permanently silence a final escalation stage.
    """
    if not candidates_desc:
        return EscalationDecision(False, case.escalation_stage, "none", "awaiting_next_window")
    stage, target, reason_code, missed_target = candidates_desc[0]
    if case.escalation_stage >= stage:
        return EscalationDecision(False, case.escalation_stage, "none", "awaiting_next_window")
    if case.failed_attempts_for_stage(stage, since=retry_since) < _MAX_FAILED_ESCALATION_RETRIES:
        return EscalationDecision(True, stage, target, reason_code, missed_target=missed_target)
    return EscalationDecision(False, case.escalation_stage, "none", "stage_retries_exhausted")


def evaluate_escalation(
    *,
    spec: SignalSpec,
    case: CaseState,
    now: datetime,
) -> EscalationDecision:
    """Compute whether ``case`` should escalate now based on elapsed time since first_observed_at.

    Provider acceptance (``notified``) never stops escalation. Only authenticated ``acknowledged``
    (before its follow-through deadline), ``accepted``, or ``resolved`` pauses escalation.
    """
    if spec.level == "record-only":
        return EscalationDecision(False, case.escalation_stage, "none", "record_only")
    if case.status == "resolved":
        return EscalationDecision(False, case.escalation_stage, "none", "already_resolved")
    if case.status == "accepted":
        return EscalationDecision(False, case.escalation_stage, "none", "known_bug_accepted")

    elapsed_s = max(0.0, (now - case.first_observed_at).total_seconds())

    if case.status == "acknowledged":
        if case.follow_through_deadline_at is not None and now < case.follow_through_deadline_at:
            return EscalationDecision(False, case.escalation_stage, "none", "acknowledged_within_deadline")
        # Follow-through deadline expired without resolution -> escalate to owner/CTO with bounded retry windows.
        missed = spec.level == "act-now" and elapsed_s >= _ACT_NOW_MISSED_TARGET_S
        if missed:
            base = 3 if spec.escalate_owner_immediately else 5
            hour_bucket = int((elapsed_s - _ACT_NOW_MISSED_TARGET_S) // 3600)
            next_stage = max(case.escalation_stage + 1, base + hour_bucket) if not case.post_ack_escalated else base + hour_bucket
            retry_since = case.first_observed_at + timedelta(seconds=_ACT_NOW_MISSED_TARGET_S + hour_bucket * 3600)
            return _pick_highest_due_escalation(
                case,
                [(next_stage, "owner_channel", "ack_follow_through_expired", True)],
                retry_since=retry_since,
            )
        if case.post_ack_escalated:
            return EscalationDecision(False, case.escalation_stage, "none", "awaiting_next_window")
        anchor = case.follow_through_deadline_at or case.first_observed_at
        window_s = 3600 if spec.level == "act-now" else 86400
        bucket = int(max(0.0, (now - anchor).total_seconds()) // window_s)
        retry_since = anchor + timedelta(seconds=bucket * window_s)
        next_stage = max(case.escalation_stage + 1, 3)
        target = "owner_channel" if spec.level == "act-now" else "cto"
        return _pick_highest_due_escalation(
            case,
            [(next_stage, target, "ack_follow_through_expired", False)],
            retry_since=retry_since,
        )

    if spec.level == "act-now":
        # AC-07 & Neon C5: operator-only signals bypass the 10m CTO hop and page owner immediately.
        if spec.escalate_owner_immediately:
            due: list[tuple[int, str, str, bool]] = []
            if elapsed_s >= _ACT_NOW_MISSED_TARGET_S:
                expected_hourly_stage = 3 + int((elapsed_s - _ACT_NOW_MISSED_TARGET_S) // 3600)
                due.append((expected_hourly_stage, "owner_channel", "act_now_missed_1h_target", True))
            if elapsed_s >= _ACT_NOW_OWNER_REPEAT_S:
                due.append((2, "owner_channel", "operator_repeat_45m", False))
            due.append((1, "owner_channel", "operator_immediate_escalation", False))
            return _pick_highest_due_escalation(case, due)

        # Standard act-now ladder: 0m owner lane -> 10m CTO -> 30m owner -> 45m owner -> 60m+ hourly missed target.
        due = []
        if elapsed_s >= _ACT_NOW_MISSED_TARGET_S:
            expected_hourly_stage = 5 + int((elapsed_s - _ACT_NOW_MISSED_TARGET_S) // 3600)
            due.append((expected_hourly_stage, "owner_channel", "act_now_missed_1h_target", True))
        if elapsed_s >= _ACT_NOW_OWNER_REPEAT_S:
            due.append((4, "owner_channel", "act_now_repeat_owner_45m", False))
        if elapsed_s >= _ACT_NOW_OWNER_DELAY_S:
            due.append((3, "owner_channel", "act_now_escalate_owner_30m", False))
        if elapsed_s >= _ACT_NOW_CTO_DELAY_S:
            due.append((2, "cto", "act_now_escalate_cto_10m", False))
        due.append((1, "owner_lane", "act_now_initial_lane", False))
        return _pick_highest_due_escalation(case, due)

    # this-week ladder: escalate_after_s -> owner lane -> 1 day -> CTO -> 36h -> owner channel
    # (final stage refreshes its bounded retry budget at each subsequent daily escalation window).
    due = []
    retry_since_tw: datetime | None = None
    if elapsed_s >= _THIS_WEEK_OWNER_DELAY_S:
        due.append((3, "owner_channel", "this_week_escalate_owner", False))
        day_num = int(elapsed_s // 86400)
        retry_since_tw = max(
            case.first_observed_at + timedelta(seconds=_THIS_WEEK_OWNER_DELAY_S),
            case.first_observed_at + timedelta(days=day_num),
        )
    if elapsed_s >= _THIS_WEEK_CTO_DELAY_S:
        due.append((2, "cto", "this_week_escalate_cto_1d", False))
    if elapsed_s >= spec.escalate_after_s:
        due.append((1, "owner_lane", "this_week_escalate_lane", False))
    return _pick_highest_due_escalation(case, due, retry_since=retry_since_tw)


_STALL_STEPS = (
    ("owner_lane", "stall_owner"),
    ("deputy", "stall_deputy"),
    ("helper", "stall_helper"),
    ("owner_channel", "stall_operator"),
)


def evaluate_stall(*, spec: SignalSpec, case: CaseState, ladder: StallLadder, now: datetime) -> EscalationDecision:
    """The next step of the ownership ladder, one step at a time and never out of order.

    A step is due ``step_s`` after the previous one was delivered, so a loop that was down still tells
    the owner first. A step nobody can receive is passed over once its retries are spent, except the
    operator's: that one is tried again in every later ``step_s`` window. An acknowledgement holds the
    ladder until its deadline.
    """
    def wait(reason: str) -> EscalationDecision:
        return EscalationDecision(False, case.escalation_stage, "none", reason)

    if case.status in {"resolved", "accepted"}:
        return wait(f"already_{case.status}")
    if case.escalation_stage == 0 or case.last_notified_at is None:
        due_at = case.first_observed_at + timedelta(seconds=spec.escalate_after_s)
    else:
        due_at = case.last_notified_at + timedelta(seconds=ladder.step_s)
    if case.status == "acknowledged" and case.follow_through_deadline_at is not None:
        due_at = max(due_at, case.follow_through_deadline_at)
    if now < due_at:
        return wait("awaiting_next_window")
    for stage, (target, reason_code) in enumerate(_STALL_STEPS, start=1):
        if stage <= case.escalation_stage:
            continue
        since = now - timedelta(seconds=ladder.step_s) if stage == len(_STALL_STEPS) else None
        if case.failed_attempts_for_stage(stage, since=since) < _MAX_FAILED_ESCALATION_RETRIES:
            return EscalationDecision(True, stage, target, reason_code)
    return wait("ladder_complete")


class HelperNotifier(Protocol):
    """Delivery to the off-server bot helper."""

    def send(self, *, bot: str, body: str, idempotency_key: str, timeout_s: float) -> DeliveryReceipt: ...


class BotGatewayNotifier:
    """Send to a bot through the host's bot gateway, which also wakes it. Private paths come from the environment."""

    def send(self, *, bot: str, body: str, idempotency_key: str, timeout_s: float) -> DeliveryReceipt:
        script = os.environ.get(BOT_SCRIPT_ENV, "").strip()
        config = os.environ.get(BOT_CONFIG_ENV, "").strip()
        error: str | None = None
        if len(body.encode()) > BOT_BODY_MAX_BYTES:
            room = BOT_BODY_MAX_BYTES - len(_BOT_BODY_CUT)
            body = body.encode()[:room].decode(errors="ignore").rpartition("\n")[0] + _BOT_BODY_CUT
        if not script or not config:
            error = "bot_gateway_unconfigured"
        else:
            try:
                # The host's own unit sets both paths; no message content reaches the argument list or a shell.
                done = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                    [  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-tainted-env-args
                        sys.executable, "-I", script, "--config", config, "send", "--bot", bot,
                        "--idempotency-key", idempotency_key,
                    ],
                    input=body, text=True, capture_output=True, timeout=timeout_s, check=False,
                )
                # Its output can name private paths, so only the exit status is kept.
                error = None if done.returncode == 0 else f"bot_gateway_exit:{done.returncode}"
            except (OSError, subprocess.SubprocessError) as exc:
                error = f"bot_gateway_error:{type(exc).__name__}"
        return DeliveryReceipt(
            ok=error is None, channel="bot-gateway", recipient=bot,  # not-a-parameter: receipt label
            receipt_id=f"bot:{idempotency_key}" if error is None else None, error=error,
        )


class FleetCommsNotifier:
    """Durable Fleet Comms publisher using AuthorityService."""

    def __init__(self, *, sender: str = "signal-loop", plane_root: Path | None = None) -> None:
        self._sender = sender
        self._plane_root = plane_root

    def send(
        self,
        *,
        recipient: str,
        channel: str,
        body: str,
        idempotency_key: str,
        correlation_id: str,
    ) -> DeliveryReceipt:
        try:
            root = self._plane_root if self._plane_root is not None else default_plane_root()
            with AuthorityService(root=root) as service:
                # A lane has an explicit recipient even on planes without the generic channel.
                destination: str | None = channel
                if channel == ALERT_CHANNEL:
                    try:
                        service.get_channel(channel)
                    except AuthorityServiceError as exc:
                        if str(exc) != "channel_not_found":
                            raise
                        destination = None

                def publish(target: str | None):
                    return service.publish_message(
                        sender=self._sender,
                        body=body,
                        channel=target,
                        recipients=(recipient,),
                        kind="system",
                        correlation_id=correlation_id,
                        idempotency_key=idempotency_key,
                        provenance={"Agent": self._sender, "Source": "signals", "Via": "fleet-comms"},
                    )

                try:
                    res = publish(destination)
                except AuthorityServiceError as exc:
                    if destination != ALERT_CHANNEL or str(exc) != "idempotency_key_reused_with_different_payload":
                        raise
                    # The channel may have appeared since a direct send. The same key still
                    # requires the authority to match the original recipient, body and correlation.
                    destination = None
                    res = publish(destination)
            msg_id = str(res.message_id or "")
            return DeliveryReceipt(
                ok=bool(msg_id),
                channel=f"fleet-comms:{destination or 'direct'}",
                recipient=recipient,
                receipt_id=msg_id or None,
                error=None if msg_id else "missing_message_id",
            )
        except Exception as exc:
            return DeliveryReceipt(
                ok=False,
                channel=f"fleet-comms:{channel}",
                recipient=recipient,
                receipt_id=None,
                error=f"fleet_comms_error:{type(exc).__name__}",
            )


class StandaloneEmailNotifier:
    """Standalone SMTP operator email sender with zero model, session, or Monitor dependency.

    Configured strictly via private environment variables; never commits addresses or credentials.
    """

    def __init__(
        self,
        *,
        host: str | None = None,
        port: int | None = None,
        username: str | None = None,
        password: str | None = None,
        mail_from: str | None = None,
        mail_to: str | None = None,
        use_starttls: bool | None = None,
        timeout_s: float = 10.0,
    ) -> None:
        self._host = (host if host is not None else os.environ.get(SMTP_HOST_ENV, "")).strip()
        raw_port = str(port) if port is not None else os.environ.get(SMTP_PORT_ENV, "587")
        try:
            self._port = int(raw_port)
        except ValueError:
            self._port = 587
        self._username = (username if username is not None else os.environ.get(SMTP_USER_ENV, "")).strip()
        self._password = password if password is not None else os.environ.get(SMTP_PASS_ENV, "")
        self._mail_from = (mail_from if mail_from is not None else os.environ.get(SMTP_FROM_ENV, "")).strip()
        self._mail_to = (mail_to if mail_to is not None else os.environ.get(SMTP_TO_ENV, "")).strip()
        if use_starttls is not None:
            self._use_starttls = use_starttls
        else:
            self._use_starttls = os.environ.get(SMTP_STARTTLS_ENV, "1").strip().lower() not in {"0", "false", "no"}
        self._timeout_s = timeout_s

    def is_configured(self) -> bool:
        return bool(self._host and self._mail_from and self._mail_to)

    def send_sign_in(
        self, *, account: str, server: str, since: datetime, hours: int | None, renewal: bool, key: str,
    ) -> DeliveryReceipt:
        """The sign-in watch supplies only page labels and dates. Never forward the inbox text or probe output."""
        refused = DeliveryReceipt(False, "owner-email", "owner", None, "sign_in_email_blocked", failed_closed=True)
        if account not in {"Claude a", "Claude b", "Codex a", "Codex b"} or not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", server):
            return refused
        subject = f"Action required: {account} sign-in on {server}"
        if hours is None:
            issue = "The renewal has needed attention" if renewal else "The sign-in has been unavailable"
            action = ("Check the renewal timer and arrange a new sign-in before the end." if renewal
                      else "Please sign in again on this server.")
            detail = f"{issue} since {_fmt_utc(since)}."
        else:
            access = renewal and account.startswith("Claude")
            what = "The eight-hour access" if access else "The sign-in"
            end = _fmt_utc(since + timedelta(hours=hours))
            detail = f"{what} ends at {end}. It has been within {hours} hours of expiry since {_fmt_utc(since)}."
            action = "Check the renewal timer." if access else "Check the renewal timer and sign in before the end."
        body = f"{account} on server {server}.\n{detail}\n{action}"
        return self.send(alert=RenderedExternalAlert(subject, body, failed_closed=False),
                         case_ref=f"SIG-{secrets.token_hex(6).upper()}", idempotency_key=key)

    def send(
        self,
        *,
        alert: RenderedExternalAlert,
        case_ref: str,
        idempotency_key: str,
    ) -> DeliveryReceipt:
        if not self.is_configured():
            return DeliveryReceipt(
                ok=False,
                channel="owner-email",
                recipient="owner",
                receipt_id=None,
                error="owner_email_unconfigured",
                failed_closed=alert.failed_closed,
            )
        if self._username and not self._use_starttls:
            # F4: refuse authenticated SMTP over unverified plaintext transport.
            return DeliveryReceipt(
                ok=False,
                channel="owner-email",
                recipient="owner",
                receipt_id=None,
                error="smtp_auth_requires_tls",
                failed_closed=alert.failed_closed,
            )
        # F3: emit strictly opaque allowlisted headers only (never include internal idempotency/case_id).
        sending = False
        refused = None
        try:
            # Opaque fallbacks already removed the candidate text. Screen other payloads at egress.
            if not alert.failed_closed and not _clean_email(alert.subject, alert.body):
                return DeliveryReceipt(False, "owner-email", "owner", None, "email_blocked", failed_closed=True)
            msg = EmailMessage()
            msg["Subject"] = alert.subject
            msg["From"] = self._mail_from
            msg["To"] = self._mail_to
            msg["X-Signal-Case-Ref"] = _safe_case_ref(case_ref)
            msg.set_content(alert.body)
            with smtplib.SMTP(self._host, self._port, timeout=self._timeout_s) as smtp:
                if self._use_starttls:
                    tls_context = ssl.create_default_context()
                    smtp.starttls(context=tls_context)
                if self._username:
                    smtp.login(self._username, self._password)
                sending = True
                refused = smtp.send_message(msg)
        except Exception as exc:
            # A failed QUIT cannot undo a DATA receipt. A lost DATA reply is ambiguous.
            if refused is None:
                error = f"smtp_error:{type(exc).__name__}"
                if sending and not isinstance(exc, (smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused)):
                    error = "smtp_unconfirmed"
                return DeliveryReceipt(
                    ok=False,
                    channel="owner-email",
                    recipient="owner",
                    receipt_id=None,
                    error=error,
                    failed_closed=alert.failed_closed,
                )
        if refused:
            return DeliveryReceipt(
                ok=False,
                channel="owner-email",
                recipient="owner",
                receipt_id=None,
                error="smtp_recipient_refused",
                failed_closed=alert.failed_closed,
            )
        return DeliveryReceipt(
            ok=True,
            channel="owner-email",
            recipient="owner",
            receipt_id=f"email:{idempotency_key[:40]}",
            failed_closed=alert.failed_closed,
        )


def ping_external_heartbeat(
    *,
    url: str | None = None,
    method: str = "HEAD",
    timeout_s: float = HEARTBEAT_TIMEOUT_S,
    deadline_monotonic: float | None = None,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> tuple[bool, str]:
    """Send an empty GET/HEAD ping to the configured external dead-man heartbeat (AC-07, Neon C5).

    Never sends a POST body, never includes logs or identifying headers, and never returns
    the secret URL in status or error messages.
    """
    target = (url if url is not None else os.environ.get(HEARTBEAT_URL_ENV, "")).strip()
    if not target:
        return False, "heartbeat_unconfigured"
    if method.upper() not in {"HEAD", "GET"}:
        return False, "heartbeat_method_forbidden"
    parsed = urlsplit(target)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return False, "heartbeat_url_invalid"

    effective_timeout = timeout_s
    if deadline_monotonic is not None:
        remaining = deadline_monotonic - monotonic_fn()
        if remaining <= 0:
            return False, "heartbeat_deadline_exceeded"
        effective_timeout = min(timeout_s, remaining)
    if effective_timeout <= 0:
        return False, "heartbeat_deadline_exceeded"

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req: object, fp: object, code: int, msg: str, headers: object, newurl: str) -> None:
            return None

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirect(),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
    )
    req = urllib.request.Request(
        target,
        method=method.upper(),
        headers={"User-Agent": HEARTBEAT_USER_AGENT},
    )
    # F6: recheck remaining deadline immediately before issuing network I/O so TLS/opener setup
    # cannot push a HEAD/GET request past the tick deadline.
    if deadline_monotonic is not None:
        remaining_before_open = deadline_monotonic - monotonic_fn()
        if remaining_before_open <= 0:
            return False, "heartbeat_deadline_exceeded"
        effective_timeout = min(timeout_s, remaining_before_open)
    try:
        with opener.open(req, timeout=effective_timeout) as resp:
            status = int(getattr(resp, "status", 200))
            if deadline_monotonic is not None and monotonic_fn() > deadline_monotonic:
                return False, "heartbeat_deadline_exceeded"
            if 200 <= status < 300:
                return True, f"heartbeat_ok:{status}"
            return False, f"heartbeat_http_{status}"
    except urllib.error.HTTPError as exc:
        return False, f"heartbeat_http_{exc.code}"
    except Exception as exc:
        return False, f"heartbeat_error:{type(exc).__name__}"

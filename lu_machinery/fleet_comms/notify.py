"""Worker silence notices and screened owner email for sign-in and session alerts."""

from __future__ import annotations

import os
import re
import secrets
import smtplib
import ssl
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

from lu_machinery.api.opsec_scan import scan_text
from lu_machinery.fleet_comms.authority import AuthorityService, AuthorityServiceError
from lu_machinery.fleet_comms.bottleneck_alerts import ALERT_CHANNEL
from lu_machinery.fleet_comms.paths import default_plane_root
from lu_machinery.secret_redactor import redact_text

SMTP_HOST_ENV = "LU_SIGNALS_SMTP_HOST"
SMTP_PORT_ENV = "LU_SIGNALS_SMTP_PORT"
SMTP_USER_ENV = "LU_SIGNALS_SMTP_USER"
SMTP_PASS_ENV = "LU_SIGNALS_SMTP_PASSWORD"
SMTP_FROM_ENV = "LU_SIGNALS_EMAIL_FROM"
SMTP_TO_ENV = "LU_SIGNALS_EMAIL_TO"
SMTP_STARTTLS_ENV = "LU_SIGNALS_SMTP_STARTTLS"

_CASE_REF_RE = re.compile(r"^SIG-[0-9A-F]{12}\Z")


@dataclass(frozen=True)
class RenderedExternalAlert:
    """Subject and body to screen before sending owner email."""

    subject: str
    body: str


@dataclass(frozen=True)
class DeliveryReceipt:
    """Durable or provider acceptance receipt for one notification attempt."""

    ok: bool
    channel: str
    recipient: str
    receipt_id: str | None
    error: str | None = None
    failed_closed: bool = False


def _fmt_utc(ts: datetime) -> str:
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_case_ref(case_ref: str) -> str:
    return case_ref if _CASE_REF_RE.fullmatch(case_ref) else "SIG-000000000000"


def _clean_email(subject: str, body: str) -> bool:
    return all(not scan_text(value, field_path=field) and redact_text(value) == value
               for field, value in (("subject", subject), ("body", body)))


class FleetCommsNotifier:
    """Durable Fleet Comms publisher using AuthorityService."""

    # Keep the sender and provenance stable for retries of existing deliveries.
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
        except Exception as exc:  # noqa: BLE001, RUF100 - all provider failures must return sanitized receipts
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
        return self.send(alert=RenderedExternalAlert(subject, body),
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
            )
        if self._username and not self._use_starttls:
            # F4: refuse authenticated SMTP over unverified plaintext transport.
            return DeliveryReceipt(
                ok=False,
                channel="owner-email",
                recipient="owner",
                receipt_id=None,
                error="smtp_auth_requires_tls",
            )
        # F3: emit strictly opaque allowlisted headers only (never include internal idempotency/case_id).
        sending = False
        refused = None
        try:
            if not _clean_email(alert.subject, alert.body):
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
        except Exception as exc:  # noqa: BLE001, RUF100 - all provider failures must return sanitized receipts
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
                )
        if refused:
            return DeliveryReceipt(
                ok=False,
                channel="owner-email",
                recipient="owner",
                receipt_id=None,
                error="smtp_recipient_refused",
            )
        return DeliveryReceipt(
            ok=True,
            channel="owner-email",
            recipient="owner",
            receipt_id=f"email:{idempotency_key[:40]}",
        )

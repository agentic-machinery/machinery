"""Deterministic propose-mode signal handler (AC-02, AC-04, AC-05).

Never runs shell interpolation from alert text, never spawns dispatches, and never publishes
review verdicts. Builds a fixed, typed remediation proposal and delivers it to the owning
lane via Fleet Comms with an idempotency key bound to ``(case_id, operation_key)``.
"""

from __future__ import annotations

from lu_machinery.signals.notify import FleetNotifier, resolve_lane_recipient
from lu_machinery.signals.types import (
    CaseState,
    HandlerOutcome,
    SignalReading,
    SignalSpec,
)

# Fixed, typed proposal commands per signal ID (never constructed from untrusted alert text).
_PROPOSED_COMMANDS: dict[str, str] = {
    "retro-decisions-overdue": (
        ".venv/bin/python -I -m lu_machinery.retro_ledger validate docs/cto/retros --as-of <YYYY-MM-DD>"
    ),
    "telemetry-completeness": (
        ".venv/bin/python -I -m lu_machinery.telemetry.query process-report"
    ),
    "operator-cli-signed-out": (
        "Operator action required: re-authenticate the signed-out CLI tool via the private host procedure."
    ),
    "review-verdict-unrecorded": (
        "Author lane action required: inspect finished review task and run record_cf_verdict after head verification."
    ),
    "monitor-api-unhealthy": (
        "Infrastructure lane action required: inspect Monitor service health and restore /api/health."
    ),
}


def propose_lane_action(
    *,
    spec: SignalSpec,
    case: CaseState,
    reading: SignalReading,
    operation_key: str,
    fleet_notifier: FleetNotifier,
) -> HandlerOutcome:
    """Propose a bounded remediation to the owning lane through Fleet Comms (idempotent)."""
    channel, recipient = resolve_lane_recipient(spec.owner)
    proposed_cmd = _PROPOSED_COMMANDS.get(
        spec.id,
        f"Inspect signal {spec.id} (case {case.case_ref}) per runbook {spec.runbook}.",
    )
    body = (
        f"[signal:{spec.id}] case={case.case_ref} level={spec.level} owner={spec.owner} "
        f"subject={case.subject} reason={reading.reason_code}\n"
        f"Runbook: {spec.runbook}\n"
        f"Proposed next step: {proposed_cmd}\n"
        f"Acknowledge: .venv/bin/python -I -m lu_machinery.signals ack --case-id {case.case_id} "
        "--actor <lane> --deadline <ISO-UTC> --reason lane_triage"
    )
    receipt = fleet_notifier.send(
        recipient=recipient,
        channel=channel,
        body=body,
        idempotency_key=f"signal-propose:{operation_key}",
        correlation_id=f"signal:{case.case_id}",
    )
    if not receipt.ok:
        return HandlerOutcome(
            status="refused",
            reason_code="propose_delivery_failed",
            evidence_ref=receipt.error,
            metadata={"channel": receipt.channel, "recipient": receipt.recipient},
        )
    return HandlerOutcome(
        status="acted",
        reason_code="proposal_sent",
        evidence_ref=receipt.receipt_id,
        destination_receipt=receipt.receipt_id,
        command_proposed=proposed_cmd,
        metadata={
            "mode": "propose",
            "channel": receipt.channel,
            "recipient": receipt.recipient,
            "owner": spec.owner,
        },
    )

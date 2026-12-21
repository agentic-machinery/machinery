"""CLI for signal handling slice 1: registry validation, tick loop, ack/accept, circuit-reset, and problem gate."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from lu_machinery.signals.coverage import audit_coverage
from lu_machinery.signals.ledger import (
    accept_known_bug,
    acknowledge_case,
    close_problem,
    connect_ledger,
    list_open_cases,
    list_problems,
    open_problem,
    reset_circuit,
)
from lu_machinery.signals.loop import run_tick
from lu_machinery.signals.registry import load_registry
from lu_machinery.signals.types import SignalError

_EPILOG = """\
Examples:
  .venv/bin/python -I -m lu_machinery.signals validate --json
  .venv/bin/python -I -m lu_machinery.signals tick --observe-only --json
  .venv/bin/python -I -m lu_machinery.signals status --json
  .venv/bin/python -I -m lu_machinery.signals ack --case-id <id> --actor <lane> --deadline 2026-12-22T00:00:00Z --reason lane_triage
  .venv/bin/python -I -m lu_machinery.signals accept --case-id <id> --signal-id <sig> --actor <lane> --owner <lane> --review-by 2027-02-01 --workaround "<text>" --return-metric <m> --return-threshold 0.10
  .venv/bin/python -I -m lu_machinery.signals problem add --summary "<neutral summary>" --owner cto --gap-class no_signal --actor cto
  .venv/bin/python -I -m lu_machinery.signals problem close --problem-id <id> --signal-id <sig> --cause-fix <ref> --replay-test <ref> --control-check <ref> --action-ledger-id <n> --actor cto

Inputs: lu_machinery/config/signals.yaml (via config_layer), optional --overlay, LU_DRIVER_STATE_DSN for DB commands,
  LU_SIGNALS_HEARTBEAT_URL / LU_SIGNALS_SMTP_* for optional external egress.
Outputs: JSON (--json) or plain status lines on stdout; structured errors on stderr.
Exit codes: 0 success; 1 validation, gate, or runtime failure; 2 invalid arguments.
Related: docs/runbooks/signals.md; docs/research/signal-handling-design-2026-12-20.md; #3112; #2897.
"""


def _parse_iso_utc(raw: str) -> datetime:
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an ISO-8601 UTC timestamp") from exc
    if dt.tzinfo is None:
        raise argparse.ArgumentTypeError("timestamp must include timezone")
    return dt.astimezone(UTC)


def _parse_iso_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a YYYY-MM-DD date") from exc


def _emit(payload: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    elif isinstance(payload, dict):
        for key, value in payload.items():
            print(f"{key}: {value}")
    else:
        print(payload)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lu_machinery.signals",
        description="Signal registry validation, bounded 5-minute handler loop, action ledger and problem gate.",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_val = sub.add_parser("validate", help="Validate signals.yaml schema, imports, runbooks, and surface coverage.")
    p_val.add_argument("--registry", type=Path, default=None, help="Explicit signals.yaml path (default: config_layer).")
    p_val.add_argument("--overlay", type=Path, default=None, help="Optional private overlay YAML path.")
    p_val.add_argument("--repo-root", type=Path, default=None, help="Repository checkout root for runbook/fixture checks.")
    p_val.add_argument("--private-rule", type=Path, action="append", default=[], help="Optional private alert rule YAML.")
    p_val.add_argument("--json", action="store_true", help="Emit JSON summary.")

    p_tick = sub.add_parser("tick", help="Run one bounded single-flight signal tick.")
    p_tick.add_argument("--overlay", type=Path, default=None, help="Optional private overlay YAML path.")
    p_tick.add_argument("--observe-only", action="store_true", help="Force observe-only mode (no actions/notifications).")
    p_tick.add_argument("--json", action="store_true", help="Emit JSON summary.")

    p_status = sub.add_parser("status", help="Show open signal cases reconstructed from driver_state.signal_action.")
    p_status.add_argument("--signal-id", default=None, help="Filter by signal ID.")
    p_status.add_argument("--json", action="store_true", help="Emit JSON summary.")

    p_ack = sub.add_parser("ack", help="Record an authenticated case acknowledgement with a follow-through deadline.")
    p_ack.add_argument("--case-id", required=True)
    p_ack.add_argument("--actor", required=True)
    p_ack.add_argument("--deadline", required=True, type=_parse_iso_utc)
    p_ack.add_argument("--reason", default="operator_ack")
    p_ack.add_argument("--evidence", default=None)
    p_ack.add_argument("--overlay", type=Path, default=None)
    p_ack.add_argument("--json", action="store_true")

    p_acc = sub.add_parser("accept", help="Accept a case as a known bug (#2897 Rules 4 & 5 enforced).")
    p_acc.add_argument("--case-id", required=True)
    p_acc.add_argument("--signal-id", required=True)
    p_acc.add_argument("--actor", required=True)
    p_acc.add_argument("--owner", required=True)
    p_acc.add_argument("--review-by", required=True, type=_parse_iso_date)
    p_acc.add_argument("--workaround", required=True)
    p_acc.add_argument("--return-metric", required=True)
    p_acc.add_argument("--return-threshold", required=True, type=float)
    p_acc.add_argument("--reason", default="known_bug_accepted")
    p_acc.add_argument("--evidence", default=None)
    p_acc.add_argument("--overlay", type=Path, default=None)
    p_acc.add_argument("--json", action="store_true")

    p_rst = sub.add_parser("circuit-reset", help="Reset a tripped per-signal circuit breaker.")
    p_rst.add_argument("--signal-id", required=True)
    p_rst.add_argument("--actor", required=True)
    p_rst.add_argument("--reason", default="owner_circuit_reset")
    p_rst.add_argument("--evidence", default=None)
    p_rst.add_argument("--overlay", type=Path, default=None)
    p_rst.add_argument("--json", action="store_true")

    p_prob = sub.add_parser("problem", help="Manage owner-raised problems and enforce the no-exception closure gate.")
    prob_sub = p_prob.add_subparsers(dest="problem_cmd", required=True)

    p_padd = prob_sub.add_parser("add", help="Open a new owner-raised problem (OPSEC and secret scanned).")
    p_padd.add_argument("--summary", required=True)
    p_padd.add_argument("--owner", required=True)
    p_padd.add_argument("--gap-class", required=True, choices=("no_signal", "signal_wrong", "nobody_acted", "not_delivered"))
    p_padd.add_argument("--actor", required=True)
    p_padd.add_argument("--signal-id", default=None)
    p_padd.add_argument("--json", action="store_true")

    p_pclose = prob_sub.add_parser("close", help="Close an owner-raised problem with mandatory detector+handler+ledger proof.")
    p_pclose.add_argument("--problem-id", required=True)
    p_pclose.add_argument("--signal-id", required=True)
    p_pclose.add_argument("--cause-fix", required=True)
    p_pclose.add_argument("--replay-test", required=True)
    p_pclose.add_argument("--control-check", required=True)
    p_pclose.add_argument("--action-ledger-id", required=True, type=int)
    p_pclose.add_argument("--actor", required=True)
    p_pclose.add_argument("--overlay", type=Path, default=None)
    p_pclose.add_argument("--json", action="store_true")

    p_plist = prob_sub.add_parser("list", help="List owner-raised problems.")
    p_plist.add_argument("--json", action="store_true")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "validate":
            reg = load_registry(
                registry_path=args.registry,
                overlay_path=args.overlay,
                repo_root=args.repo_root,
                check_runbooks=True,
            )
            report = audit_coverage(reg, repo_root=args.repo_root, private_rule_files=tuple(args.private_rule))
            payload = {
                "registry_version": reg.version_sha256,
                "signals_count": len(reg.signals),
                "coverage": report.summary_dict(),
            }
            _emit(payload, as_json=args.json)
            return 0 if report.ok else 1

        if args.command == "tick":
            reg = load_registry(overlay_path=args.overlay, check_runbooks=False)
            summary = run_tick(reg, observe_only=args.observe_only)
            _emit(summary.to_dict(), as_json=args.json)
            return 0 if summary.status in {"ok", "already_running"} else 1

        if args.command == "status":
            with connect_ledger() as conn:
                cases = list_open_cases(conn, signal_id=args.signal_id)
            rows = [
                {
                    "case_id": c.case_id,
                    "case_ref": c.case_ref,
                    "signal_id": c.signal_id,
                    "subject": c.subject,
                    "status": c.status,
                    "owner": c.owner,
                    "first_observed_at": c.first_observed_at.isoformat(),
                    "last_event": c.last_event,
                    "escalation_stage": c.escalation_stage,
                }
                for c in cases
            ]
            _emit({"open_cases": rows, "count": len(rows)}, as_json=args.json)
            return 0

        if args.command == "ack":
            reg = load_registry(overlay_path=args.overlay, check_runbooks=False)
            with connect_ledger() as conn:
                row_id = acknowledge_case(
                    conn,
                    case_id=args.case_id,
                    actor=args.actor,
                    follow_through_deadline_at=args.deadline,
                    registry_version=reg.version_sha256,
                    reason_code=args.reason,
                    evidence_ref=args.evidence,
                )
                conn.commit()
            _emit({"status": "acknowledged", "case_id": args.case_id, "ledger_id": row_id}, as_json=args.json)
            return 0

        if args.command == "accept":
            reg = load_registry(overlay_path=args.overlay, check_runbooks=False)
            spec = reg.by_id(args.signal_id)
            if spec is None:
                raise SignalError(f"unknown signal_id: {args.signal_id!r}")
            with connect_ledger() as conn:
                row_id = accept_known_bug(
                    conn,
                    case_id=args.case_id,
                    spec=spec,
                    actor=args.actor,
                    owner=args.owner,
                    workaround=args.workaround,
                    review_by=args.review_by,
                    return_metric=args.return_metric,
                    return_threshold=args.return_threshold,
                    registry_version=reg.version_sha256,
                    reason_code=args.reason,
                    evidence_ref=args.evidence,
                )
                conn.commit()
            _emit({"status": "accepted", "case_id": args.case_id, "ledger_id": row_id}, as_json=args.json)
            return 0

        if args.command == "circuit-reset":
            reg = load_registry(overlay_path=args.overlay, check_runbooks=False)
            spec = reg.by_id(args.signal_id)
            if spec is None:
                raise SignalError(f"unknown signal_id: {args.signal_id!r}")
            with connect_ledger() as conn:
                row_id = reset_circuit(
                    conn,
                    spec=spec,
                    actor=args.actor,
                    registry_version=reg.version_sha256,
                    reason_code=args.reason,
                    evidence_ref=args.evidence,
                )
                conn.commit()
            _emit({"status": "circuit_reset", "signal_id": args.signal_id, "ledger_id": row_id}, as_json=args.json)
            return 0

        if args.command == "problem":
            if args.problem_cmd == "add":
                with connect_ledger() as conn:
                    prob_id, prob_ref, row_id = open_problem(
                        conn,
                        summary=args.summary,
                        owner_lane=args.owner,
                        gap_class=args.gap_class,
                        actor=args.actor,
                        signal_id=args.signal_id,
                    )
                    conn.commit()
                _emit(
                    {"status": "opened", "problem_id": prob_id, "problem_ref": prob_ref, "id": row_id},
                    as_json=args.json,
                )
                return 0
            if args.problem_cmd == "close":
                reg = load_registry(overlay_path=args.overlay, check_runbooks=False)
                with connect_ledger() as conn:
                    row_id = close_problem(
                        conn,
                        problem_id=args.problem_id,
                        registry=reg,
                        signal_id=args.signal_id,
                        cause_fix_ref=args.cause_fix,
                        replay_test_ref=args.replay_test,
                        control_check_ref=args.control_check,
                        action_ledger_id=args.action_ledger_id,
                        actor=args.actor,
                    )
                    conn.commit()
                _emit({"status": "closed", "problem_id": args.problem_id, "id": row_id}, as_json=args.json)
                return 0
            if args.problem_cmd == "list":
                with connect_ledger() as conn:
                    rows = list_problems(conn)
                _emit({"problems": rows, "count": len(rows)}, as_json=args.json)
                return 0

        parser.error("unknown command")
        return 2
    except (SignalError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

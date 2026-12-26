"""Append-only PostgreSQL action ledger, #2897 ack/accept rules, and problem closure gate tests (AC-03, AC-06)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from lu_machinery.signals.detectors.telemetry import detect_telemetry_completeness
from lu_machinery.signals.ledger import (
    SCHEMA_SQL_PATH,
    accept_known_bug,
    acknowledge_case,
    append_action,
    claim_operation_intent,
    close_problem,
    list_open_cases,
    new_case_id,
    new_case_ref,
    new_occurrence_id,
    open_problem,
    reconstruct_cases_from_rows,
)
from lu_machinery.signals.loop import run_tick
from lu_machinery.signals.registry import load_registry
from lu_machinery.signals.types import ClosureGateError, KnownBugRefusedError, OpsecRejectionError

_SESSION_PG_SOCKET_ROOT: Path | None = Path(_raw) if (_raw := os.environ.get("LU_SCRATCH_ROOT")) else None


def _create_short_pg_socket_dir(tmp_path: Path) -> Path:
    socket_tail = ".s.PGSQL.65535"
    candidates: list[Path] = []
    if _SESSION_PG_SOCKET_ROOT is not None:
        candidates.append(_SESSION_PG_SOCKET_ROOT)
    if scratch_root := os.environ.get("LU_SCRATCH_ROOT"):
        candidates.append(Path(scratch_root))
    candidates.extend([tmp_path.parent, Path(tempfile.gettempdir()), Path(f"/run/user/{os.getuid()}")])
    for parent in candidates:
        probe = parent / f"pgsig-{uuid4().hex[:6]}"
        if len(os.fsencode(probe / socket_tail)) > 103:
            continue
        try:
            probe.mkdir(parents=True, mode=0o700, exist_ok=True)
        except OSError:
            continue
        return probe
    raise RuntimeError("No writable private directory fits the 103-byte Unix socket limit")


@pytest.fixture
def signals_pg(tmp_path: Path):
    """Provide an isolated Postgres database with schema.sql and a restricted insert/select-only service role."""
    base_dsn = os.environ.get("LEARN_UKRAINIAN_CP_PG_DSN")
    local_cluster = None
    bindir = None
    sock_dir = None
    started = False
    base_dsn_created = False

    if not base_dsn:
        initdb = shutil.which("initdb")
        if initdb is None:
            cands = sorted(Path("/usr/lib/postgresql").glob("*/bin/initdb"))
            initdb = str(cands[-1]) if cands else None
        if initdb is None or os.geteuid() == 0 or sys.platform != "linux":
            pytest.skip("Isolated Postgres test requires LEARN_UKRAINIAN_CP_PG_DSN or local Linux postgres binaries")
        bindir = Path(initdb).parent
        local_cluster = tmp_path / "pgdata"
        sock_dir = _create_short_pg_socket_dir(tmp_path)
        log = tmp_path / "pg.log"
        base_dsn_created = True
        base_dsn = make_conninfo(host=str(sock_dir), dbname="postgres", user="fixture")

    suffix = uuid4().hex[:10]
    db_name = f"sig_test_{suffix}"
    role_name = f"sig_svc_{suffix}"
    role_password = f"pw_{uuid4().hex}"
    owner_dsn = make_conninfo(base_dsn, dbname=db_name)
    service_dsn = make_conninfo(base_dsn, dbname=db_name, user=role_name, password=role_password)

    try:
        if base_dsn_created and bindir is not None and local_cluster is not None and sock_dir is not None:
            subprocess.run(
                [
                    str(bindir / "initdb"),
                    "-D",
                    str(local_cluster),
                    "-A",
                    "trust",
                    "-U",
                    "fixture",
                    "--no-locale",
                    "--encoding=UTF8",
                ],
                check=True,
                capture_output=True,
                timeout=30,
            )
            subprocess.run(
                [
                    str(bindir / "pg_ctl"),
                    "-D",
                    str(local_cluster),
                    "-l",
                    str(log),
                    "-o",
                    f"-k {sock_dir} -h '' -F",
                    "start",
                ],
                check=True,
                capture_output=True,
                timeout=30,
            )
            started = True

        with psycopg.connect(base_dsn, autocommit=True) as admin:
            admin.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(role_name),
                    sql.Literal(role_password),
                )
            )
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))

        schema_sql = SCHEMA_SQL_PATH.read_text(encoding="utf-8")
        with psycopg.connect(owner_dsn, autocommit=True) as owner_conn:
            owner_conn.execute(schema_sql)
            owner_conn.execute(sql.SQL("GRANT USAGE ON SCHEMA driver_state TO {}").format(sql.Identifier(role_name)))
            owner_conn.execute(
                sql.SQL("GRANT SELECT, INSERT ON TABLE driver_state.signal_action TO {}").format(
                    sql.Identifier(role_name)
                )
            )
            owner_conn.execute(
                sql.SQL("GRANT SELECT, INSERT ON TABLE driver_state.signal_problem_event TO {}").format(
                    sql.Identifier(role_name)
                )
            )
            owner_conn.execute(
                sql.SQL("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA driver_state TO {}").format(
                    sql.Identifier(role_name)
                )
            )

        yield {"owner_dsn": owner_dsn, "service_dsn": service_dsn}
    finally:
        if started and bindir is not None and local_cluster is not None:
            subprocess.run(
                [str(bindir / "pg_ctl"), "-D", str(local_cluster), "-m", "immediate", "stop"],
                check=False,
                capture_output=True,
                timeout=30,
            )
        elif not base_dsn_created and base_dsn:
            with psycopg.connect(base_dsn, autocommit=True) as admin:
                admin.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s",
                    (db_name,),
                )
                admin.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db_name)))
                admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role_name)))
        if sock_dir is not None and sock_dir.exists():
            shutil.rmtree(sock_dir, ignore_errors=True)


@pytest.mark.parametrize(
    ("metrics", "gaps", "unrecorded", "other_subject"),
    [
        ([], {}, 1, "settlement-cause-unrecorded"),
        ([{"id": "lead_time", "this_week": {}}], {"rework": "no_recorded_source"}, 0, "missing-source:rework"),
    ],
)
def test_independent_breach_cannot_clear_unmeasured_share(
    signals_pg: dict[str, str], tmp_path: Path, metrics: list, gaps: dict, unrecorded: int, other_subject: str,
) -> None:
    """A missing measurement must not resolve an open share case or suppress a concurrent breach."""
    registry = load_registry(check_imports=False, check_runbooks=False)
    spec = registry.by_id("telemetry-completeness")
    assert spec is not None
    registry = replace(
        registry,
        signals=(replace(spec, hysteresis=replace(spec.hysteresis, min_consecutive_ticks=1)),),
        thresholds={"telemetry.unknown_share_max": 0.1, "telemetry.unrecorded_settlement_causes_max": 0},
    )
    dsn = signals_pg["service_dsn"]

    def tick(minute: int, measures: list, missing: dict, count: int) -> dict[str, str]:
        now = datetime(2026, 12, 20, 12, minute, tzinfo=UTC)

        def fetch(url: str, _timeout: float) -> dict:
            if url.endswith("/process-report"):
                result = {"metrics": measures, "gaps": missing}
            else:
                result = {"unknown_by_reason": {"settlement_cause_not_recorded": count}}
            return {"generated_at": now.isoformat(), "result": result}

        summary = run_tick(
            registry, state_dir=tmp_path, observe_only=True, now_fn=lambda: now,
            conn_factory=lambda: psycopg.connect(dsn, row_factory=dict_row),
            detector_overrides={spec.id: partial(detect_telemetry_completeness, fetcher=fetch)},
            heartbeat_fn=lambda: (True, "ok"),
        )
        assert summary.status == "ok"
        with psycopg.connect(dsn, row_factory=dict_row) as conn:
            return {case.subject: case.case_id for case in list_open_cases(conn, signal_id=spec.id)}

    subject = "unknown-share:lead_time"
    original = tick(0, [{"id": "lead_time", "this_week": {"denominator": 4, "unknown_share": 0.5}}], {}, 0)
    assert set(original) == {subject}
    mixed = tick(5, metrics, gaps, unrecorded)
    assert set(mixed) == {subject, other_subject}
    assert mixed[subject] == original[subject]
    quiet = [{"id": "lead_time", "this_week": {"denominator": 0, "unknown_share": None}}]
    assert tick(10, quiet, gaps, unrecorded) == {other_subject: mixed[other_subject]}


def test_signal_action_table_is_strictly_append_only_for_service_and_owner(signals_pg: dict[str, str]) -> None:
    """Defect class: action ledger allows UPDATE, DELETE, or TRUNCATE to erase audit history (AC-03)."""
    reg = load_registry(check_imports=False, check_runbooks=False)
    occ = new_occurrence_id()
    case_id = new_case_id("retro-decisions-overdue", occ)
    case_ref = new_case_ref()

    with psycopg.connect(signals_pg["service_dsn"], row_factory=dict_row) as svc:
        row_id = append_action(
            svc,
            case_id=case_id,
            case_ref=case_ref,
            signal_id="retro-decisions-overdue",
            subject="R20261213-1",
            occurrence_id=occ,
            event="observed",
            actor="signal-loop",
            registry_version=reg.version_sha256,
            reason_code="retro_decision_overdue",
        )
        svc.commit()
        assert row_id >= 1

        # Service role must be refused UPDATE, DELETE, and TRUNCATE.
        for stmt in (
            "UPDATE driver_state.signal_action SET reason_code = 'tampered' WHERE id = %s",
            "DELETE FROM driver_state.signal_action WHERE id = %s",
        ):
            with pytest.raises(psycopg.Error):
                svc.execute(stmt, (row_id,))
            svc.rollback()

        with pytest.raises(psycopg.Error):
            svc.execute("TRUNCATE TABLE driver_state.signal_action")
        svc.rollback()

    # Even the table owner is blocked by BEFORE UPDATE/DELETE/TRUNCATE triggers.
    with psycopg.connect(signals_pg["owner_dsn"], row_factory=dict_row) as owner:
        for stmt in (
            "UPDATE driver_state.signal_action SET reason_code = 'tampered' WHERE id = %s",
            "DELETE FROM driver_state.signal_action WHERE id = %s",
        ):
            with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
                owner.execute(stmt, (row_id,))
            owner.rollback()

        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            owner.execute("TRUNCATE TABLE driver_state.signal_action CASCADE")
        owner.rollback()

        with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
            owner.execute("TRUNCATE TABLE driver_state.signal_problem_event")
        owner.rollback()


def test_operation_key_claim_fences_duplicate_execution(signals_pg: dict[str, str]) -> None:
    """Defect class: concurrent runners or crash-retries execute the same action twice (Council Astra C4)."""
    reg = load_registry(check_imports=False, check_runbooks=False)
    occ = new_occurrence_id()
    case_id = new_case_id("retro-decisions-overdue", occ)
    case_ref = new_case_ref()
    op_key = f"retro-decisions-overdue:{occ}:propose:a1"

    with psycopg.connect(signals_pg["service_dsn"], row_factory=dict_row) as conn:
        first_claim = claim_operation_intent(
            conn,
            case_id=case_id,
            case_ref=case_ref,
            signal_id="retro-decisions-overdue",
            subject="R20261213-1",
            occurrence_id=occ,
            actor="signal-loop",
            registry_version=reg.version_sha256,
            reason_code="intent_propose",
            operation_key=op_key,
        )
        conn.commit()
        assert first_claim is not None

        second_claim = claim_operation_intent(
            conn,
            case_id=case_id,
            case_ref=case_ref,
            signal_id="retro-decisions-overdue",
            subject="R20261213-1",
            occurrence_id=occ,
            actor="signal-loop",
            registry_version=reg.version_sha256,
            reason_code="intent_propose",
            operation_key=op_key,
        )
        conn.commit()
        assert second_claim is None


def test_ack_and_accept_known_bug_enforce_2897_rules_4_and_5(signals_pg: dict[str, str]) -> None:
    """Defect class: known-bug acceptance allowed on security/lost-data signals or past 90 days (AC-06, #2897)."""
    reg = load_registry(check_imports=False, check_runbooks=False)
    now = datetime(2026, 12, 20, 21, 0, tzinfo=UTC)
    telemetry_spec = reg.by_id("telemetry-completeness")
    security_spec = reg.by_id("operator-cli-signed-out")
    backup_spec = reg.by_id("backup-and-wal-health")
    assert telemetry_spec is not None and security_spec is not None and backup_spec is not None

    with psycopg.connect(signals_pg["service_dsn"], row_factory=dict_row) as conn:
        occ1 = new_occurrence_id()
        cid1 = new_case_id(telemetry_spec.id, occ1)
        append_action(
            conn,
            case_id=cid1,
            case_ref=new_case_ref(),
            signal_id=telemetry_spec.id,
            subject="unknown-share:lead_time_p50_s",
            occurrence_id=occ1,
            event="observed",
            actor="signal-loop",
            registry_version=reg.version_sha256,
            reason_code="telemetry_unknown_share_high",
            metadata={"metric_name": "unknown_share:lead_time_p50_s"},
            occurred_at=now,
        )
        conn.commit()

        # Past follow-through deadline is refused for ack.
        with pytest.raises(ValueError, match="future"):
            acknowledge_case(
                conn,
                case_id=cid1,
                actor="codex-monitor",
                follow_through_deadline_at=now - timedelta(minutes=5),
                registry_version=reg.version_sha256,
                now=now,
            )

        ack_id = acknowledge_case(
            conn,
            case_id=cid1,
            actor="codex-monitor",
            follow_through_deadline_at=now + timedelta(hours=4),
            registry_version=reg.version_sha256,
            now=now,
        )
        conn.commit()
        assert ack_id > 0

        # review_by > 90 days is refused (#2897 Rule 5).
        with pytest.raises(KnownBugRefusedError, match="90"):
            accept_known_bug(
                conn,
                case_id=cid1,
                spec=telemetry_spec,
                actor="codex-monitor",
                owner="monitor",
                workaround="Manual query check while fix lands.",
                review_by=date(2027, 4, 15),
                return_metric="unknown_share:lead_time_p50_s",
                return_threshold=0.25,
                registry_version=reg.version_sha256,
                today=now.date(),
                now=now,
            )

        # OPSEC-dirty workaround is rejected.
        with pytest.raises(OpsecRejectionError):
            accept_known_bug(
                conn,
                case_id=cid1,
                spec=telemetry_spec,
                actor="codex-monitor",
                owner="monitor",
                workaround="Check /home/ops/secret.txt on 192.0.2.1",
                review_by=date(2027, 1, 20),
                return_metric="unknown_share:lead_time_p50_s",
                return_threshold=0.25,
                registry_version=reg.version_sha256,
                today=now.date(),
                now=now,
            )

        # Non-finite return_threshold (NaN/inf) is refused (#2897 Rule 4).
        for bad_threshold in (float("nan"), float("inf")):
            with pytest.raises(KnownBugRefusedError, match="finite number"):
                accept_known_bug(
                    conn,
                    case_id=cid1,
                    spec=telemetry_spec,
                    actor="codex-monitor",
                    owner="monitor",
                    workaround="Read daily telemetry report while fix lands.",
                    review_by=date(2027, 1, 20),
                    return_metric="unknown_share:lead_time_p50_s",
                    return_threshold=bad_threshold,
                    registry_version=reg.version_sha256,
                    today=now.date(),
                    now=now,
                )

        # F15: mismatched return_metric is refused; non-numeric cases without observed metric_name are refused.
        with pytest.raises(KnownBugRefusedError, match="does not match case metric"):
            accept_known_bug(
                conn,
                case_id=cid1,
                spec=telemetry_spec,
                actor="codex-monitor",
                owner="monitor",
                workaround="Read daily telemetry report while fix lands.",
                review_by=date(2027, 1, 20),
                return_metric="unrelated_metric",
                return_threshold=0.25,
                registry_version=reg.version_sha256,
                today=now.date(),
                now=now,
            )

        occ_nonnum = new_occurrence_id()
        cid_nonnum = new_case_id(telemetry_spec.id, occ_nonnum)
        append_action(
            conn,
            case_id=cid_nonnum,
            case_ref=new_case_ref(),
            signal_id=telemetry_spec.id,
            subject="missing-source:rework_after_merge",
            occurrence_id=occ_nonnum,
            event="observed",
            actor="signal-loop",
            registry_version=reg.version_sha256,
            reason_code="telemetry_measure_missing_source",
            occurred_at=now,
        )
        conn.commit()
        with pytest.raises(KnownBugRefusedError, match="no measured numeric metric"):
            accept_known_bug(
                conn,
                case_id=cid_nonnum,
                spec=telemetry_spec,
                actor="codex-monitor",
                owner="monitor",
                workaround="Track gap manually.",
                review_by=date(2027, 1, 20),
                return_metric="missing_source_count",
                return_threshold=1.0,
                registry_version=reg.version_sha256,
                today=now.date(),
                now=now,
            )

        # Valid known-bug acceptance succeeds.
        acc_id = accept_known_bug(
            conn,
            case_id=cid1,
            spec=telemetry_spec,
            actor="codex-monitor",
            owner="monitor",
            workaround="Read daily telemetry report while #3111 repair lands.",
            review_by=date(2027, 1, 20),
            return_metric="unknown_share:lead_time_p50_s",
            return_threshold=0.25,
            registry_version=reg.version_sha256,
            today=now.date(),
            now=now,
        )
        conn.commit()
        assert acc_id > 0

        # Security and lost-data signals MUST be refused known-bug acceptance (#2897 Rule 5).
        for restricted in (security_spec, backup_spec):
            occ_r = new_occurrence_id()
            cid_r = new_case_id(restricted.id, occ_r)
            append_action(
                conn,
                case_id=cid_r,
                case_ref=new_case_ref(),
                signal_id=restricted.id,
                subject="test-subj",
                occurrence_id=occ_r,
                event="observed",
                actor="signal-loop",
                registry_version=reg.version_sha256,
                reason_code="cli_signed_out",
                occurred_at=now,
            )
            conn.commit()
            with pytest.raises(KnownBugRefusedError, match="Rule 5"):
                accept_known_bug(
                    conn,
                    case_id=cid_r,
                    spec=restricted,
                    actor="claude-infra",
                    owner="infra",
                    workaround="None",
                    review_by=date(2027, 1, 15),
                    return_metric="count",
                    return_threshold=1.0,
                    registry_version=reg.version_sha256,
                    today=now.date(),
                    now=now,
                )


def test_owner_problem_closure_gate_refuses_every_missing_proof(signals_pg: dict[str, str]) -> None:
    """Defect class: owner-raised problem closes without cause fix, coded detector/handler, replay, control, or verified ledger row (AC-06)."""
    reg = load_registry(check_imports=False, check_runbooks=False)
    now = datetime(2026, 12, 20, 21, 0, tzinfo=UTC)

    with psycopg.connect(signals_pg["service_dsn"], row_factory=dict_row) as conn:
        # OPSEC-dirty summary is rejected at problem open time.
        with pytest.raises(OpsecRejectionError):
            open_problem(
                conn,
                summary="Alert failed on 192.0.2.10 with token ghp_1234567890abcdefghij1234567890",
                owner_lane="monitor",
                gap_class="no_signal",
                actor="claude-cto",
                occurred_at=now,
            )

        prob_id, prob_ref, _ = open_problem(
            conn,
            summary="Weekly process report unknown lead-time share rose without raising a signal",
            owner_lane="monitor",
            gap_class="no_signal",
            actor="claude-cto",
            signal_id="telemetry-completeness",
            occurred_at=now,
        )
        conn.commit()
        assert prob_ref.startswith("PRB-")

        # Seed an observed + acted case WITHOUT verification first.
        occ = new_occurrence_id()
        case_id = new_case_id("telemetry-completeness", occ)
        case_ref = new_case_ref()
        obs_id = append_action(
            conn,
            case_id=case_id,
            case_ref=case_ref,
            signal_id="telemetry-completeness",
            subject="unknown-share:lead_time_p50_s",
            occurrence_id=occ,
            event="observed",
            actor="signal-loop",
            registry_version=reg.version_sha256,
            reason_code="telemetry_unknown_share_high",
            occurred_at=now,
        )
        acted_id = append_action(
            conn,
            case_id=case_id,
            case_ref=case_ref,
            signal_id="telemetry-completeness",
            subject="unknown-share:lead_time_p50_s",
            occurrence_id=occ,
            event="acted",
            actor="signal-loop",
            registry_version=reg.version_sha256,
            reason_code="proposal_sent",
            occurred_at=now + timedelta(seconds=10),
        )
        conn.commit()

        # 1. Missing cause_fix_ref -> refused.
        with pytest.raises(ClosureGateError, match="cause_fix_ref"):
            close_problem(
                conn,
                problem_id=prob_id,
                registry=reg,
                signal_id="telemetry-completeness",
                cause_fix_ref="",
                replay_test_ref="tests/signals/test_detectors_and_notify.py::test_telemetry_replay",
                control_check_ref="tests/signals/test_detectors_and_notify.py::test_telemetry_healthy",
                action_ledger_id=acted_id,
                actor="claude-cto",
            )

        # 2. Manual placeholder signal -> refused (no one-off exception).
        with pytest.raises(ClosureGateError, match="manual placeholder"):
            close_problem(
                conn,
                problem_id=prob_id,
                registry=reg,
                signal_id="review-verdict-unrecorded",
                cause_fix_ref="pr:agentic-machinery/machinery#3111",
                replay_test_ref="tests/signals/test_detectors_and_notify.py::test_replay",
                control_check_ref="tests/signals/test_detectors_and_notify.py::test_control",
                action_ledger_id=acted_id,
                actor="claude-cto",
            )

        # 3. Observed-only row -> refused.
        with pytest.raises(ClosureGateError, match="verified handler outcome"):
            close_problem(
                conn,
                problem_id=prob_id,
                registry=reg,
                signal_id="telemetry-completeness",
                cause_fix_ref="pr:agentic-machinery/machinery#3111",
                replay_test_ref="tests/signals/test_detectors_and_notify.py::test_replay",
                control_check_ref="tests/signals/test_detectors_and_notify.py::test_control",
                action_ledger_id=obs_id,
                actor="claude-cto",
            )

        # 4. Acted row without a verified/resolved row on that case -> refused.
        with pytest.raises(ClosureGateError, match="verified outcome row"):
            close_problem(
                conn,
                problem_id=prob_id,
                registry=reg,
                signal_id="telemetry-completeness",
                cause_fix_ref="pr:agentic-machinery/machinery#3111",
                replay_test_ref="tests/signals/test_detectors_and_notify.py::test_replay",
                control_check_ref="tests/signals/test_detectors_and_notify.py::test_control",
                action_ledger_id=acted_id,
                actor="claude-cto",
            )

        # 4b. F14: observe-only clearance (observed -> verified -> resolved with NO acted row) MUST be refused.
        occ_obs_only = new_occurrence_id()
        cid_obs_only = new_case_id("telemetry-completeness", occ_obs_only)
        cref_obs_only = new_case_ref()
        append_action(
            conn,
            case_id=cid_obs_only,
            case_ref=cref_obs_only,
            signal_id="telemetry-completeness",
            subject="unknown-share:lead_time_p50_s",
            occurrence_id=occ_obs_only,
            event="observed",
            actor="signal-loop",
            registry_version=reg.version_sha256,
            reason_code="telemetry_unknown_share_high",
            occurred_at=now,
        )
        obs_only_ver_id = append_action(
            conn,
            case_id=cid_obs_only,
            case_ref=cref_obs_only,
            signal_id="telemetry-completeness",
            subject="unknown-share:lead_time_p50_s",
            occurrence_id=occ_obs_only,
            event="verified",
            actor="signal-loop",
            registry_version=reg.version_sha256,
            reason_code="signal_cleared",
            metadata={"verified_ok": True},
            occurred_at=now + timedelta(minutes=5),
        )
        conn.commit()
        with pytest.raises(ClosureGateError, match="no handler execution"):
            close_problem(
                conn,
                problem_id=prob_id,
                registry=reg,
                signal_id="telemetry-completeness",
                cause_fix_ref="pr:agentic-machinery/machinery#3111",
                replay_test_ref="tests/signals/test_detectors_and_notify.py::test_replay",
                control_check_ref="tests/signals/test_detectors_and_notify.py::test_control",
                action_ledger_id=obs_only_ver_id,
                actor="claude-cto",
            )

        # 5. Once verified row is appended after acted, closure succeeds!
        verified_id = append_action(
            conn,
            case_id=case_id,
            case_ref=case_ref,
            signal_id="telemetry-completeness",
            subject="unknown-share:lead_time_p50_s",
            occurrence_id=occ,
            event="verified",
            actor="signal-loop",
            registry_version=reg.version_sha256,
            reason_code="signal_cleared",
            metadata={"verified_ok": True},
            occurred_at=now + timedelta(minutes=5),
        )
        conn.commit()

        close_id = close_problem(
            conn,
            problem_id=prob_id,
            registry=reg,
            signal_id="telemetry-completeness",
            cause_fix_ref="pr:agentic-machinery/machinery#3111",
            replay_test_ref="tests/signals/test_detectors_and_notify.py::test_telemetry_completeness_replay_and_controls",
            control_check_ref="tests/signals/test_detectors_and_notify.py::test_telemetry_completeness_replay_and_controls",
            action_ledger_id=verified_id,
            actor="claude-cto",
            occurred_at=now + timedelta(minutes=6),
        )
        conn.commit()
        assert close_id > 0

        # Closing an already closed problem is refused.
        with pytest.raises(ClosureGateError, match="already closed"):
            close_problem(
                conn,
                problem_id=prob_id,
                registry=reg,
                signal_id="telemetry-completeness",
                cause_fix_ref="pr:agentic-machinery/machinery#3111",
                replay_test_ref="tests/signals/test_detectors_and_notify.py::test_replay",
                control_check_ref="tests/signals/test_detectors_and_notify.py::test_control",
                action_ledger_id=verified_id,
                actor="claude-cto",
            )

        # 6. F14: Problem opened with a bound signal_id CANNOT be closed using evidence from a different signal!
        bound_prob_id, _, _ = open_problem(
            conn,
            summary="Overdue retro decision missed by weekly sweep",
            owner_lane="cto",
            gap_class="signal_wrong",
            actor="owner",
            signal_id="retro-decisions-overdue",
            occurred_at=now,
        )
        conn.commit()
        with pytest.raises(ClosureGateError, match="bound to signal 'retro-decisions-overdue'"):
            close_problem(
                conn,
                problem_id=bound_prob_id,
                registry=reg,
                signal_id="telemetry-completeness",
                cause_fix_ref="pr:agentic-machinery/machinery#3111",
                replay_test_ref="tests/signals/test_detectors_and_notify.py::test_replay",
                control_check_ref="tests/signals/test_detectors_and_notify.py::test_control",
                action_ledger_id=verified_id,
                actor="claude-cto",
            )

        # Problem opened WITHOUT a signal_id CAN be assigned a valid signal at closure time.
        unbound_prob_id, _, _ = open_problem(
            conn,
            summary="Unbound owner-raised telemetry gap awaiting signal assignment",
            owner_lane="monitor",
            gap_class="no_signal",
            actor="owner",
            signal_id=None,
            occurred_at=now,
        )
        conn.commit()
        unbound_close_id = close_problem(
            conn,
            problem_id=unbound_prob_id,
            registry=reg,
            signal_id="telemetry-completeness",
            cause_fix_ref="pr:agentic-machinery/machinery#3111",
            replay_test_ref="tests/signals/test_detectors_and_notify.py::test_replay",
            control_check_ref="tests/signals/test_detectors_and_notify.py::test_control",
            action_ledger_id=verified_id,
            actor="claude-cto",
            occurred_at=now + timedelta(minutes=7),
        )
        conn.commit()
        assert unbound_close_id > 0


def test_reconstruct_cases_preserves_occurrence_isolation() -> None:
    """Defect class: separate occurrences of the same signal+subject overwrite each other's state."""
    t0 = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    rows = [
        {
            "case_id": "s:occ-1",
            "case_ref": "SIG-111111111111",
            "signal_id": "retro-decisions-overdue",
            "subject": "R20261213-1",
            "occurrence_id": "occ-1",
            "event": "observed",
            "actor": "signal-loop",
            "metadata": {"owner": "cto"},
            "occurred_at": t0,
        },
        {
            "case_id": "s:occ-1",
            "case_ref": "SIG-111111111111",
            "signal_id": "retro-decisions-overdue",
            "subject": "R20261213-1",
            "occurrence_id": "occ-1",
            "event": "resolved",
            "actor": "signal-loop",
            "metadata": {},
            "occurred_at": t0 + timedelta(minutes=10),
        },
        {
            "case_id": "s:occ-2",
            "case_ref": "SIG-222222222222",
            "signal_id": "retro-decisions-overdue",
            "subject": "R20261213-1",
            "occurrence_id": "occ-2",
            "event": "observed",
            "actor": "signal-loop",
            "metadata": {"owner": "cto"},
            "occurred_at": t0 + timedelta(hours=2),
        },
    ]
    cases = reconstruct_cases_from_rows(rows)
    assert cases["s:occ-1"].status == "resolved"
    assert cases["s:occ-2"].status == "open"
    assert cases["s:occ-1"].case_ref != cases["s:occ-2"].case_ref

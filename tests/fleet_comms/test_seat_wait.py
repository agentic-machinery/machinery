"""Tests for unified seat-wait: mail, worker watching, routine filing, and fail-closed safety (#2907)."""

from __future__ import annotations

import json
import re
import shlex
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.common.repo_root import machinery_path
from lu_machinery.config_layer.loader import CONFIG_DIR_ENV, ConfigOverrideError, load_config
from lu_machinery.fleet_comms import cli, seat_wait
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.fleet_comms.seat_wait import (
    JournalRecord,
    JournalWriteError,
    load_seat_wait_config,
    run_seat_wait,
)

pytestmark = pytest.mark.usefixtures("placeholder_seats_registered")


class FakeClock:
    """Deterministic monotonic + UTC clock for testing polling and claim-to-ack delays."""

    def __init__(self, *, start_utc: datetime | None = None) -> None:
        self.mono = 1000.0
        self.utc = start_utc or datetime.now(UTC)
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.mono

    def utc_now(self) -> datetime:
        return self.utc

    def advance(self, seconds: float) -> None:
        self.mono += seconds
        self.utc += timedelta(seconds=seconds)

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.advance(seconds)


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    plane = tmp_path / "plane"
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    config_dir = tmp_path / "config"
    config_dir.mkdir(mode=0o700)
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(plane))
    monkeypatch.setenv(CONFIG_DIR_ENV, str(config_dir))
    monkeypatch.delenv("LU_INBOX_WORKER", raising=False)
    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)
    with AuthorityService(root=plane):
        pass
    return plane, tasks, config_dir


def _write_task(
    tasks_dir: Path,
    task_id: str,
    *,
    status: str = "running",
    run_nonce: str = "a" * 32,
    initiator: str | None = "claude-cto",
    mode: str = "workspace-write",
    orchestrator_stream_id: str | None = None,
    parent_task_id: str | None = None,
) -> Path:
    record: dict[str, Any] = {
        "schema_version": 2,
        "task_id": task_id,
        "run_nonce": run_nonce,
        "status": status,
        "initiator": initiator,
        "mode": mode,
        "started_at": "2026-12-17T12:00:00+00:00",
    }
    if orchestrator_stream_id is not None:
        record["orchestrator"] = {"stream": orchestrator_stream_id}
    if parent_task_id is not None:
        record["parent_task_id"] = parent_task_id
    path = tasks_dir / f"{task_id}.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def _publish(
    plane: Path,
    *,
    sender: str,
    body: str,
    kind: str = "message",
    recipient: str = "claude-cto",
    correlation_id: str | None = None,
    idempotency_key: str | None = None,
    created_at: str | None = None,
):
    with AuthorityService(root=plane) as service:
        return service.publish_message(
            sender=sender,
            body=body,
            recipients=(recipient,),
            kind=kind,
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            created_at=created_at,
        )


def _delivery_row(plane: Path, delivery_id: str) -> dict[str, Any]:
    with AuthorityService(root=plane) as service:
        d = service.get_delivery(delivery_id)
        effect = service._marker("cto-effect", delivery_id)
        return {"state": d.state, "attempt_count": d.attempt_count, "lease_owner": d.lease_owner, "effect": effect}


def _coord_report(
    *, landed: Any = "PR merged.", moving: Any = "Waiting on CI.", stuck: Any = "", need: Any = ""
) -> str:
    return json.dumps(
        {"schema": "coordinator-report.v1", "landed": landed, "moving": moving, "stuck": stuck, "need": need},
        separators=(",", ":"),
    )


def test_ac01_mail_arriving_while_workers_run_ends_wait(isolated_env: tuple[Path, Path, Path]) -> None:
    """Defect class: seat-wait ignores incoming mail while CTO workers are still running (AC-01)."""
    plane, tasks, _ = isolated_env
    _write_task(tasks, "cto-worker-live", status="running", run_nonce="1" * 32)
    clock = FakeClock()
    published = []

    def sleep_and_deliver(seconds: float) -> None:
        clock.sleep(seconds)
        if not published:
            published.append(
                _publish(plane, sender="cto-worker-live", body="question: Need a decision.", kind="message")
            )

    payload, ok = run_seat_wait(
        recipient="claude-cto",
        timeout=30.0,
        watch_cto_tasks=True,
        root=plane,
        tasks_dir=tasks,
        clock=clock.monotonic,
        sleep_fn=sleep_and_deliver,
        utc_now=clock.utc_now,
    )
    assert ok is True
    assert payload["event"] == "mail"
    assert payload["content_included"] is False
    assert payload["mail"]["message_id"] == published[0].message_id
    assert payload["mail"]["sender"] == "cto-worker-live"
    assert payload["mail"]["kind"] == "message"
    assert _delivery_row(plane, published[0].delivery_ids[0])["state"] == "queued"


def test_ac02_worker_completion_reported_without_manual_list_and_ignores_non_cto_and_children(
    isolated_env: tuple[Path, Path, Path],
) -> None:
    """Defect class: seat-wait misses ended CTO workers or wakes on baseline/non-CTO/child tasks (AC-02)."""
    plane, tasks, _ = isolated_env
    _write_task(tasks, "cto-old-done", status="done", run_nonce="0" * 32)
    _write_task(tasks, "cto-live", status="running", run_nonce="1" * 32)
    _write_task(tasks, "devops-other", status="running", run_nonce="2" * 32, initiator="devops")
    _write_task(
        tasks,
        "cto-live-rev1",
        status="running",
        run_nonce="3" * 32,
        initiator="claude-cto",
        parent_task_id="cto-live",
    )
    clock = FakeClock()
    tick = 0

    def step(seconds: float) -> None:
        nonlocal tick
        clock.sleep(seconds)
        tick += 1
        if tick == 1:
            # Non-CTO and child-review completions must NOT wake the CTO seat.
            _write_task(tasks, "devops-other", status="done", run_nonce="2" * 32, initiator="devops")
            _write_task(
                tasks,
                "cto-live-rev1",
                status="done",
                run_nonce="3" * 32,
                initiator="claude-cto",
                parent_task_id="cto-live",
            )
        elif tick == 2:
            _write_task(tasks, "cto-live", status="done", run_nonce="1" * 32)

    payload, ok = run_seat_wait(
        recipient="claude-cto",
        timeout=30.0,
        watch_cto_tasks=True,
        root=plane,
        tasks_dir=tasks,
        clock=clock.monotonic,
        sleep_fn=step,
        utc_now=clock.utc_now,
    )
    assert ok is True
    assert tick == 2
    assert payload["event"] == "workers"
    assert payload["workers"] == [{"run_nonce": "1" * 32, "status": "done", "task_id": "cto-live"}]


def test_ac02_worker_started_after_wait_began_is_discovered_and_reported(
    isolated_env: tuple[Path, Path, Path],
) -> None:
    """Defect class: seat-wait only watches tasks present at startup and misses tasks started later (AC-02)."""
    plane, tasks, _ = isolated_env
    clock = FakeClock()
    tick = 0

    def step(seconds: float) -> None:
        nonlocal tick
        clock.sleep(seconds)
        tick += 1
        if tick == 1:
            _write_task(tasks, "cto-started-later", status="running", run_nonce="4" * 32)
        elif tick == 2:
            _write_task(tasks, "cto-started-later", status="failed", run_nonce="4" * 32)

    payload, ok = run_seat_wait(
        recipient="claude-cto",
        timeout=30.0,
        watch_cto_tasks=True,
        root=plane,
        tasks_dir=tasks,
        clock=clock.monotonic,
        sleep_fn=step,
        utc_now=clock.utc_now,
    )
    assert ok is True
    assert tick == 2
    assert payload["event"] == "workers"
    assert payload["workers"] == [{"run_nonce": "4" * 32, "status": "failed", "task_id": "cto-started-later"}]


def test_ac03_held_delivery_does_not_end_wait_repeatedly(isolated_env: tuple[Path, Path, Path]) -> None:
    """Defect class: a delivery leased by the seat and held unacked wakes seat-wait over and over (AC-03)."""
    plane, tasks, _ = isolated_env
    held = _publish(plane, sender="cto-worker", body="Hold this pending owner input.")
    with AuthorityService(root=plane) as service:
        lease = service.claim_next_delivery("claude-cto", "claude-cto-sess1", lease_seconds=300)
        assert lease is not None and lease.delivery.delivery_id == held.delivery_ids[0]

    clock = FakeClock()
    payload1, ok1 = run_seat_wait(
        recipient="claude-cto",
        timeout=2.0,
        root=plane,
        tasks_dir=tasks,
        worker_id="claude-cto-sess1",
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok1 is True
    assert payload1["event"] == "timeout"

    # Even after the 300s lease expires, the same live seat session must not loop-wake on it.
    clock.advance(400.0)
    payload2, ok2 = run_seat_wait(
        recipient="claude-cto",
        timeout=1.0,
        root=plane,
        tasks_dir=tasks,
        worker_id="claude-cto-sess1",
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok2 is True
    assert payload2["event"] == "timeout"
    assert _delivery_row(plane, held.delivery_ids[0])["attempt_count"] == 1

    # A different successor session DOES see the expired predecessor lease so mail is never lost.
    payload3, ok3 = run_seat_wait(
        recipient="claude-cto",
        timeout=0.0,
        root=plane,
        tasks_dir=tasks,
        worker_id="claude-cto-sess2",
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok3 is True
    assert payload3["event"] == "mail"
    assert payload3["mail"]["message_id"] == held.message_id


def test_routine_hourly_report_filed_with_effect_digest_and_15s_ack_delay(
    isolated_env: tuple[Path, Path, Path],
) -> None:
    """Defect class: routine report acked before 15s delay, without effect digest, or blocking urgent mail."""
    plane, tasks, _ = isolated_env
    _write_task(tasks, "turn-0aaa-words2", status="running", run_nonce="5" * 32, orchestrator_stream_id="epic:7994")
    msg = _publish(plane, sender="turn-0aaa-words2", kind="status", body=_coord_report(need=""))
    did = msg.delivery_ids[0]
    journal_entries: list[JournalRecord] = []

    def fake_journal(record: JournalRecord) -> int:
        journal_entries.append(record)
        return 42

    clock = FakeClock()
    seen_before_15s: list[str] = []

    def step(seconds: float) -> None:
        if clock.mono - 1000.0 < 15.0:
            seen_before_15s.append(_delivery_row(plane, did)["state"])
        clock.sleep(seconds)

    payload, ok = run_seat_wait(
        recipient="claude-cto",
        timeout=16.0,
        root=plane,
        tasks_dir=tasks,
        worker_id="claude-cto-sess1",
        journal_writer=fake_journal,
        clock=clock.monotonic,
        sleep_fn=step,
        utc_now=clock.utc_now,
    )
    assert ok is True
    assert payload["event"] == "timeout"
    assert payload["filed_count"] == 1
    assert len(journal_entries) == 1
    assert journal_entries[0].source_key == f"seat-wait:{msg.message_id}"
    assert journal_entries[0].project == "fleet"
    assert journal_entries[0].entry_type == "note"
    assert seen_before_15s and all(state == "running" for state in seen_before_15s)
    final_row = _delivery_row(plane, did)
    assert final_row["state"] == "acknowledged"
    assert isinstance(final_row["effect"], str) and len(final_row["effect"]) == 64


def test_urgent_mail_wakes_during_15s_delay_and_next_wait_finishes_ack(
    isolated_env: tuple[Path, Path, Path],
) -> None:
    """Defect class: 15s routine ack delay blocks urgent mail or strands the filed delivery unacked."""
    plane, tasks, _ = isolated_env
    _write_task(tasks, "turn-0aaa-mach2", status="running", run_nonce="6" * 32, orchestrator_stream_id="epic:11254")
    routine = _publish(plane, sender="turn-0aaa-mach2", kind="status", body=_coord_report(need=""))
    urgent_msgs = []
    journal_calls = 0

    def fake_journal(_record: JournalRecord) -> int:
        nonlocal journal_calls
        journal_calls += 1
        return 77

    clock = FakeClock()

    def step_with_urgent(seconds: float) -> None:
        clock.sleep(seconds)
        if not urgent_msgs and clock.mono >= 1002.0:
            urgent_msgs.append(_publish(plane, sender="cto-worker", body="question: Urgent choice."))

    payload, ok = run_seat_wait(
        recipient="claude-cto",
        timeout=30.0,
        root=plane,
        tasks_dir=tasks,
        worker_id="claude-cto-sess1",
        journal_writer=fake_journal,
        clock=clock.monotonic,
        sleep_fn=step_with_urgent,
        utc_now=clock.utc_now,
    )
    assert ok is True
    assert payload["event"] == "mail"
    assert payload["mail"]["message_id"] == urgent_msgs[0].message_id
    # Woke at ~2s without waiting 15s!
    assert clock.mono - 1000.0 < 5.0
    assert journal_calls == 1
    # Routine delivery is leased to seat-wait with effect recorded, so the seat receives urgent mail directly.
    with AuthorityService(root=plane) as service:
        seat_lease = service.claim_next_delivery("claude-cto", "claude-cto-sess1", resume_owned=True)
        assert seat_lease is not None
        assert seat_lease.delivery.message_id == urgent_msgs[0].message_id
        service.acknowledge_delivery(
            seat_lease.delivery.delivery_id,
            worker_id="claude-cto-sess1",
            fence_token=seat_lease.fence_token,
        )

    # Next seat-wait after 20s automatically resumes and acknowledges the previously filed routine delivery.
    clock.advance(20.0)
    payload2, ok2 = run_seat_wait(
        recipient="claude-cto",
        timeout=0.0,
        root=plane,
        tasks_dir=tasks,
        worker_id="claude-cto-sess1",
        journal_writer=fake_journal,
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok2 is True
    assert payload2["event"] == "timeout"
    assert payload2["filed_count"] == 1
    assert journal_calls == 1
    assert _delivery_row(plane, routine.delivery_ids[0])["state"] == "acknowledged"


def test_f1_worker_ending_between_two_waits_is_reported_on_next_wait(
    isolated_env: tuple[Path, Path, Path],
) -> None:
    """Defect class: a second CTO worker ending while the seat handles the first wake is silently dropped (F1)."""
    plane, tasks, _ = isolated_env
    _write_task(tasks, "cto-a", status="running", run_nonce="a" * 32)
    _write_task(tasks, "cto-b", status="running", run_nonce="b" * 32)
    clock = FakeClock()

    def end_a(seconds: float) -> None:
        clock.sleep(seconds)
        _write_task(tasks, "cto-a", status="done", run_nonce="a" * 32)

    payload1, ok1 = run_seat_wait(
        recipient="claude-cto",
        timeout=30.0,
        watch_cto_tasks=True,
        root=plane,
        tasks_dir=tasks,
        clock=clock.monotonic,
        sleep_fn=end_a,
        utc_now=clock.utc_now,
    )
    assert ok1 is True
    assert payload1["event"] == "workers"
    assert payload1["workers"] == [{"run_nonce": "a" * 32, "status": "done", "task_id": "cto-a"}]

    # While the seat handles cto-a (between waits), cto-b fails AND a brand-new cto-c starts and fails.
    _write_task(tasks, "cto-b", status="failed", run_nonce="b" * 32)
    _write_task(tasks, "cto-c", status="timeout", run_nonce="c" * 32)

    payload2, ok2 = run_seat_wait(
        recipient="claude-cto",
        timeout=2700.0,
        watch_cto_tasks=True,
        root=plane,
        tasks_dir=tasks,
        clock=clock.monotonic,
        sleep_fn=lambda _: pytest.fail("second wait must report already-ended workers immediately"),
        utc_now=clock.utc_now,
    )
    assert ok2 is True
    assert payload2["event"] == "workers"
    assert payload2["workers"] == [
        {"run_nonce": "b" * 32, "status": "failed", "task_id": "cto-b"},
        {"run_nonce": "c" * 32, "status": "timeout", "task_id": "cto-c"},
    ]

    # Third wait does not re-report already-reported workers.
    payload3, ok3 = run_seat_wait(
        recipient="claude-cto",
        timeout=0.0,
        watch_cto_tasks=True,
        root=plane,
        tasks_dir=tasks,
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok3 is True
    assert payload3["event"] == "timeout"


def test_f1_worker_ending_on_same_poll_as_mail_is_reported_on_next_wait(
    isolated_env: tuple[Path, Path, Path],
) -> None:
    """Defect class: when mail and a worker failure occur in the same poll, the worker failure is lost (F1)."""
    plane, tasks, _ = isolated_env
    _write_task(tasks, "cto-w", status="running", run_nonce="d" * 32)
    clock = FakeClock()
    sent = []

    def mail_and_fail(seconds: float) -> None:
        clock.sleep(seconds)
        if not sent:
            sent.append(_publish(plane, sender="cto-w", body="question: Blocked on a gate."))
            _write_task(tasks, "cto-w", status="failed", run_nonce="d" * 32)

    payload1, ok1 = run_seat_wait(
        recipient="claude-cto",
        timeout=30.0,
        watch_cto_tasks=True,
        root=plane,
        tasks_dir=tasks,
        clock=clock.monotonic,
        sleep_fn=mail_and_fail,
        utc_now=clock.utc_now,
    )
    assert ok1 is True
    assert payload1["event"] == "mail"
    assert payload1["mail"]["message_id"] == sent[0].message_id

    # Seat drains and acks the mail, then re-arms seat-wait: cto-w's failure must be reported immediately.
    with AuthorityService(root=plane) as service:
        lease = service.claim_next_delivery("claude-cto", "claude-cto-sess1", resume_owned=True)
        assert lease is not None
        service.acknowledge_delivery(
            lease.delivery.delivery_id, worker_id="claude-cto-sess1", fence_token=lease.fence_token,
        )

    payload2, ok2 = run_seat_wait(
        recipient="claude-cto",
        timeout=2700.0,
        watch_cto_tasks=True,
        root=plane,
        tasks_dir=tasks,
        worker_id="claude-cto-sess1",
        clock=clock.monotonic,
        sleep_fn=lambda _: pytest.fail("second wait must report the worker that failed during mail wake"),
        utc_now=clock.utc_now,
    )
    assert ok2 is True
    assert payload2["event"] == "workers"
    assert payload2["workers"] == [{"run_nonce": "d" * 32, "status": "failed", "task_id": "cto-w"}]


def test_f2_held_delivery_expiring_during_journal_write_is_not_claimed_by_seat_wait(
    isolated_env: tuple[Path, Path, Path],
) -> None:
    """Defect class: filing routine mail reclaims an older held seat delivery whose lease expired during journal write (F2)."""
    plane, tasks, config_dir = isolated_env
    (config_dir / "fleet_communications.yaml").write_text("seat_wait:\n  min_ack_delay_seconds: 0\n", encoding="utf-8")
    _write_task(tasks, "turn-0aaa-words2", status="running", run_nonce="7" * 32, orchestrator_stream_id="epic:7994")

    now_utc = datetime.now(UTC)
    held = _publish(
        plane,
        sender="cto-worker",
        body="Hold this pending owner decision.",
        created_at=(now_utc - timedelta(seconds=10)).isoformat().replace("+00:00", "Z"),
    )
    with AuthorityService(root=plane) as service:
        # Seat holds an active lease that expires 5 seconds from now_utc.
        held_lease = service.claim_next_delivery(
            "claude-cto",
            "claude-cto-sess1",
            lease_seconds=5,
            now=now_utc.isoformat().replace("+00:00", "Z"),
        )
        assert held_lease is not None and held_lease.delivery.delivery_id == held.delivery_ids[0]

    routine = _publish(
        plane,
        sender="turn-0aaa-words2",
        kind="status",
        body=_coord_report(need=""),
        created_at=(now_utc - timedelta(seconds=1)).isoformat().replace("+00:00", "Z"),
    )
    clock = FakeClock(start_utc=now_utc)

    def slow_journal(_record: JournalRecord) -> int:
        # Held lease expires while the journal write is in flight.
        clock.advance(10.0)
        return 99

    payload, ok = run_seat_wait(
        recipient="claude-cto",
        timeout=0.0,
        root=plane,
        tasks_dir=tasks,
        worker_id="claude-cto-sess1",
        journal_writer=slow_journal,
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok is True
    assert payload["event"] == "timeout"
    assert payload["filed_count"] == 1
    assert _delivery_row(plane, routine.delivery_ids[0])["state"] == "acknowledged"
    # Held delivery was NEVER claimed by seat-wait and kept its original owner and attempt count.
    held_row = _delivery_row(plane, held.delivery_ids[0])
    assert held_row["state"] == "running"
    assert held_row["lease_owner"] == "claude-cto-sess1"
    assert held_row["attempt_count"] == 1


def test_cleared_keeper_alert_and_start_notice_filed_while_live_alerts_wake(
    isolated_env: tuple[Path, Path, Path],
) -> None:
    """Defect class: configured cleared keeper alerts or start notices are missed, or active alerts are swallowed."""
    plane, tasks, config_dir = isolated_env
    (config_dir / "fleet_communications.yaml").write_text("seat_wait:\n  min_ack_delay_seconds: 0\n", encoding="utf-8")
    _write_task(tasks, "turn-0aaa-mach2", status="running", run_nonce="8" * 32, orchestrator_stream_id="epic:11254")
    base = datetime.now(UTC)
    cleared = _publish(
        plane,
        sender="merge-queue-keeper",
        kind="request",
        correlation_id="pr-ownership:cleared",
        body="Ownerless-PR alerts cleared.\n- agentic-machinery/machinery#1 since 2026-12-17T00:00:00Z: merged.",
        created_at=(base - timedelta(seconds=3)).isoformat().replace("+00:00", "Z"),
    )
    start_notice = _publish(
        plane,
        sender="turn-0aaa-mach2",
        kind="start_notice",
        body="Start notice: Machinery orchestrator turn started.",
        created_at=(base - timedelta(seconds=2)).isoformat().replace("+00:00", "Z"),
    )
    ejection = _publish(
        plane,
        sender="merge-queue-keeper",
        kind="request",
        correlation_id="pr-ownership:queue-ejection",
        body="Merge queue keeper: PR #99 left the merge queue without merging.",
        created_at=(base - timedelta(seconds=1)).isoformat().replace("+00:00", "Z"),
    )
    journal_entries: list[JournalRecord] = []

    def fake_journal(record: JournalRecord) -> int:
        journal_entries.append(record)
        return len(journal_entries)

    clock = FakeClock()
    payload, ok = run_seat_wait(
        recipient="claude-cto",
        timeout=5.0,
        root=plane,
        tasks_dir=tasks,
        journal_writer=fake_journal,
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok is True
    assert payload["event"] == "mail"
    assert payload["mail"]["message_id"] == ejection.message_id
    assert payload["filed_count"] == 2
    assert [entry.entry_type for entry in journal_entries] == ["note", "started"]
    assert _delivery_row(plane, cleared.delivery_ids[0])["state"] == "acknowledged"
    assert _delivery_row(plane, start_notice.delivery_ids[0])["state"] == "acknowledged"
    assert _delivery_row(plane, ejection.delivery_ids[0])["state"] == "queued"


@pytest.mark.parametrize(
    ("case", "sender", "kind", "corr", "body"),
    [
        ("filled_need", "turn-0aaa-words2", "status", None, _coord_report(need="Approve paid run.")),
        ("nonempty_prose_need", "turn-0aaa-words2", "status", None, _coord_report(need="No decision needed.")),
        ("whitespace_need", "turn-0aaa-words2", "status", None, _coord_report(need=" ")),
        ("list_need", "turn-0aaa-words2", "status", None, _coord_report(need=["Item"])),
        ("list_with_empty_string_need", "turn-0aaa-words2", "status", None, _coord_report(need=[""])),
        ("null_need", "turn-0aaa-words2", "status", None, _coord_report(need=None)),
        ("missing_need_key", "turn-0aaa-words2", "status", None, json.dumps({
            "schema": "coordinator-report.v1", "landed": "", "moving": "", "stuck": "",
        })),
        ("dict_need", "turn-0aaa-words2", "status", None, _coord_report(need={})),
        ("non_string_list_item_landed", "turn-0aaa-words2", "status", None, _coord_report(landed=[123], need=[])),
        ("extra_json_key", "turn-0aaa-words2", "status", None, json.dumps({
            "schema": "coordinator-report.v1", "landed": "", "moving": "", "stuck": "", "need": "", "extra": "x",
        })),
        ("duplicate_json_key", "turn-0aaa-words2", "status", None,
         '{"schema":"coordinator-report.v1","landed":"","moving":"","stuck":"","need":"x","need":""}'),
        ("wrong_schema", "turn-0aaa-words2", "status", None, json.dumps({
            "schema": "coordinator-report.v2", "landed": "", "moving": "", "stuck": "", "need": "",
        })),
        ("invalid_json", "turn-0aaa-words2", "status", None, "{not-json"),
        ("unknown_sender_report", "stranger", "status", None, _coord_report(need="")),
        ("untracked_turn_sender", "turn-untracked-spoof", "status", None, _coord_report(need="")),
        ("non_orchestrator_task", "turn-not-orch", "status", None, _coord_report(need="")),
        ("fake_keeper_sender", "fake-keeper", "request", "pr-ownership:cleared", "Ownerless-PR alerts cleared."),
        ("wrong_keeper_body", "merge-queue-keeper", "request", "pr-ownership:cleared", "Different text."),
        ("unknown_start_notice_sender", "turn-untracked-spoof", "start_notice", None, "Start notice: Started."),
        ("wrong_start_notice_prefix", "turn-0aaa-words2", "start_notice", None, "question: Should I start?"),
    ],
)
def test_ac04_doubt_cases_always_wake_seat_without_ack(
    isolated_env: tuple[Path, Path, Path],
    case: str,
    sender: str,
    kind: str,
    corr: str | None,
    body: str,
) -> None:
    """Defect class: ambiguous, malformed, filled-need, or unknown-sender mail is silently acked (AC-04)."""
    plane, tasks, config_dir = isolated_env
    (config_dir / "fleet_communications.yaml").write_text("seat_wait:\n  min_ack_delay_seconds: 0\n", encoding="utf-8")
    _write_task(tasks, "turn-0aaa-words2", status="running", run_nonce="1" * 32, orchestrator_stream_id="epic:7994")
    _write_task(tasks, "turn-not-orch", status="running", run_nonce="2" * 32, mode="workspace-write")
    msg = _publish(plane, sender=sender, kind=kind, correlation_id=corr, body=body)
    journal_called = False

    def fail_if_called(_record: JournalRecord) -> int:
        nonlocal journal_called
        journal_called = True
        return 1

    clock = FakeClock()
    payload, ok = run_seat_wait(
        recipient="claude-cto",
        timeout=0.0,
        root=plane,
        tasks_dir=tasks,
        journal_writer=fail_if_called,
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok is True, case
    assert payload["event"] == "mail", case
    assert payload["mail"]["message_id"] == msg.message_id, case
    assert journal_called is False, case
    row = _delivery_row(plane, msg.delivery_ids[0])
    assert row["state"] == "queued", case
    assert row["attempt_count"] == 0, case


def test_ac04_unreadable_body_and_failed_journal_write_wake_seat_without_ack(
    isolated_env: tuple[Path, Path, Path],
) -> None:
    """Defect class: unreadable body or failed journal write loses mail or acknowledges it (AC-04)."""
    plane, tasks, config_dir = isolated_env
    (config_dir / "fleet_communications.yaml").write_text("seat_wait:\n  min_ack_delay_seconds: 0\n", encoding="utf-8")
    _write_task(tasks, "turn-0aaa-words2", status="running", run_nonce="1" * 32, orchestrator_stream_id="epic:7994")

    # 1. Failed journal write: delivery stays queued, unclaimed, unacked, and wakes the seat.
    msg1 = _publish(plane, sender="turn-0aaa-words2", kind="status", body=_coord_report(need=""))

    def failing_journal(_record: JournalRecord) -> int:
        raise JournalWriteError("postgres_down")

    clock = FakeClock()
    payload1, ok1 = run_seat_wait(
        recipient="claude-cto",
        timeout=0.0,
        root=plane,
        tasks_dir=tasks,
        journal_writer=failing_journal,
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok1 is True
    assert payload1["event"] == "mail"
    assert payload1["mail"]["message_id"] == msg1.message_id
    assert payload1["filing_error"] == "journal_write_failed"
    row1 = _delivery_row(plane, msg1.delivery_ids[0])
    assert row1["state"] == "queued"
    assert row1["attempt_count"] == 0

    # Acknowledge msg1 manually so we can test unreadable blob on msg2.
    with AuthorityService(root=plane) as service:
        lease = service.claim_next_delivery("claude-cto", "claude-cto-sess1")
        assert lease is not None
        service.acknowledge_delivery(lease.delivery.delivery_id, worker_id="claude-cto-sess1", fence_token=lease.fence_token)

    # 2. Corrupt/missing artifact blob: unreadable body wakes seat without claiming or acking.
    msg2 = _publish(plane, sender="turn-0aaa-words2", kind="status", body=_coord_report(need=""))
    for blob in (plane / "blobs").rglob("*"):
        if blob.is_file():
            blob.unlink()
    payload2, ok2 = run_seat_wait(
        recipient="claude-cto",
        timeout=0.0,
        root=plane,
        tasks_dir=tasks,
        journal_writer=lambda _r: 1,
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok2 is True
    assert payload2["event"] == "mail"
    assert payload2["mail"]["message_id"] == msg2.message_id
    row2 = _delivery_row(plane, msg2.delivery_ids[0])
    assert row2["state"] == "queued"
    assert row2["attempt_count"] == 0


@pytest.mark.parametrize(
    ("report_body", "expected_landed"),
    [
        (_coord_report(landed="PR merged.", moving="Waiting on CI.", stuck="", need=[]), "landed: PR merged."),
        (
            _coord_report(landed=["PR #1 merged", "PR #2 merged"], moving=["CI running"], stuck=[], need=[]),
            "landed: PR #1 merged; PR #2 merged",
        ),
    ],
)
def test_hourly_report_with_empty_list_need_is_filed_like_empty_string(
    isolated_env: tuple[Path, Path, Path],
    report_body: str,
    expected_landed: str,
) -> None:
    """Defect class: hourly coordinator report with need: [] or list[str] sections wakes seat instead of being filed."""
    plane, tasks, config_dir = isolated_env
    (config_dir / "fleet_communications.yaml").write_text("seat_wait:\n  min_ack_delay_seconds: 0\n", encoding="utf-8")
    _write_task(tasks, "turn-0aaa-words2", status="running", run_nonce="9" * 32, orchestrator_stream_id="epic:7994")
    msg = _publish(plane, sender="turn-0aaa-words2", kind="status", body=report_body)
    journal_entries: list[JournalRecord] = []

    def fake_journal(record: JournalRecord) -> int:
        journal_entries.append(record)
        return 55

    clock = FakeClock()
    payload, ok = run_seat_wait(
        recipient="claude-cto",
        timeout=0.0,
        root=plane,
        tasks_dir=tasks,
        journal_writer=fake_journal,
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok is True
    assert payload["event"] == "timeout"
    assert payload["filed_count"] == 1
    assert len(journal_entries) == 1
    assert expected_landed in journal_entries[0].body
    assert "need:" not in journal_entries[0].body
    assert "stuck:" not in journal_entries[0].body
    final_row = _delivery_row(plane, msg.delivery_ids[0])
    assert final_row["state"] == "acknowledged"
    assert isinstance(final_row["effect"], str) and len(final_row["effect"]) == 64


def test_ac05_config_switch_disables_routine_filing_and_deliveries_wait_keeps_working(
    isolated_env: tuple[Path, Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: file_routine_mail: false still files routine mail or breaks deliveries wait (AC-05)."""
    plane, tasks, config_dir = isolated_env
    (config_dir / "fleet_communications.yaml").write_text(
        "seat_wait:\n  file_routine_mail: false\n  min_ack_delay_seconds: 0\n",
        encoding="utf-8",
    )
    _write_task(tasks, "turn-0aaa-words2", status="running", run_nonce="1" * 32, orchestrator_stream_id="epic:7994")
    msg = _publish(plane, sender="turn-0aaa-words2", kind="status", body=_coord_report(need=""))
    assert load_seat_wait_config().file_routine_mail is False

    clock = FakeClock()
    payload, ok = run_seat_wait(
        recipient="claude-cto",
        timeout=0.0,
        root=plane,
        tasks_dir=tasks,
        journal_writer=lambda _r: pytest.fail("journal must not be written when filing is disabled"),
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok is True
    assert payload["event"] == "mail"
    assert payload["mail"]["message_id"] == msg.message_id
    assert _delivery_row(plane, msg.delivery_ids[0])["state"] == "queued"

    # Existing deliveries wait continues to work unchanged.
    assert cli.main(["deliveries", "wait", "--recipient", "claude-cto", "--timeout", "0", "--root", str(plane)]) == 0
    wait_out = json.loads(capsys.readouterr().out)
    assert wait_out["result"] == "pending"
    assert wait_out["ids"] == [msg.message_id]


@pytest.mark.parametrize(
    ("override", "expected_key"),
    [
        ("seat_wait: {unknown_key: true}", "seat_wait.unknown_key"),
        ("seat_wait: {file_routine_mail: 'yes'}", "seat_wait.file_routine_mail"),
        ("seat_wait: {min_ack_delay_seconds: 400, lease_seconds: 300}", "seat_wait.lease_seconds"),
        ("seat_wait: {journal: {project: fleet, type: invalid_type}}", "seat_wait.journal.type"),
        (
            "seat_wait:\n  routine_mail_rules:\n    - name: bad\n      known_sender: exact\n"
            "      kinds: [status]\n      body_format: text\n",
            "seat_wait.routine_mail_rules[0].senders",
        ),
        (
            "seat_wait:\n  routine_mail_rules:\n    - name: bad\n      senders: [a]\n"
            "      known_sender: exact\n      kinds: [status]\n      body_format: json\n"
            "      json_exact_keys: [schema]\n      json_equals: {need: ''}\n",
            "seat_wait.routine_mail_rules[0].json_equals.need",
        ),
        (
            "seat_wait:\n  routine_mail_rules:\n    - name: bad\n      senders: [a]\n"
            "      known_sender: exact\n      kinds: [status]\n      body_format: json\n"
            "      json_exact_keys: [schema]\n      json_empty_fields: [need]\n",
            "seat_wait.routine_mail_rules[0].json_empty_fields",
        ),
        (
            "seat_wait:\n  routine_mail_rules:\n    - name: bad\n      senders: [a]\n"
            "      known_sender: exact\n      kinds: [status]\n      body_format: text\n"
            "      json_empty_fields: [need]\n",
            "seat_wait.routine_mail_rules[0].json_empty_fields",
        ),
        (
            "seat_wait:\n  routine_mail_rules:\n    - name: bad\n      senders: [a]\n"
            "      known_sender: exact\n      kinds: [status]\n      body_format: json\n"
            "      json_exact_keys: [schema]\n      json_string_or_list_fields: [landed]\n",
            "seat_wait.routine_mail_rules[0].json_string_or_list_fields",
        ),
        (
            "seat_wait:\n  routine_mail_rules:\n    - name: bad\n      senders: [a]\n"
            "      known_sender: exact\n      kinds: [status]\n      body_format: text\n"
            "      json_string_or_list_fields: [landed]\n",
            "seat_wait.routine_mail_rules[0].json_string_or_list_fields",
        ),
    ],
)
def test_seat_wait_config_schema_rejects_invalid_overrides(
    isolated_env: tuple[Path, Path, Path],
    override: str,
    expected_key: str,
) -> None:
    """Defect class: malformed seat_wait config override silently slips past schema validation."""
    _, _, config_dir = isolated_env
    (config_dir / "fleet_communications.yaml").write_text(override, encoding="utf-8")
    with pytest.raises(ConfigOverrideError) as exc:
        load_config("fleet_communications.yaml", override_dir=config_dir)
    assert exc.value.key_path == expected_key


def test_seat_wait_cli_and_documented_harness_commands(
    isolated_env: tuple[Path, Path, Path],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: seat-wait CLI error codes, write-boundary guard, or CTO harness docs drift out of sync."""
    plane, tasks, _ = isolated_env
    rc = cli.main([
        "seat-wait", "--recipient", "claude-cto", "--watch-cto-tasks",
        "--timeout", "0", "--root", str(plane), "--tasks-dir", str(tasks),
    ])
    assert rc == cli.EXIT_OK
    out = json.loads(capsys.readouterr().out)
    assert out == {"content_included": False, "event": "timeout", "filed_count": 0, "recipient": "claude-cto"}

    # Missing task directory with --watch-cto-tasks fails closed with EXIT_ERROR.
    rc_bad = cli.main([
        "seat-wait", "--recipient", "claude-cto", "--watch-cto-tasks",
        "--timeout", "0", "--root", str(plane), "--tasks-dir", str(tasks / "absent"),
    ])
    assert rc_bad == cli.EXIT_ERROR
    err_out = json.loads(capsys.readouterr().out)
    assert err_out["event"] == "unknown"
    assert err_out["reason"] == "task_store_unavailable"

    # Inside a write boundary, seat-wait is refused.
    monkeypatch.setenv("LU_WRITE_BOUNDARY_BROKER", "/tmp/unused.sock")
    rc_broker = cli.main(["seat-wait", "--recipient", "claude-cto", "--timeout", "0"])
    assert rc_broker == cli.EXIT_ERROR
    assert "read-only workers" in capsys.readouterr().err
    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)

    # Both CTO harness reference docs name a valid seat-wait command that parses with the real CLI.
    skills = machinery_path("agents_extensions/shared/skills/cto/references")
    parser = cli.build_parser()
    for doc_name in ("claude.md", "codex.md"):
        text = (skills / doc_name).read_text(encoding="utf-8")
        blocks = re.findall(r"```bash\n(.*?)\n\s*```", text, re.DOTALL)
        seat_blocks = [b for b in blocks if "seat-wait" in b]
        assert len(seat_blocks) == 1, doc_name
        words = shlex.split(seat_blocks[0].replace("\\\n", " "))
        idx = words.index("-m") + 1
        assert words[idx] == "lu_machinery.fleet_comms", doc_name
        parsed = parser.parse_args(words[idx + 1 :])
        assert parsed.command == "seat-wait", doc_name
        assert parsed.recipient == "claude-cto", doc_name
        assert parsed.watch_cto_tasks is True, doc_name


def test_default_journal_writer_invokes_driver_tracker_and_parses_entry_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: default_journal_writer passes wrong flags or accepts non-numeric journal output."""
    import subprocess

    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], *, env: dict[str, str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured["env"] = env
        return subprocess.CompletedProcess(cmd, 0, stdout="12345\n", stderr="")

    monkeypatch.setattr(seat_wait.subprocess, "run", fake_run)
    record = JournalRecord(
        project="fleet",
        entry_type="note",
        headline="Hourly report",
        body="sender: turn-1",
        source_key="seat-wait:message_1",
        author_seat="claude-cto-sess1",
    )
    entry_id = seat_wait.default_journal_writer(record)
    assert entry_id == 12345
    assert captured["env"]["LU_INBOX_WORKER"] == "claude-cto-sess1"
    assert captured["cmd"][1:6] == ["-I", "-m", "lu_machinery.control_plane.driver_tracker", "journal", "add"]
    assert "--source-key" in captured["cmd"]
    assert "seat-wait:message_1" in captured["cmd"]

    # Non-numeric stdout or non-zero exit must raise JournalWriteError.
    def bad_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout="not-an-id\n", stderr="")

    monkeypatch.setattr(seat_wait.subprocess, "run", bad_run)
    with pytest.raises(JournalWriteError, match="journal_write_invalid_entry_id"):
        seat_wait.default_journal_writer(record)

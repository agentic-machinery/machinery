"""Tests for unified seat-wait: mail, worker watching, routine filing, and fail-closed safety (#2907)."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import replace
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
    seat_wait_armed,
)
from tests.wait_helpers import wait_until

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
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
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
    _write_worker_task(tasks, "lead-cheap", status="running", run_nonce="6" * 32, orchestrator_stream_id="epic:6943", repo=None)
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


def test_overlapping_seat_waits_neither_replay_nor_lose_worker_ends(isolated_env, monkeypatch):
    """A stale unlocked scan must not claim the same endings twice or forget the next worker."""
    plane, tasks, _ = isolated_env
    for name in ("a", "b", "c"):
        _write_task(tasks, f"cto-{name}", run_nonce=name * 32)
    clock = FakeClock()
    waits = []

    def wait(timeout=0.0):
        payload, ok = run_seat_wait(
            recipient="claude-cto", timeout=timeout, watch_cto_tasks=True, root=plane, tasks_dir=tasks,
            clock=clock.monotonic, sleep_fn=finish_workers, utc_now=clock.utc_now,
        )
        assert ok, payload
        waits.append(payload)

    def finish_workers(seconds):
        clock.sleep(seconds)
        _write_task(tasks, "cto-a", status="done", run_nonce="a" * 32)
        _write_task(tasks, "cto-b", status="failed", run_nonce="b" * 32)
        monkeypatch.setattr(seat_wait, "_read_strict_task_file", read_during_overlap)

    read = seat_wait._read_strict_task_file

    def read_during_overlap(path):
        result = read(path)
        # Complete a second wait after the first took its snapshot but before it commits.
        monkeypatch.setattr(seat_wait, "_read_strict_task_file", read)
        wait()
        return result

    wait(timeout=0.1)
    assert [p["event"] for p in waits] == ["workers", "timeout"]
    assert waits[0]["workers"] == [
        {"task_id": "cto-a", "run_nonce": "a" * 32, "status": "done"},
        {"task_id": "cto-b", "run_nonce": "b" * 32, "status": "failed"},
    ]

    _write_task(tasks, "cto-c", status="done", run_nonce="c" * 32)
    wait()
    assert waits[-1]["workers"] == [{"task_id": "cto-c", "run_nonce": "c" * 32, "status": "done"}]
    wait()
    assert waits[-1]["event"] == "timeout"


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


def test_notice_digest_wakes_nobody_and_stays_for_the_next_drain(isolated_env: tuple[Path, Path, Path]) -> None:
    """Defect class: a digest without anything due wakes the seat, or the wait files it away unread."""
    plane, tasks, _ = isolated_env
    with AuthorityService(root=plane) as service:
        digest = service.publish_notice(sender="dispatcher", recipient="claude-cto", body="You now own 1 item(s)",
                                        idempotency_key="n1")
    clock = FakeClock()
    payload, ok = run_seat_wait(
        recipient="claude-cto", timeout=5.0, root=plane, tasks_dir=tasks,
        journal_writer=lambda record: pytest.fail("the digest was filed"),
        clock=clock.monotonic, sleep_fn=clock.sleep, utc_now=clock.utc_now,
    )
    assert ok is True and payload["event"] == "timeout"
    assert _delivery_row(plane, digest.delivery_ids[0])["state"] == "queued"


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


_SEAT = "claude-cto-session-a"


@pytest.mark.parametrize("identity", ["environment", "argument", "none"])
def test_wait_is_recorded_armed_only_while_it_waits_and_only_for_its_own_consumer(
    isolated_env: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch, identity: str
) -> None:
    """Defect class: a Stop gate cannot tell an armed inbox wake from none (#3091): the wait leaves no
    record, the record outlives the wait, or the wait of another session or recipient counts."""
    plane, tasks, _ = isolated_env
    if identity == "environment":  # the documented harness command passes it this way
        monkeypatch.setenv("LU_INBOX_WORKER", _SEAT)

    def armed(worker: str = _SEAT, recipient: str = "claude-cto") -> bool | None:
        return seat_wait_armed(recipient=recipient, worker_id=worker, root=plane)

    assert armed() is False
    assert not (plane / "seat_wait_state").exists(), "the probe must stay read-only"
    clock = FakeClock()
    seen: set[tuple[bool | None, bool | None, bool | None]] = set()

    def sleep_and_probe(seconds: float) -> None:
        clock.sleep(seconds)
        seen.add((armed(), armed(worker="claude-cto-session-b"), armed(recipient="codex-infra")))

    payload, ok = run_seat_wait(
        recipient="claude-cto",
        timeout=3.0,
        root=plane,
        tasks_dir=tasks,
        worker_id=_SEAT if identity == "argument" else None,
        clock=clock.monotonic,
        sleep_fn=sleep_and_probe,
        utc_now=clock.utc_now,
    )
    assert (payload["event"], ok) == ("timeout", True)
    # A wait started without a consumer identity belongs to no session, so it arms nothing.
    assert seen == {(identity != "none", False, False)}
    assert armed() is False, "the record must end with the wait"
    assert seat_wait_armed(recipient="claude-cto", worker_id="", root=plane) is False


def test_killed_seat_wait_process_stops_reading_as_armed(isolated_env: tuple[Path, Path, Path]) -> None:
    """Defect class: a wait that dies without cleanup (session end, kill) still reads as armed, so the
    Stop gate lets the seat go idle with nothing to wake it. The real CLI process must hold the record."""
    plane, tasks, _ = isolated_env
    child = subprocess.Popen(
        [
            sys.executable, "-m", "lu_machinery.fleet_comms", "seat-wait", "--recipient", "claude-cto",
            "--watch-cto-tasks", "--timeout", "600", "--worker-id", _SEAT,
            "--root", str(plane), "--tasks-dir", str(tasks),
        ],
        cwd=Path(seat_wait.__file__).resolve().parents[2],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_until(
            lambda: child.poll() is not None or seat_wait_armed(recipient="claude-cto", worker_id=_SEAT, root=plane) is True,
            message="the seat-wait process arms its record",
        )
        assert child.poll() is None, f"seat-wait exited early with {child.returncode}"
    finally:
        child.kill()
        child.wait(timeout=30)
    assert seat_wait_armed(recipient="claude-cto", worker_id=_SEAT, root=plane) is False


@pytest.mark.parametrize(
    "fault", ["state-dir-is-a-file", "state-dir-is-a-symlink", "record-is-a-symlink", "relative-root"]
)
def test_unreadable_or_planted_armed_record_is_unknown_and_the_wait_refuses_it(
    isolated_env: tuple[Path, Path, Path], tmp_path: Path, fault: str
) -> None:
    """Defect class: a record the gate cannot trust reads as armed or as plainly unarmed, or seat-wait
    waits on with a record its Stop gate can never see."""
    plane, tasks, _ = isolated_env
    state = plane / "seat_wait_state"
    root = plane
    if fault == "state-dir-is-a-file":
        state.write_text("", encoding="utf-8")
    elif fault == "state-dir-is-a-symlink":
        # The wait must not lock a record in a directory its Stop gate refuses to read.
        (tmp_path / "planted").mkdir()
        state.symlink_to(tmp_path / "planted", target_is_directory=True)
    elif fault == "record-is-a-symlink":
        state.mkdir()
        elsewhere = tmp_path / "elsewhere"
        elsewhere.write_text("", encoding="utf-8")
        seat_wait._armed_wait_path(plane, "claude-cto", _SEAT).symlink_to(elsewhere)
    else:
        root = Path("relative/plane")
    assert seat_wait_armed(recipient="claude-cto", worker_id=_SEAT, root=root) is None
    if fault == "relative-root":
        return
    payload, ok = run_seat_wait(recipient="claude-cto", timeout=0.0, root=plane, tasks_dir=tasks, worker_id=_SEAT)
    assert ok is False
    assert payload == {
        "content_included": False,
        "event": "unknown",
        "filed_count": 0,
        "reason": "armed_record_io_error",
        "recipient": "claude-cto",
    }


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
        (
            "seat_wait:\n  routine_mail_rules:\n    - name: bad\n      senders: [a]\n"
            "      known_sender: exact\n      kinds: [status]\n      body_format: json\n"
            "      json_exact_keys: [schema]\n      body_exclude_substrings: [FAILED]\n",
            "seat_wait.routine_mail_rules[0].body_exclude_substrings",
        ),
        (
            "seat_wait:\n  routine_mail_rules:\n    - name: bad\n      senders: [a]\n"
            "      known_sender: exact\n      kinds: [status]\n      body_format: text\n"
            "      body_first_line_any_contains: []\n",
            "seat_wait.routine_mail_rules[0].body_first_line_any_contains",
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

    # Missing task directory with --watch-cto-tasks fails closed with EXIT_ERROR and typed cause.
    rc_bad = cli.main([
        "seat-wait", "--recipient", "claude-cto", "--watch-cto-tasks",
        "--timeout", "0", "--root", str(plane), "--tasks-dir", str(tasks / "absent"),
    ])
    assert rc_bad == cli.EXIT_ERROR
    err_out = json.loads(capsys.readouterr().out)
    assert err_out["event"] == "unknown"
    assert err_out["reason"] == "task_store_missing"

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


def test_default_journal_writer_invokes_canonical_wrapper_without_inherited_dsn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: default_journal_writer bypasses lu-driver-state wrapper, requires DSN env, or leaks stderr (C-11962)."""
    wrapper_dir = tmp_path / "bin"
    wrapper_dir.mkdir()
    capture_file = tmp_path / "captured.json"
    wrapper = wrapper_dir / "lu-driver-state"
    wrapper.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$LU_INBOX_WORKER|${{DRIVER_STATE_DSN:-UNSET}}|$*\" > {shlex.quote(str(capture_file))}\n"
        "printf '12345\\n'\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    monkeypatch.delenv("DRIVER_STATE_DSN", raising=False)
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(wrapper))

    record = JournalRecord(
        project="fleet",
        entry_type="note",
        headline="-Hourly report",
        body="sender: turn-1",
        source_key="seat-wait:message_1",
        author_seat="claude-cto-sess1",
    )
    entry_id = seat_wait.default_journal_writer(record)
    assert entry_id == 12345
    captured_line = capture_file.read_text(encoding="utf-8").strip()
    assert captured_line.startswith("claude-cto-sess1|UNSET|journal add ")
    assert "--headline=-Hourly report" in captured_line
    assert "--source-key seat-wait:message_1" in captured_line

    # Trusted installed wrapper fallback (~/.local/bin/lu-driver-state) works when LU_DRIVER_STATE_CLI is unset.
    fake_home = tmp_path / "home"
    home_bin = fake_home / ".local" / "bin"
    home_bin.mkdir(parents=True)
    home_wrapper = home_bin / "lu-driver-state"
    home_wrapper.write_text("#!/bin/sh\nprintf '67890\\n'\n", encoding="utf-8")
    home_wrapper.chmod(0o755)
    monkeypatch.delenv("LU_DRIVER_STATE_CLI", raising=False)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("HOME", str(fake_home))
    assert seat_wait.default_journal_writer(record) == 67890

    # Explicitly empty LU_DRIVER_STATE_CLI fails closed with journal_wrapper_invalid (no fallback).
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", "")
    with pytest.raises(JournalWriteError) as inv_exc:
        seat_wait.default_journal_writer(record)
    assert inv_exc.value.cause == "journal_wrapper_invalid"

    # Missing explicit wrapper fails closed with journal_wrapper_missing.
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(tmp_path / "missing-wrapper"))
    with pytest.raises(JournalWriteError) as miss_exc:
        seat_wait.default_journal_writer(record)
    assert miss_exc.value.cause == "journal_wrapper_missing"

    # Non-zero exit with DRIVER_STATE_DSN_UNSET maps to journal_authority_unconfigured without leaking stderr/secrets.
    bad_dsn = wrapper_dir / "lu-driver-state-nodsn"
    bad_dsn.write_text(
        "#!/bin/sh\n"
        "printf 'DRIVER_STATE_DSN_UNSET secret-token-xyz\\n' >&2\n"
        "exit 2\n",
        encoding="utf-8",
    )
    bad_dsn.chmod(0o755)
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(bad_dsn))
    with pytest.raises(JournalWriteError) as dsn_exc:
        seat_wait.default_journal_writer(record)
    assert dsn_exc.value.cause == "journal_authority_unconfigured"
    assert "secret-token-xyz" not in str(dsn_exc.value)

    # Other non-zero exit maps to bounded journal_write_exit_<rc> without leaking stderr.
    bad_exit = wrapper_dir / "lu-driver-state-exit3"
    bad_exit.write_text("#!/bin/sh\nprintf 'raw-stderr-sentinel-do-not-leak\\n' >&2\nexit 3\n", encoding="utf-8")
    bad_exit.chmod(0o755)
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(bad_exit))
    with pytest.raises(JournalWriteError) as exit_exc:
        seat_wait.default_journal_writer(record)
    assert exit_exc.value.cause == "journal_write_exit_3"
    assert "raw-stderr-sentinel" not in str(exit_exc.value)

    # Non-numeric stdout must raise JournalWriteError with journal_write_invalid_entry_id.
    bad_out = wrapper_dir / "lu-driver-state-badout"
    bad_out.write_text("#!/bin/sh\nprintf 'not-an-id\\n'\n", encoding="utf-8")
    bad_out.chmod(0o755)
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(bad_out))
    with pytest.raises(JournalWriteError) as out_exc:
        seat_wait.default_journal_writer(record)
    assert out_exc.value.cause == "journal_write_invalid_entry_id"


def test_routine_filing_via_canonical_wrapper_and_typed_failure_leaves_mail_unclaimed(
    isolated_env: tuple[Path, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: routine mail fails to file via canonical wrapper without DSN env, or failure claims/acks mail."""
    plane, tasks, config_dir = isolated_env
    (config_dir / "fleet_communications.yaml").write_text("seat_wait:\n  min_ack_delay_seconds: 0\n", encoding="utf-8")
    _write_task(tasks, "turn-0aaa-mach6", status="running", run_nonce="a" * 32, orchestrator_stream_id="epic:11254")
    monkeypatch.delenv("DRIVER_STATE_DSN", raising=False)

    # 1. Missing wrapper leaves delivery queued and unclaimed with typed cause.
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(tmp_path / "no-such-wrapper"))
    msg = _publish(plane, sender="turn-0aaa-mach6", kind="status", body=_coord_report(need=""))
    clock = FakeClock()
    payload_err, ok_err = run_seat_wait(
        recipient="claude-cto",
        timeout=0.0,
        root=plane,
        tasks_dir=tasks,
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok_err is True
    assert payload_err["event"] == "mail"
    assert payload_err["filing_error"] == "journal_wrapper_missing"
    row_after_err = _delivery_row(plane, msg.delivery_ids[0])
    assert row_after_err["state"] == "queued"
    assert row_after_err["attempt_count"] == 0

    # 2. Once canonical wrapper is available (still no DRIVER_STATE_DSN in agent env), same delivery files and acks cleanly.
    wrapper = tmp_path / "lu-driver-state"
    wrapper.write_text("#!/bin/sh\ntest -z \"${DRIVER_STATE_DSN:-}\" || exit 9\nprintf '901\\n'\n", encoding="utf-8")
    wrapper.chmod(0o755)
    monkeypatch.setenv("LU_DRIVER_STATE_CLI", str(wrapper))
    payload_ok, ok_ok = run_seat_wait(
        recipient="claude-cto",
        timeout=0.0,
        root=plane,
        tasks_dir=tasks,
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok_ok is True
    assert payload_ok["event"] == "timeout"
    assert payload_ok["filed_count"] == 1
    row_after_ok = _delivery_row(plane, msg.delivery_ids[0])
    assert row_after_ok["state"] == "acknowledged"
    assert isinstance(row_after_ok["effect"], str) and len(row_after_ok["effect"]) == 64


def test_sre_timers_routine_reports_filed_while_alerts_wake(
    isolated_env: tuple[Path, Path, Path],
) -> None:
    """Defect class: routine sre-timers recovery/OK reports wake CTO, or real FAILED/HUNG/WARNING alerts are filed away."""
    plane, tasks, config_dir = isolated_env
    (config_dir / "fleet_communications.yaml").write_text("seat_wait:\n  min_ack_delay_seconds: 0\n", encoding="utf-8")
    base = datetime.now(UTC)
    recovered = _publish(
        plane,
        sender="sre-timers",
        kind="report",
        correlation_id="lu-backup-alert:learn-ukrainian-backup.service:recovered:1",
        body=(
            "[sre-timers] learn-ukrainian-backup.service RECOVERED at 2026-12-18T12:00:00Z "
            "(failing since 2026-12-18T11:00:00Z).\nlast-run receipt: status=ok exit_status=0\n"
        ),
        created_at=(base - timedelta(seconds=3)).isoformat().replace("+00:00", "Z"),
    )
    ok_report = _publish(
        plane,
        sender="sre-timers",
        kind="status",
        body="[sre-timers] backup-check OK at 2026-12-18T12:05:00Z: all units healthy.\n",
        created_at=(base - timedelta(seconds=2)).isoformat().replace("+00:00", "Z"),
    )
    failed = _publish(
        plane,
        sender="sre-timers",
        kind="report",
        correlation_id="lu-backup-alert:learn-ukrainian-backup.service:failed:2",
        body="[sre-timers] learn-ukrainian-backup.service FAILED at 2026-12-18T12:10:00Z.\nsystemd: result=exit-code\n",
        created_at=(base - timedelta(seconds=1)).isoformat().replace("+00:00", "Z"),
    )
    journal_entries: list[JournalRecord] = []
    clock = FakeClock()
    payload, ok = run_seat_wait(
        recipient="claude-cto",
        timeout=0.0,
        root=plane,
        tasks_dir=tasks,
        journal_writer=lambda rec: (journal_entries.append(rec), len(journal_entries))[1],
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok is True
    assert payload["event"] == "mail"
    assert payload["mail"]["message_id"] == failed.message_id
    assert payload["filed_count"] == 2
    assert len(journal_entries) == 2
    assert _delivery_row(plane, recovered.delivery_ids[0])["state"] == "acknowledged"
    assert _delivery_row(plane, ok_report.delivery_ids[0])["state"] == "acknowledged"
    assert _delivery_row(plane, failed.delivery_ids[0])["state"] == "queued"

    # Even an OK first line containing WARNING/FAILED in body must wake CTO unclaimed.
    with AuthorityService(root=plane) as service:
        lease = service.claim_next_delivery("claude-cto", "claude-cto-sess1")
        assert lease is not None
        service.acknowledge_delivery(lease.delivery.delivery_id, worker_id="claude-cto-sess1", fence_token=lease.fence_token)
    tricky = _publish(
        plane,
        sender="sre-timers",
        kind="report",
        body="[sre-timers] check OK at 2026-12-18T12:15:00Z\nWARNING: disk near threshold.\n",
    )
    payload2, ok2 = run_seat_wait(
        recipient="claude-cto",
        timeout=0.0,
        root=plane,
        tasks_dir=tasks,
        journal_writer=lambda _rec: pytest.fail("warning report must not be filed as routine"),
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok2 is True
    assert payload2["event"] == "mail"
    assert payload2["mail"]["message_id"] == tricky.message_id
    assert _delivery_row(plane, tricky.delivery_ids[0])["state"] == "queued"


def test_watcher_does_not_reread_unchanged_state_or_replay_peer_reports(
    isolated_env: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plane, tasks, _ = isolated_env
    state = seat_wait._worker_state_path(plane, "claude-cto", tasks)
    _write_task(tasks, "worker")
    watcher = seat_wait._WorkerWatcher(tasks, state_path=state)
    peer = seat_wait._WorkerWatcher(tasks, state_path=state)
    reads = 0
    read = Path.read_text

    def count_read(path: Path, **kwargs: Any) -> str:
        nonlocal reads
        if path == state:
            reads += 1
        return read(path, **kwargs)

    monkeypatch.setattr(Path, "read_text", count_read)
    assert watcher.poll_ended() == []
    assert reads == 0
    _write_task(tasks, "worker", status="done")
    assert peer.poll_ended() == [{"task_id": "worker", "run_nonce": "a" * 32, "status": "done"}]
    assert watcher.poll_ended() == []
    assert reads == 1
    state.write_text("{", encoding="utf-8")
    with pytest.raises(seat_wait.WorkerWatcherError, match="watcher_state_malformed"):
        watcher.poll_ended()
    state.unlink()
    assert watcher.poll_ended() == [{"task_id": "worker", "run_nonce": "a" * 32, "status": "done"}]


def test_watcher_does_not_rewrite_state_for_foreign_progress_but_saves_worker_end(
    isolated_env: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plane, tasks, _ = isolated_env
    state = seat_wait._worker_state_path(plane, "claude-cto", tasks)
    _write_task(tasks, "worker")
    _write_task(tasks, "foreign", initiator="devops")
    watcher = seat_wait._WorkerWatcher(tasks, state_path=state)
    writes = 0
    replace = os.replace

    def count_replace(src: Path, dst: Path) -> None:
        nonlocal writes
        if dst == state:
            writes += 1
        replace(src, dst)

    monkeypatch.setattr(os, "replace", count_replace)
    _write_task(tasks, "foreign", status="done", initiator="devops")
    assert watcher.poll_ended() == []
    assert writes == 0
    _write_task(tasks, "worker", status="done")
    assert watcher.poll_ended() == [{"task_id": "worker", "run_nonce": "a" * 32, "status": "done"}]
    assert writes == 1
    assert seat_wait._WorkerWatcher(tasks, state_path=state).poll_ended() == []


def test_quiet_watcher_skips_record_stats_but_not_in_place_relaunch_or_damage(
    isolated_env: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plane, tasks, _ = isolated_env
    state = seat_wait._worker_state_path(plane, "claude-cto", tasks)
    _write_task(tasks, "running")
    settled = _write_task(tasks, "old", status="done")
    watcher = seat_wait._WorkerWatcher(tasks, state_path=state)
    assert watcher.poll_ended() == []
    stats: list[str] = []
    entry_stat = os.DirEntry.stat

    def count_stat(entry: os.DirEntry[str], *, follow_symlinks: bool = True) -> os.stat_result:
        stats.append(entry.name)
        return entry_stat(entry, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(os.DirEntry, "stat", count_stat)
    assert watcher.poll_ended() == []
    assert not stats
    _write_task(tasks, "foreign", initiator="devops")
    assert watcher.poll_ended() == []
    assert sorted(stats) == ["foreign.json", "running.json"]
    stats.clear()
    started = seat_wait.monotonic()
    monkeypatch.setattr(seat_wait, "monotonic", lambda: started + 61)
    assert watcher.poll_ended() == []
    assert sorted(stats) == ["foreign.json", "old.json", "running.json"]
    stats.clear()
    _write_task(tasks, "old", status="failed", run_nonce="b" * 32)
    assert watcher.poll_ended() == [{"task_id": "old", "run_nonce": "b" * 32, "status": "failed"}]
    assert "old.json" in stats
    assert watcher.poll_ended() == []
    settled.write_text("{", encoding="utf-8")
    with pytest.raises(seat_wait.WorkerWatcherError, match="task_record_corrupt"):
        watcher.poll_ended()
    with pytest.raises(seat_wait.WorkerWatcherError, match="task_record_corrupt"):
        watcher.poll_ended()


def test_temporary_publish_link_does_not_disable_quiet_polls_for_rest_of_wait(
    isolated_env: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plane, tasks, _ = isolated_env
    state = seat_wait._worker_state_path(plane, "claude-cto", tasks)
    watcher = seat_wait._WorkerWatcher(tasks, state_path=state)
    staged = _write_task(tasks, "worker").rename(tasks / ".worker.tmp")
    (tasks / "worker.json").hardlink_to(staged)
    assert watcher.poll_ended() == []
    staged.unlink()
    assert watcher.poll_ended() == []
    scans = 0
    scan = watcher._scan_hot

    def count_scan(**kwargs: Any) -> Any:
        nonlocal scans
        scans += 1
        return scan(**kwargs)

    monkeypatch.setattr(watcher, "_scan_hot", count_scan)
    assert watcher.poll_ended() == []
    assert scans == 0
    _write_task(tasks, "worker", status="done")
    assert watcher.poll_ended() == [{"task_id": "worker", "run_nonce": "a" * 32, "status": "done"}]


def test_fingerprint_only_updates_do_not_lose_report_history_eviction(
    isolated_env: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plane, tasks, _ = isolated_env
    state = seat_wait._worker_state_path(plane, "claude-cto", tasks)
    monkeypatch.setattr(seat_wait, "_MAX_REPORTED_HISTORY", 1)
    watcher = seat_wait._WorkerWatcher(tasks, state_path=state)
    first = _write_task(tasks, "first", status="done")
    second = _write_task(tasks, "second", status="done")
    assert len(watcher.poll_ended()) == 2
    second.unlink()
    assert watcher.poll_ended() == []
    first.unlink()
    assert watcher.poll_ended() == []
    _write_task(tasks, "second", status="done")
    assert watcher.poll_ended() == [{"task_id": "second", "run_nonce": "a" * 32, "status": "done"}]


def test_worker_watcher_lock_free_scan_fingerprint_cache_and_typed_error_controls(
    isolated_env: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: _WorkerWatcher scans inside FileLock, rescans settled files, or collapses distinct errors (C-12041)."""
    from filelock import FileLock

    plane, tasks, _ = isolated_env
    # Populate 60 settled/non-CTO/foreign records plus 1 active CTO worker.
    for idx in range(50):
        _write_task(tasks, f"settled-noncto-{idx}", status="done", run_nonce=f"{idx:032x}", initiator="devops")
    for idx in range(10):
        (tasks / f"foreign-{idx}.routing.json").write_text('{"policy": true}', encoding="utf-8")
    _write_task(tasks, "cto-active-1", status="running", run_nonce="f" * 32, initiator="claude-cto")

    state_path = seat_wait._worker_state_path(plane, "claude-cto", tasks)
    lock_held_during_scan: list[bool] = []
    real_read = seat_wait._read_strict_task_file
    read_count = 0

    def counting_read(path: Path) -> tuple[dict[str, Any] | None, bool]:
        nonlocal read_count
        read_count += 1
        # Probe that the watcher state lock is NOT held while reading task files.
        probe = FileLock(str(state_path.with_suffix(".lock")), timeout=0.01)
        try:
            with probe:
                lock_held_during_scan.append(False)
        except Exception:
            lock_held_during_scan.append(True)
        return real_read(path)

    monkeypatch.setattr(seat_wait, "_read_strict_task_file", counting_read)

    watcher = seat_wait._WorkerWatcher(tasks, state_path=state_path)
    assert read_count == 61
    assert lock_held_during_scan and all(held is False for held in lock_held_during_scan)

    # Second poll skips all 60 unchanged settled/foreign files and reads ONLY the 1 active CTO task!
    read_count = 0
    assert watcher.poll_ended() == []
    assert read_count == 1

    # Complete the active task and archive it: watcher resolves via bounded lookup without full archive scan.
    archive_dir = tasks / "archive"
    archive_dir.mkdir()
    _write_task(archive_dir, "cto-active-1", status="done", run_nonce="f" * 32, initiator="claude-cto")
    (tasks / "cto-active-1.json").unlink()
    ended = watcher.poll_ended()
    assert ended == [{"task_id": "cto-active-1", "run_nonce": "f" * 32, "status": "done"}]

    monkeypatch.setattr(seat_wait, "_read_strict_task_file", real_read)
    clock = FakeClock()

    # Control 1: Watcher lock timeout -> watcher_lock_timeout.
    with FileLock(str(state_path.with_suffix(".lock")), timeout=1.0):
        payload_lock, ok_lock = run_seat_wait(
            recipient="claude-cto",
            timeout=0.0,
            watch_cto_tasks=True,
            root=plane,
            tasks_dir=tasks,
            watcher_lock_timeout=0.05,
            clock=clock.monotonic,
            sleep_fn=clock.sleep,
            utc_now=clock.utc_now,
        )
    assert ok_lock is False
    assert payload_lock["event"] == "unknown"
    assert payload_lock["reason"] == "watcher_lock_timeout"

    # Control 2: Malformed watcher state -> watcher_state_malformed.
    state_path.write_text("{corrupt-watcher-state", encoding="utf-8")
    payload_state, ok_state = run_seat_wait(
        recipient="claude-cto",
        timeout=0.0,
        watch_cto_tasks=True,
        root=plane,
        tasks_dir=tasks,
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok_state is False
    assert payload_state["event"] == "unknown"
    assert payload_state["reason"] == "watcher_state_malformed"
    state_path.unlink()

    # Control 3: Corrupt task record -> task_record_corrupt (fail-closed gate intact).
    bad_file = tasks / "corrupt-task.json"
    bad_file.write_text("{truncated-json", encoding="utf-8")
    payload_corrupt, ok_corrupt = run_seat_wait(
        recipient="claude-cto",
        timeout=0.0,
        watch_cto_tasks=True,
        root=plane,
        tasks_dir=tasks,
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok_corrupt is False
    assert payload_corrupt["event"] == "unknown"
    assert payload_corrupt["reason"] == "task_record_corrupt"
    bad_file.unlink()

    # Control 4: Dangling symlink in hot task dir -> task_record_corrupt.
    dangling = tasks / "dangling-task.json"
    dangling.symlink_to(tasks / "does-not-exist.json")
    payload_link, ok_link = run_seat_wait(
        recipient="claude-cto",
        timeout=0.0,
        watch_cto_tasks=True,
        root=plane,
        tasks_dir=tasks,
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok_link is False
    assert payload_link["reason"] == "task_record_corrupt"
    dangling.unlink()

    # Control 5: Task store I/O error -> task_store_io_error.
    monkeypatch.setattr(seat_wait.os, "scandir", lambda _path: (_ for _ in ()).throw(PermissionError("denied")))
    payload_io, ok_io = run_seat_wait(
        recipient="claude-cto",
        timeout=0.0,
        watch_cto_tasks=True,
        root=plane,
        tasks_dir=tasks,
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok_io is False
    assert payload_io["reason"] == "task_store_io_error"


def test_coordinator_watch_ac01_ac02_ac03_end_to_end(
    isolated_env: tuple[Path, Path, Path],
) -> None:
    """Defect class: coordinator_watch wakes on quiet/normal traffic, misses blocking PR/CI events,
    hides stale/lost telemetry, or routes wakes to unavailable/replaced owners (#2953 AC-01/AC-02/AC-03).
    """
    from lu_machinery.api.session_streams_router import _report_text
    from lu_machinery.fleet_comms import coordinator_watch as cw
    from lu_machinery.session_streams.store import TURN_HOLDER_HARNESS

    plane, tasks, config_dir = isolated_env
    (config_dir / "fleet_communications.yaml").write_text("seat_wait:\n  min_ack_delay_seconds: 0\n", encoding="utf-8")

    # 1. Verify canonical registered stream roster loads without inventing streams (epic:11254 -> anchor epic:6943).
    streams, reg_ok, pol_ok = cw.load_registered_streams()
    assert reg_ok is True
    assert pol_ok is True
    mach_anchor = next(anchor for anchor, spec in streams.items() if "epic:11254" in spec.stream_ids)
    assert streams[mach_anchor].name == "Machinery"

    now = datetime.now(UTC).replace(microsecond=0)
    clock = FakeClock(start_utc=now)
    def iso(delta_s: int) -> str:
        return (now + timedelta(seconds=delta_s)).isoformat().replace("+00:00", "Z")

    # Seed one active Machinery turn (T1), one active child worker with open PR #2953, and one merged PR #2950.
    _write_task(tasks, "turn-b01b-mach6", status="running", run_nonce="1" * 32, orchestrator_stream_id="epic:11254")
    child_live = {
        "schema_version": 2,
        "task_id": "turn-b01b-child1",
        "run_nonce": "2" * 32,
        "status": "running",
        "mode": "workspace-write",
        "parent_task_id": "turn-b01b-mach6",
        "parent_run_nonce": "1" * 32,
        "parent_stream": "epic:11254",
        "started_at": iso(-1800),
    }
    (tasks / "turn-b01b-child1.json").write_text(json.dumps(child_live), encoding="utf-8")
    child_merged = {
        "schema_version": 2,
        "task_id": "turn-b01b-child0",
        "run_nonce": "3" * 32,
        "status": "done",
        "mode": "workspace-write",
        "parent_task_id": "turn-b01b-mach6",
        "parent_run_nonce": "1" * 32,
        "parent_stream": "epic:11254",
        "started_at": iso(-7200),
        "finished_at": iso(-3600),
        "delivery_merge_sha": "a" * 40,
        "delivery_pr": "agentic-machinery/machinery#2950",
    }
    (tasks / "turn-b01b-child0.json").write_text(json.dumps(child_merged), encoding="utf-8")

    # Seed routine mail + decision mail for claude-cto to verify exact ownership & filing.
    routine_sre = _publish(
        plane,
        sender="sre-timers",
        kind="report",
        body=f"[sre-timers] learn-ukrainian-backup.service RECOVERED at {iso(-600)} (failing since unknown).\n",
    )
    decision_msg = _publish(
        plane,
        sender="turn-b01b-mach6",
        kind="message",
        body="question: Approve paid evaluation batch?",
    )

    leases: list[dict[str, Any]] = [
        {
            "stream_id": "epic:11254",
            "state": "active",
            "holder_harness": TURN_HOLDER_HARNESS,
            "holder_task_id": "turn-b01b-mach6",
            "holder_instance_id": "1" * 32,
            "expires_at": iso(7200),
            "heartbeat_at": iso(-60),
        }
    ]
    normal_pr_snapshot = cw.PrTelemetrySnapshot(
        available=True,
        state="fresh",
        reason=None,
        observed_at=iso(-30),
        repositories=(
            {
                "key": "machinery",
                "repository": "agentic-machinery/machinery",
                "status": "ok",
                "pull_requests": [
                    {
                        "number": 2953,
                        "task_reference": "turn-b01b-child1",
                        "draft": False,
                        "ci": "pending",
                        "review": "pending",
                        "merge_state": "clean",
                        "queue": None,
                    },
                    {
                        # Draft PR with failed CI must NOT wake a coordinator.
                        "number": 2999,
                        "task_reference": "turn-b01b-child1",
                        "draft": True,
                        "ci": "failure",
                        "review": "pending",
                        "merge_state": "dirty",
                        "queue": None,
                    },
                ],
            },
            {"key": "public", "repository": "learn-ukrainian/learn-ukrainian.github.io", "status": "ok", "pull_requests": []},
        ),
    )

    journal_entries: list[JournalRecord] = []
    # Restrict roster to 2 registered streams for crisp assertions while keeping canonical specs.
    test_roster = {k: streams[k] for k in (mach_anchor, "epic:7994") if k in streams}

    # Cycle 1 (Normal CI + routine mail + decision mail): 0 model calls, 0 PR wakes, reports pass Monitor _report_text.
    p1, ok1 = cw.run_coordinator_watch_cycle(
        root=plane,
        tasks_dir=tasks,
        apply=True,
        journal_writer=lambda rec: (journal_entries.append(rec), len(journal_entries))[1],
        roster_loader=lambda: (test_roster, True, True),
        lease_loader=lambda: list(leases),
        pr_snapshot_loader=lambda: normal_pr_snapshot,
        clock=clock.monotonic,
        utc_now=clock.utc_now,
    )
    assert ok1 is True
    assert p1["model_calls"] == 0
    assert p1["wakes"] == []
    mach = next(s for s in p1["streams"] if s["stream"] == mach_anchor)
    assert mach["owner_status"] == "eligible"
    assert mach["owner_recipient"] == "turn-b01b-mach6"
    assert mach["evidence_state"] == "fresh"
    assert mach["landed_prs"] == [2950]
    assert mach["report"]["schema"] == "coordinator-report.v1"
    assert mach["report"]["need"] == ""
    assert "PR #2950" in mach["report"]["landed"]
    # Deterministic reports are attributed to coordinator-watch, never impersonating a live turn ID (F7).
    assert all(r["sender"] == cw.WATCHER_SENDER for r in p1["reports_published"])
    # Verify every field of deterministic coordinator-report.v1 passes Monitor's exact _report_text contract!
    for field in ("landed", "moving", "stuck", "need"):
        assert _report_text(mach["report"][field]) is not None, field
    # Routine mail (sre-timers + published coordinator reports) filed; decision message preserved untouched!
    assert _delivery_row(plane, routine_sre.delivery_ids[0])["state"] == "acknowledged"
    assert _delivery_row(plane, decision_msg.delivery_ids[0])["state"] == "queued"
    assert _delivery_row(plane, decision_msg.delivery_ids[0])["attempt_count"] == 0

    # Cycle 2 (Identical quiet repeat 5 minutes later): 0 reports published, 0 wakes, 0 model calls.
    clock.advance(300.0)
    normal_pr_snapshot_2 = cw.PrTelemetrySnapshot(
        available=True,
        state="fresh",
        reason=None,
        observed_at=iso(270),
        repositories=normal_pr_snapshot.repositories,
    )
    p2, ok2 = cw.run_coordinator_watch_cycle(
        root=plane,
        tasks_dir=tasks,
        apply=True,
        journal_writer=lambda rec: (journal_entries.append(rec), len(journal_entries))[1],
        roster_loader=lambda: (test_roster, True, True),
        lease_loader=lambda: list(leases),
        pr_snapshot_loader=lambda: normal_pr_snapshot_2,
        clock=clock.monotonic,
        utc_now=clock.utc_now,
    )
    assert ok2 is True
    assert p2["model_calls"] == 0
    assert p2["reports_published"] == []
    assert p2["wakes"] == []
    assert all(s["report_action"] == "quiet_repeat" for s in p2["streams"])

    # Cycle 3 (Genuine blocking CI failure on PR #2953): exactly ONE wake delivered to current eligible owner T1!
    clock.advance(60.0)
    blocking_pr_snapshot = cw.PrTelemetrySnapshot(
        available=True,
        state="fresh",
        reason=None,
        observed_at=iso(330),
        repositories=(
            {
                "key": "machinery",
                "repository": "agentic-machinery/machinery",
                "status": "ok",
                "pull_requests": [
                    {
                        "number": 2953,
                        "task_reference": "turn-b01b-child1",
                        "draft": False,
                        "ci": "failure",
                        "review": "success",
                        "merge_state": "clean",
                        "queue": None,
                    },
                ],
            },
            {"key": "public", "repository": "learn-ukrainian/learn-ukrainian.github.io", "status": "ok", "pull_requests": []},
        ),
    )
    p3, ok3 = cw.run_coordinator_watch_cycle(
        root=plane,
        tasks_dir=tasks,
        apply=True,
        journal_writer=lambda rec: (journal_entries.append(rec), len(journal_entries))[1],
        roster_loader=lambda: (test_roster, True, True),
        lease_loader=lambda: list(leases),
        pr_snapshot_loader=lambda: blocking_pr_snapshot,
        clock=clock.monotonic,
        utc_now=clock.utc_now,
    )
    assert ok3 is True
    assert len(p3["wakes"]) == 1
    assert p3["wakes"][0]["recipient"] == "turn-b01b-mach6"
    assert p3["wakes"][0]["event_kind"] == "pr_ci_failed"
    assert p3["wakes"][0]["delivered"] is True
    assert p3["wakes"][0]["routed_to_fallback"] is False

    # Cycle 4 (Repeat identical blocking snapshot AND replayed older snapshot): ZERO duplicate wakes!
    clock.advance(60.0)
    p4, ok4 = cw.run_coordinator_watch_cycle(
        root=plane,
        tasks_dir=tasks,
        apply=True,
        journal_writer=lambda rec: (journal_entries.append(rec), len(journal_entries))[1],
        roster_loader=lambda: (test_roster, True, True),
        lease_loader=lambda: list(leases),
        pr_snapshot_loader=lambda: blocking_pr_snapshot,
        clock=clock.monotonic,
        utc_now=clock.utc_now,
    )
    assert ok4 is True
    assert p4["wakes"] == []

    # Replayed older snapshot (observed_at earlier than iso(330)): labeled stale, 0 wakes!
    replayed_snapshot = cw.PrTelemetrySnapshot(
        available=True,
        state="fresh",
        reason=None,
        observed_at=iso(240),
        repositories=blocking_pr_snapshot.repositories,
    )
    p_rep, ok_rep = cw.run_coordinator_watch_cycle(
        root=plane,
        tasks_dir=tasks,
        apply=True,
        journal_writer=lambda rec: (journal_entries.append(rec), len(journal_entries))[1],
        roster_loader=lambda: (test_roster, True, True),
        lease_loader=lambda: list(leases),
        pr_snapshot_loader=lambda: replayed_snapshot,
        clock=clock.monotonic,
        utc_now=clock.utc_now,
    )
    assert ok_rep is True
    assert p_rep["telemetry"]["pr_replayed"] is True
    assert p_rep["wakes"] == []
    mach_rep = next(s for s in p_rep["streams"] if s["stream"] == mach_anchor)
    assert mach_rep["evidence_state"] == "stale"

    # Cycle 5 (Owner replaced T1 -> T2): T1 gets ZERO wakes, replacement T2 gets EXACTLY ONE wake!
    _write_task(tasks, "turn-b01b-mach6", status="done", run_nonce="1" * 32, orchestrator_stream_id="epic:11254")
    _write_task(tasks, "turn-b01b-mach7", status="running", run_nonce="7" * 32, orchestrator_stream_id="epic:11254")
    leases[0] = {
        "stream_id": "epic:11254",
        "state": "active",
        "holder_harness": TURN_HOLDER_HARNESS,
        "holder_task_id": "turn-b01b-mach7",
        "holder_instance_id": "7" * 32,
        "expires_at": iso(10800),
        "heartbeat_at": iso(360),
    }
    clock.advance(60.0)
    blocking_pr_snapshot_t2 = cw.PrTelemetrySnapshot(
        available=True,
        state="fresh",
        reason=None,
        observed_at=iso(420),
        repositories=blocking_pr_snapshot.repositories,
    )
    p5, ok5 = cw.run_coordinator_watch_cycle(
        root=plane,
        tasks_dir=tasks,
        apply=True,
        journal_writer=lambda rec: (journal_entries.append(rec), len(journal_entries))[1],
        roster_loader=lambda: (test_roster, True, True),
        lease_loader=lambda: list(leases),
        pr_snapshot_loader=lambda: blocking_pr_snapshot_t2,
        clock=clock.monotonic,
        utc_now=clock.utc_now,
    )
    assert ok5 is True
    mach5 = next(s for s in p5["streams"] if s["stream"] == mach_anchor)
    assert mach5["owner_status"] == "replaced"
    assert mach5["owner_recipient"] == "turn-b01b-mach7"
    assert len(p5["wakes"]) == 1
    assert p5["wakes"][0]["recipient"] == "turn-b01b-mach7"
    assert p5["wakes"][0]["delivered"] is True

    # Cycle 6 (Owner unavailable — expired lease — with new merge conflict on PR #2953):
    # Dead/expired turn gets ZERO wakes; escalates ONCE to claude-cto fallback with non-empty need!
    leases[0] = {
        "stream_id": "epic:11254",
        "state": "expired",
        "holder_harness": TURN_HOLDER_HARNESS,
        "holder_task_id": "turn-b01b-mach7",
        "holder_instance_id": "7" * 32,
        "expires_at": iso(-3600),
        "heartbeat_at": iso(-3900),
    }
    clock.advance(60.0)
    conflict_snapshot = cw.PrTelemetrySnapshot(
        available=True,
        state="fresh",
        reason=None,
        observed_at=iso(480),
        repositories=(
            {
                "key": "machinery",
                "repository": "agentic-machinery/machinery",
                "status": "ok",
                "pull_requests": [
                    {
                        "number": 2953,
                        "task_reference": "turn-b01b-child1",
                        "draft": False,
                        "ci": "success",
                        "review": "success",
                        "merge_state": "dirty",
                        "queue": None,
                    },
                ],
            },
            {"key": "public", "repository": "learn-ukrainian/learn-ukrainian.github.io", "status": "ok", "pull_requests": []},
        ),
    )
    p6, ok6 = cw.run_coordinator_watch_cycle(
        root=plane,
        tasks_dir=tasks,
        apply=True,
        journal_writer=lambda rec: (journal_entries.append(rec), len(journal_entries))[1],
        roster_loader=lambda: (test_roster, True, True),
        lease_loader=lambda: list(leases),
        pr_snapshot_loader=lambda: conflict_snapshot,
        clock=clock.monotonic,
        utc_now=clock.utc_now,
    )
    assert ok6 is True
    mach6 = next(s for s in p6["streams"] if s["stream"] == mach_anchor)
    assert mach6["owner_status"] == "unavailable"
    assert mach6["owner_recipient"] is None
    assert mach6["report"]["need"] == ""
    assert "merge conflicts" in mach6["report"]["stuck"]
    assert len(p6["wakes"]) == 1
    assert p6["wakes"][0]["recipient"] == "claude-cto"
    assert p6["wakes"][0]["routed_to_fallback"] is True
    assert p6["wakes"][0]["event_kind"] == "pr_merge_conflict"

    # Cycle 7 (Lost telemetry): explicitly labeled unknown, ONE coalesced telemetry_degraded wake (F5), 0 on repeat!
    clock.advance(60.0)
    lost_snapshot = cw.PrTelemetrySnapshot(
        available=False,
        state="lost",
        reason="github_unavailable",
        observed_at=None,
        repositories=(),
    )
    p7, ok7 = cw.run_coordinator_watch_cycle(
        root=plane,
        tasks_dir=tasks,
        apply=True,
        journal_writer=lambda rec: (journal_entries.append(rec), len(journal_entries))[1],
        roster_loader=lambda: (test_roster, True, True),
        lease_loader=lambda: list(leases),
        pr_snapshot_loader=lambda: lost_snapshot,
        clock=clock.monotonic,
        utc_now=clock.utc_now,
    )
    assert ok7 is True
    assert all(s["evidence_state"] == "unknown" for s in p7["streams"])
    assert all("unknown" in s["report"]["moving"].lower() for s in p7["streams"])
    assert len(p7["wakes"]) == 1
    assert p7["wakes"][0]["event_kind"] == "telemetry_degraded"
    assert sorted(p7["wakes"][0]["affected_streams"]) == sorted(test_roster)

    # Repeat lost telemetry cycle must NOT replay telemetry_degraded wakes.
    clock.advance(60.0)
    p8, ok8 = cw.run_coordinator_watch_cycle(
        root=plane,
        tasks_dir=tasks,
        apply=True,
        journal_writer=lambda rec: (journal_entries.append(rec), len(journal_entries))[1],
        roster_loader=lambda: (test_roster, True, True),
        lease_loader=lambda: list(leases),
        pr_snapshot_loader=lambda: lost_snapshot,
        clock=clock.monotonic,
        utc_now=clock.utc_now,
    )
    assert ok8 is True
    assert p8["wakes"] == []

    # Non-HTTP monitor URLs are refused fail-closed before urllib opens anything.
    bad_url = cw.fetch_pr_telemetry_from_monitor("file:///etc/passwd")
    assert bad_url.available is False
    assert bad_url.state == "lost"
    assert bad_url.reason == "invalid_monitor_url"


def test_coordinator_watch_queue_ejection_failed_child_and_no_approval_or_merge_authority(
    isolated_env: tuple[Path, Path, Path],
) -> None:
    """Defect class: merge-queue ejection or failed child worker misses wake, or watcher claims approval/merge authority."""
    from lu_machinery.fleet_comms import coordinator_watch as cw
    from lu_machinery.session_streams.store import TURN_HOLDER_HARNESS

    plane, tasks, config_dir = isolated_env
    (config_dir / "fleet_communications.yaml").write_text("seat_wait:\n  min_ack_delay_seconds: 0\n", encoding="utf-8")
    streams, reg_ok, _ = cw.load_registered_streams()
    assert reg_ok is True
    mach_anchor = next(anchor for anchor, spec in streams.items() if "epic:11254" in spec.stream_ids)
    test_roster = {mach_anchor: streams[mach_anchor]}

    now = datetime.now(UTC).replace(microsecond=0)
    clock = FakeClock(start_utc=now)
    def iso(delta_s: int) -> str:
        return (now + timedelta(seconds=delta_s)).isoformat().replace("+00:00", "Z")

    _write_task(tasks, "turn-q1-mach", status="running", run_nonce="1" * 32, orchestrator_stream_id="epic:11254")
    (tasks / "turn-q1-child.json").write_text(
        json.dumps({
            "schema_version": 2,
            "task_id": "turn-q1-child",
            "run_nonce": "2" * 32,
            "status": "running",
            "mode": "workspace-write",
            "parent_task_id": "turn-q1-mach",
            "parent_run_nonce": "1" * 32,
            "parent_stream": "epic:11254",
            "started_at": iso(-900),
        }),
        encoding="utf-8",
    )
    leases = [{
        "stream_id": "epic:11254",
        "state": "active",
        "holder_harness": TURN_HOLDER_HARNESS,
        "holder_task_id": "turn-q1-mach",
        "holder_instance_id": "1" * 32,
        "expires_at": iso(7200),
        "heartbeat_at": iso(-60),
    }]

    # Cycle 1: PR #2960 is healthy in the merge queue -> 0 wakes.
    queued_snap = cw.PrTelemetrySnapshot(
        available=True,
        state="fresh",
        reason=None,
        observed_at=iso(-30),
        repositories=(
            {
                "key": "machinery",
                "repository": "agentic-machinery/machinery",
                "status": "ok",
                "pull_requests": [{
                    "number": 2960,
                    "task_reference": "turn-q1-child",
                    "draft": False,
                    "ci": "success",
                    "review": "success",
                    "merge_state": "clean",
                    "queue": {"position": 1, "state": "queued"},
                }],
            },
        ),
    )
    p1, ok1 = cw.run_coordinator_watch_cycle(
        root=plane,
        tasks_dir=tasks,
        apply=True,
        journal_writer=lambda _r: 1,
        roster_loader=lambda: (test_roster, True, True),
        lease_loader=lambda: leases,
        pr_snapshot_loader=lambda: queued_snap,
        clock=clock.monotonic,
        utc_now=clock.utc_now,
    )
    assert ok1 is True
    assert p1["wakes"] == []

    # Cycle 2: PR #2960 is ejected from merge queue AND child fails -> wakes current coordinator once each.
    clock.advance(60.0)
    (tasks / "turn-q1-child.json").write_text(
        json.dumps({
            "schema_version": 2,
            "task_id": "turn-q1-child",
            "run_nonce": "2" * 32,
            "status": "failed",
            "mode": "workspace-write",
            "parent_task_id": "turn-q1-mach",
            "parent_run_nonce": "1" * 32,
            "parent_stream": "epic:11254",
            "started_at": iso(-900),
            "finished_at": iso(30),
        }),
        encoding="utf-8",
    )
    ejected_snap = cw.PrTelemetrySnapshot(
        available=True,
        state="fresh",
        reason=None,
        observed_at=iso(40),
        repositories=(
            {
                "key": "machinery",
                "repository": "agentic-machinery/machinery",
                "status": "ok",
                "pull_requests": [{
                    "number": 2960,
                    "task_reference": "turn-q1-child",
                    "draft": False,
                    "ci": "success",
                    "review": "success",
                    "merge_state": "clean",
                    "queue": None,
                }],
            },
        ),
    )
    p2, ok2 = cw.run_coordinator_watch_cycle(
        root=plane,
        tasks_dir=tasks,
        apply=True,
        journal_writer=lambda _r: 2,
        roster_loader=lambda: (test_roster, True, True),
        lease_loader=lambda: leases,
        pr_snapshot_loader=lambda: ejected_snap,
        clock=clock.monotonic,
        utc_now=clock.utc_now,
    )
    assert ok2 is True
    kinds = {w["event_kind"] for w in p2["wakes"]}
    assert kinds == {"pr_queue_ejected", "child_task_failed"}
    assert all(w["recipient"] == "turn-q1-mach" and w["delivered"] is True for w in p2["wakes"])
    # Verify delivered wake payload carries advisory_wake_only (no approval or merge authority).
    with AuthorityService(root=plane) as service:
        for wake in p2["wakes"]:
            body = json.loads(service.read_message_body(wake["message_id"]))
            assert body["schema"] == "coordinator-wake.v1"
            assert body["authority"] == "advisory_wake_only"


def test_coordinator_watch_served_row_transitions_repeat_outages_retry_partial_http_and_truncated_reply(
    isolated_env: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: served PR rows drop later CI failures or replay on merge_state flips (F1),
    transient merge_state=unknown replays merge-conflict/gate-blocked wakes (F9),
    continuous outages with flickering lost/stale labels replay wakes (F10),
    repeat telemetry outages reuse idempotency keys (F2), old failures wake CTO hourly (F3),
    stale-header partial repo responses hide healthy-repo CI failures (F4), failed publishes lose
    transitions (F6), or truncated Monitor HTTP replies crash the cycle (F8).
    """
    import http.server
    import threading

    from lu_machinery.fleet_comms import coordinator_watch as cw
    from lu_machinery.session_streams.store import TURN_HOLDER_HARNESS

    plane, tasks, config_dir = isolated_env
    (config_dir / "fleet_communications.yaml").write_text("seat_wait:\n  min_ack_delay_seconds: 0\n", encoding="utf-8")
    streams, reg_ok, _ = cw.load_registered_streams()
    assert reg_ok is True
    mach_anchor = next(anchor for anchor, spec in streams.items() if "epic:11254" in spec.stream_ids)
    test_roster = {mach_anchor: streams[mach_anchor], "epic:7994": streams["epic:7994"]}

    now = datetime.now(UTC).replace(microsecond=0)
    clock = FakeClock(start_utc=now)

    def iso(delta_s: int) -> str:
        return (now + timedelta(seconds=delta_s)).isoformat().replace("+00:00", "Z")

    _write_task(tasks, "turn-r2-mach", status="running", run_nonce="1" * 32, orchestrator_stream_id="epic:11254")
    (tasks / "turn-r2-child.json").write_text(
        json.dumps({
            "schema_version": 2,
            "task_id": "turn-r2-child",
            "run_nonce": "2" * 32,
            "status": "running",
            "mode": "workspace-write",
            "parent_task_id": "turn-r2-mach",
            "parent_run_nonce": "1" * 32,
            "parent_stream": "epic:11254",
            "started_at": iso(-600),
        }),
        encoding="utf-8",
    )
    leases = [{
        "stream_id": "epic:11254",
        "state": "active",
        "holder_harness": TURN_HOLDER_HARNESS,
        "holder_task_id": "turn-r2-mach",
        "holder_instance_id": "1" * 32,
        "expires_at": iso(14400),
        "heartbeat_at": iso(-30),
    }]

    def pr_snap(delta_s: int, *, ci: str, merge_state: str, queue: dict[str, Any] | None = None) -> cw.PrTelemetrySnapshot:
        return cw.PrTelemetrySnapshot(
            available=True,
            state="fresh",
            reason=None,
            observed_at=iso(delta_s),
            repositories=(
                {
                    "key": "machinery",
                    "repository": "agentic-machinery/machinery",
                    "status": "ok",
                    "pull_requests": [{
                        "number": 2970,
                        "task_reference": "turn-r2-child",
                        "draft": False,
                        "ci": ci,
                        "review": "success",
                        "merge_state": merge_state,
                        "queue": queue,
                    }],
                },
                {"key": "public", "repository": "learn-ukrainian/learn-ukrainian.github.io", "status": "ok", "pull_requests": []},
            ),
        )

    # F1: Served row shape (no head_sha/_head_branch).
    # Unchanged CI failure across merge_state flips (blocked -> unknown -> unstable -> behind) wakes ONLY ONCE!
    snap_f1 = pr_snap(-10, ci="failure", merge_state="blocked")
    r1, _ = cw.run_coordinator_watch_cycle(
        root=plane, tasks_dir=tasks, apply=True, journal_writer=lambda _r: 1,
        roster_loader=lambda: (test_roster, True, True), lease_loader=lambda: leases,
        pr_snapshot_loader=lambda: snap_f1, clock=clock.monotonic, utc_now=clock.utc_now,
    )
    assert len(r1["wakes"]) == 1 and r1["wakes"][0]["event_kind"] == "pr_ci_failed"
    for idx, ms in enumerate(("unknown", "unstable", "behind"), start=1):
        clock.advance(10.0)
        snap_flip = pr_snap(-10 + idx * 10, ci="failure", merge_state=ms)
        r_flip, _ = cw.run_coordinator_watch_cycle(
            root=plane, tasks_dir=tasks, apply=True, journal_writer=lambda _r: 1,
            roster_loader=lambda: (test_roster, True, True), lease_loader=lambda: leases,
            pr_snapshot_loader=lambda snap=snap_flip: snap, clock=clock.monotonic, utc_now=clock.utc_now,
        )
        assert r_flip["wakes"] == [], f"replayed wake on merge_state={ms}"

    # CI clears (pending) then fails again on a new push -> delivers a SECOND wake (occ2)!
    clock.advance(10.0)
    snap_pending = pr_snap(30, ci="pending", merge_state="clean")
    r_pend, _ = cw.run_coordinator_watch_cycle(
        root=plane, tasks_dir=tasks, apply=True, journal_writer=lambda _r: 1,
        roster_loader=lambda: (test_roster, True, True), lease_loader=lambda: leases,
        pr_snapshot_loader=lambda: snap_pending, clock=clock.monotonic, utc_now=clock.utc_now,
    )
    assert r_pend["wakes"] == []

    clock.advance(10.0)
    snap_fail2 = pr_snap(40, ci="failure", merge_state="clean")
    r_fail2, _ = cw.run_coordinator_watch_cycle(
        root=plane, tasks_dir=tasks, apply=True, journal_writer=lambda _r: 1,
        roster_loader=lambda: (test_roster, True, True), lease_loader=lambda: leases,
        pr_snapshot_loader=lambda: snap_fail2, clock=clock.monotonic, utc_now=clock.utc_now,
    )
    assert len(r_fail2["wakes"]) == 1
    assert r_fail2["wakes"][0]["event_kind"] == "pr_ci_failed"
    assert ":occ2" in r_fail2["wakes"][0]["event_key"]

    # F2: Telemetry outage -> recovery -> second identical outage creates TWO distinct deliveries in authority_deliveries!
    def _count_outage_deliveries() -> int:
        with AuthorityService(root=plane) as service:
            row = service.store.connection.execute(
                "SELECT COUNT(*) FROM authority_deliveries d "
                "JOIN comms_messages m USING (message_id) "
                "WHERE m.sender = 'coordinator-watch' AND m.kind = 'request' "
                "AND d.recipient = 'claude-cto'"
            ).fetchone()
            return int(row[0])

    lost = cw.PrTelemetrySnapshot(available=False, state="lost", reason="monitor_down", observed_at=None, repositories=())
    clock.advance(10.0)
    ro1, _ = cw.run_coordinator_watch_cycle(
        root=plane, tasks_dir=tasks, apply=True, journal_writer=lambda _r: 1,
        roster_loader=lambda: (test_roster, True, True), lease_loader=lambda: leases,
        pr_snapshot_loader=lambda: lost, clock=clock.monotonic, utc_now=clock.utc_now,
    )
    assert any(w["recipient"] == "claude-cto" and w["delivered"] is True for w in ro1["wakes"])
    count_after_outage1 = _count_outage_deliveries()

    # Recover
    clock.advance(10.0)
    snap_rec = pr_snap(60, ci="success", merge_state="clean", queue=None)
    cw.run_coordinator_watch_cycle(
        root=plane, tasks_dir=tasks, apply=True, journal_writer=lambda _r: 1,
        roster_loader=lambda: (test_roster, True, True), lease_loader=lambda: leases,
        pr_snapshot_loader=lambda: snap_rec, clock=clock.monotonic, utc_now=clock.utc_now,
    )

    # Second identical outage must create a brand-new delivery row (occ2), not an idempotent replay!
    clock.advance(10.0)
    ro2, _ = cw.run_coordinator_watch_cycle(
        root=plane, tasks_dir=tasks, apply=True, journal_writer=lambda _r: 1,
        roster_loader=lambda: (test_roster, True, True), lease_loader=lambda: leases,
        pr_snapshot_loader=lambda: lost, clock=clock.monotonic, utc_now=clock.utc_now,
    )
    assert any(w["recipient"] == "claude-cto" and ":occ2" in w["event_key"] and w["delivered"] is True for w in ro2["wakes"])
    assert _count_outage_deliveries() == count_after_outage1 + 1

    # F10: Continuous outage flickering between lost/reason and stale without recovery emits ZERO extra wakes!
    for flicker_snap in (
        cw.PrTelemetrySnapshot(available=False, state="lost", reason="timeout", observed_at=None, repositories=()),
        cw.PrTelemetrySnapshot(available=False, state="stale", reason="pr_telemetry_stale", observed_at=None, repositories=()),
        cw.PrTelemetrySnapshot(available=False, state="lost", reason="monitor_down", observed_at=None, repositories=()),
    ):
        clock.advance(10.0)
        rf, _ = cw.run_coordinator_watch_cycle(
            root=plane, tasks_dir=tasks, apply=True, journal_writer=lambda _r: 1,
            roster_loader=lambda: (test_roster, True, True), lease_loader=lambda: leases,
            pr_snapshot_loader=lambda snap=flicker_snap: snap, clock=clock.monotonic, utc_now=clock.utc_now,
        )
        assert rf["wakes"] == []
    assert _count_outage_deliveries() == count_after_outage1 + 1

    # F9: Transient merge_state='unknown' preserves conflict and gate-blocked state without re-waking,
    # while a real resolution ('clean') followed by a new failure wakes again!
    clock.advance(10.0)
    snap_dirty1 = pr_snap(75, ci="success", merge_state="dirty")
    rd1, _ = cw.run_coordinator_watch_cycle(
        root=plane, tasks_dir=tasks, apply=True, journal_writer=lambda _r: 1,
        roster_loader=lambda: (test_roster, True, True), lease_loader=lambda: leases,
        pr_snapshot_loader=lambda: snap_dirty1, clock=clock.monotonic, utc_now=clock.utc_now,
    )
    assert [w["event_kind"] for w in rd1["wakes"]] == ["pr_merge_conflict"]
    for step_idx, ms in enumerate(("unknown", "dirty", "unknown", "dirty"), start=1):
        clock.advance(5.0)
        snap_step = pr_snap(75 + step_idx, ci="success", merge_state=ms)
        rstep, _ = cw.run_coordinator_watch_cycle(
            root=plane, tasks_dir=tasks, apply=True, journal_writer=lambda _r: 1,
            roster_loader=lambda: (test_roster, True, True), lease_loader=lambda: leases,
            pr_snapshot_loader=lambda snap=snap_step: snap, clock=clock.monotonic, utc_now=clock.utc_now,
        )
        assert rstep["wakes"] == [], f"spurious wake on dirty/unknown transition {ms}"
    # Clear to 'clean', then become 'dirty' again -> MUST deliver a second wake (occ2)!
    clock.advance(5.0)
    snap_clean_mid = pr_snap(79, ci="success", merge_state="clean")
    cw.run_coordinator_watch_cycle(
        root=plane, tasks_dir=tasks, apply=True, journal_writer=lambda _r: 1,
        roster_loader=lambda: (test_roster, True, True), lease_loader=lambda: leases,
        pr_snapshot_loader=lambda: snap_clean_mid, clock=clock.monotonic, utc_now=clock.utc_now,
    )
    clock.advance(5.0)
    snap_dirty2 = pr_snap(80, ci="success", merge_state="dirty")
    rd2, _ = cw.run_coordinator_watch_cycle(
        root=plane, tasks_dir=tasks, apply=True, journal_writer=lambda _r: 1,
        roster_loader=lambda: (test_roster, True, True), lease_loader=lambda: leases,
        pr_snapshot_loader=lambda: snap_dirty2, clock=clock.monotonic, utc_now=clock.utc_now,
    )
    assert len(rd2["wakes"]) == 1 and rd2["wakes"][0]["event_kind"] == "pr_merge_conflict"
    assert ":occ2" in rd2["wakes"][0]["event_key"]

    # Same F9 check for blocked -> unknown -> blocked (1 wake), and blocked -> ci=pending -> blocked (2 wakes).
    clock.advance(5.0)
    snap_blk1 = pr_snap(81, ci="success", merge_state="blocked")
    rb1, _ = cw.run_coordinator_watch_cycle(
        root=plane, tasks_dir=tasks, apply=True, journal_writer=lambda _r: 1,
        roster_loader=lambda: (test_roster, True, True), lease_loader=lambda: leases,
        pr_snapshot_loader=lambda: snap_blk1, clock=clock.monotonic, utc_now=clock.utc_now,
    )
    assert [w["event_kind"] for w in rb1["wakes"]] == ["pr_gate_blocked"]
    for step_idx, ms in enumerate(("unknown", "blocked"), start=1):
        clock.advance(5.0)
        snap_bstep = pr_snap(81 + step_idx, ci="success", merge_state=ms)
        rbstep, _ = cw.run_coordinator_watch_cycle(
            root=plane, tasks_dir=tasks, apply=True, journal_writer=lambda _r: 1,
            roster_loader=lambda: (test_roster, True, True), lease_loader=lambda: leases,
            pr_snapshot_loader=lambda snap=snap_bstep: snap, clock=clock.monotonic, utc_now=clock.utc_now,
        )
        assert rbstep["wakes"] == [], f"spurious wake on blocked/unknown transition {ms}"
    # Clear gate-blocked via ci='pending', then return to ci='success' + merge_state='blocked' -> MUST wake again (occ2)!
    clock.advance(5.0)
    snap_bpending = pr_snap(84, ci="pending", merge_state="unknown")
    cw.run_coordinator_watch_cycle(
        root=plane, tasks_dir=tasks, apply=True, journal_writer=lambda _r: 1,
        roster_loader=lambda: (test_roster, True, True), lease_loader=lambda: leases,
        pr_snapshot_loader=lambda: snap_bpending, clock=clock.monotonic, utc_now=clock.utc_now,
    )
    clock.advance(5.0)
    snap_blk2 = pr_snap(85, ci="success", merge_state="blocked")
    rb2, _ = cw.run_coordinator_watch_cycle(
        root=plane, tasks_dir=tasks, apply=True, journal_writer=lambda _r: 1,
        roster_loader=lambda: (test_roster, True, True), lease_loader=lambda: leases,
        pr_snapshot_loader=lambda: snap_blk2, clock=clock.monotonic, utc_now=clock.utc_now,
    )
    assert len(rb2["wakes"]) == 1 and rb2["wakes"][0]["event_kind"] == "pr_gate_blocked"
    assert ":occ2" in rb2["wakes"][0]["event_key"]

    # F6: Failed publish on queue-ejection cycle retries and delivers on the next healthy cycle!
    clock.advance(10.0)
    snap_requeued = pr_snap(100, ci="success", merge_state="clean", queue={"position": 1, "state": "queued"})
    cw.run_coordinator_watch_cycle(
        root=plane, tasks_dir=tasks, apply=True, journal_writer=lambda _r: 1,
        roster_loader=lambda: (test_roster, True, True), lease_loader=lambda: leases,
        pr_snapshot_loader=lambda: snap_requeued, clock=clock.monotonic, utc_now=clock.utc_now,
    )
    real_pub = cw._publish_authority_message
    monkeypatch.setattr(cw, "_publish_authority_message", lambda **_kw: (None, None, "publish_failed:OperationalError"))
    clock.advance(10.0)
    snap_ejected = pr_snap(110, ci="success", merge_state="clean", queue=None)
    r_fail_pub, _ = cw.run_coordinator_watch_cycle(
        root=plane, tasks_dir=tasks, apply=True, journal_writer=lambda _r: 1,
        roster_loader=lambda: (test_roster, True, True), lease_loader=lambda: leases,
        pr_snapshot_loader=lambda: snap_ejected, clock=clock.monotonic, utc_now=clock.utc_now,
    )
    assert len(r_fail_pub["wakes"]) == 1 and r_fail_pub["wakes"][0]["delivered"] is False

    # Next cycle with healthy store retries and delivers the queue-ejection wake!
    monkeypatch.setattr(cw, "_publish_authority_message", real_pub)
    clock.advance(10.0)
    snap_ejected2 = pr_snap(120, ci="success", merge_state="clean", queue=None)
    r_retry_ok, _ = cw.run_coordinator_watch_cycle(
        root=plane, tasks_dir=tasks, apply=True, journal_writer=lambda _r: 1,
        roster_loader=lambda: (test_roster, True, True), lease_loader=lambda: leases,
        pr_snapshot_loader=lambda: snap_ejected2, clock=clock.monotonic, utc_now=clock.utc_now,
    )
    assert len(r_retry_ok["wakes"]) == 1
    assert r_retry_ok["wakes"][0]["event_kind"] == "pr_queue_ejected"
    assert r_retry_ok["wakes"][0]["delivered"] is True

    # F6 (outage retry): Failed publish on a telemetry outage retries and delivers on the next healthy cycle!
    clock.advance(10.0)
    monkeypatch.setattr(cw, "_publish_authority_message", lambda **_kw: (None, None, "publish_failed:OperationalError"))
    r_outage_fail, _ = cw.run_coordinator_watch_cycle(
        root=plane, tasks_dir=tasks, apply=True, journal_writer=lambda _r: 1,
        roster_loader=lambda: (test_roster, True, True), lease_loader=lambda: leases,
        pr_snapshot_loader=lambda: lost, clock=clock.monotonic, utc_now=clock.utc_now,
    )
    assert any(w["event_kind"] == "telemetry_degraded" and w["delivered"] is False for w in r_outage_fail["wakes"])
    monkeypatch.setattr(cw, "_publish_authority_message", real_pub)
    clock.advance(10.0)
    r_outage_retry, _ = cw.run_coordinator_watch_cycle(
        root=plane, tasks_dir=tasks, apply=True, journal_writer=lambda _r: 1,
        roster_loader=lambda: (test_roster, True, True), lease_loader=lambda: leases,
        pr_snapshot_loader=lambda: lost, clock=clock.monotonic, utc_now=clock.utc_now,
    )
    assert any(w["event_kind"] == "telemetry_degraded" and w["delivered"] is True for w in r_outage_retry["wakes"])

    # F3: One failed child with no live lease over 3 hourly cycles produces 1 wake and 0 unfiled status reports!
    _write_task(tasks, "turn-r2-words", status="done", run_nonce="8" * 32, orchestrator_stream_id="epic:7994")
    (tasks / "turn-r2-failed.json").write_text(
        json.dumps({
            "schema_version": 2,
            "task_id": "turn-r2-failed",
            "run_nonce": "9" * 32,
            "status": "failed",
            "mode": "workspace-write",
            "parent_task_id": "turn-r2-words",
            "parent_run_nonce": "8" * 32,
            "parent_stream": "epic:7994",
            "started_at": iso(0),
            "finished_at": iso(95),
        }),
        encoding="utf-8",
    )
    child_wakes = 0
    for hour in range(3):
        clock.advance(3700.0)
        snap_h = pr_snap(100 + (hour + 1) * 3700, ci="success", merge_state="clean", queue=None)
        rh, _ = cw.run_coordinator_watch_cycle(
            root=plane, tasks_dir=tasks, apply=True, journal_writer=lambda _r: 1,
            roster_loader=lambda: ({"epic:7994": streams["epic:7994"]}, True, True),
            lease_loader=lambda: [],
            pr_snapshot_loader=lambda snap=snap_h: snap, clock=clock.monotonic, utc_now=clock.utc_now,
        )
        child_wakes += sum(1 for w in rh["wakes"] if w["event_kind"] == "child_task_failed")
        assert rh["streams"][0]["report"]["need"] == ""
    assert child_wakes == 1
    with AuthorityService(root=plane) as service:
        unfiled_status = service.store.connection.execute(
            "SELECT COUNT(*) FROM authority_deliveries d "
            "JOIN comms_messages m USING (message_id) "
            "WHERE d.recipient = 'claude-cto' AND m.kind = 'status' AND d.state != 'acknowledged'"
        ).fetchone()[0]
    assert int(unfiled_status) == 0

    # F4 & F8: Real local HTTP server testing (a) X-Snapshot-State: stale partial repo payload keeps healthy repo active,
    # and (b) truncated HTTP reply shorter than Content-Length (IncompleteRead) returns typed lost snapshot without crashing.
    partial_body = json.dumps({
        "status": "ok",
        "observed_at": iso(12000),
        "repositories": [
            {
                "key": "machinery",
                "repository": "agentic-machinery/machinery",
                "status": "ok",
                "pull_requests": [{
                    "number": 2971,
                    "task_reference": "turn-r2-child",
                    "draft": False,
                    "ci": "failure",
                    "review": "success",
                    "merge_state": "clean",
                    "queue": None,
                }],
            },
            {"key": "public", "repository": "learn-ukrainian/learn-ukrainian.github.io", "status": "unknown", "reason": "rate_limit", "pull_requests": []},
        ],
    }).encode("utf-8")
    mode_box = {"mode": "partial"}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if mode_box["mode"] == "partial":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("X-Snapshot-State", "stale")
                self.send_header("Content-Length", str(len(partial_body)))
                self.end_headers()
                self.wfile.write(partial_body)
            else:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("X-Snapshot-State", "fresh")
                self.send_header("Content-Length", "500")
                self.end_headers()
                self.wfile.write(b'{"status": "ok", "truncated')

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    for proxy_var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(proxy_var, raising=False)
    try:
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        # F4: Partial stale header still returns available=True so machinery PR #2971 CI failure wakes!
        partial_snap = cw.fetch_pr_telemetry_from_monitor(base_url)
        assert partial_snap.available is True
        assert partial_snap.state == "partial"
        clock.utc = now + timedelta(seconds=12010)
        leases[0]["expires_at"] = iso(20000)
        r_part, _ = cw.run_coordinator_watch_cycle(
            root=plane, tasks_dir=tasks, apply=True, journal_writer=lambda _r: 1,
            roster_loader=lambda: (test_roster, True, True), lease_loader=lambda: leases,
            pr_snapshot_loader=lambda: partial_snap, clock=clock.monotonic, utc_now=clock.utc_now,
        )
        assert any(w["event_kind"] == "pr_ci_failed" and w["recipient"] == "turn-r2-mach" for w in r_part["wakes"])

        # F8: Truncated reply returns typed lost snapshot instead of raising http.client.IncompleteRead.
        mode_box["mode"] = "truncated"
        trunc_snap = cw.fetch_pr_telemetry_from_monitor(base_url)
        assert trunc_snap.available is False
        assert trunc_snap.state == "lost"
        assert "IncompleteRead" in (trunc_snap.reason or "")
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("exhausted", [False, True])
def test_stop_wakes_seat_even_if_routine_or_past_attempt_budget(isolated_env, exhausted):
    """Filing an order as an hourly report or ignoring a lost final lease leaves a seat asleep."""
    from dataclasses import replace

    plane, tasks, _ = isolated_env
    sender = "turn-0aaa-words2"
    _write_task(tasks, sender, status="running", run_nonce="5" * 32, orchestrator_stream_id="epic:7994")
    order = _publish(plane, sender=sender, kind="stop", body=_coord_report(need=""))
    if exhausted:
        with AuthorityService(root=plane) as service:
            service.claim_next_delivery("claude-cto", "lost", now="2000-01-01T00:00:00Z")
            service.store.connection.execute(
                "UPDATE authority_deliveries SET attempt_count = ? WHERE delivery_id = ?",
                (seat_wait._DEFAULT_MAX_ATTEMPTS, order.delivery_ids[0]),
            )
            service.store.connection.commit()
    cfg = load_seat_wait_config()
    rules = tuple(replace(rule, kinds=("stop",)) for rule in cfg.routine_mail_rules)
    clock = FakeClock()
    payload, ok = run_seat_wait(
        recipient="claude-cto", timeout=1, root=plane, tasks_dir=tasks,
        worker_id="seat", config=replace(cfg, routine_mail_rules=rules),
        journal_writer=lambda _: pytest.fail("filed a stop without waking the seat"),
        clock=clock.monotonic, sleep_fn=clock.sleep, utc_now=clock.utc_now,
    )
    assert ok and payload["event"] == "mail" and payload["mail"]["message_id"] == order.message_id


def test_lead_seat_files_routine_mail_and_delivers_real_mail_in_same_wake(
    isolated_env: tuple[Path, Path, Path],
) -> None:
    """Defect class: lead seats lack routine-mail filing or still need a second receive turn for real mail (#3909)."""
    plane, tasks, _ = isolated_env
    _write_worker_task(tasks, "lead-cheap", status="running", run_nonce="6" * 32, orchestrator_stream_id="epic:6943", repo=None)
    clock = FakeClock()
    journal_entries: list[JournalRecord] = []

    def fake_writer(rec: JournalRecord) -> int:
        journal_entries.append(rec)
        return 400 + len(journal_entries)

    cfg = load_seat_wait_config()
    lead_slot = "claude-infra"
    lead_worker = "claude-infra-sess1"

    # Publish one routine SRE report and one urgent worker question to the lead's inbox.
    _publish(
        plane,
        sender="sre-timers",
        recipient=lead_slot,
        kind="report",
        body="[sre-timers] backup-check OK: all green",
    )
    urgent = _publish(
        plane,
        sender="infra-worker-1",
        recipient=lead_slot,
        kind="question",
        body="question: grant path foo.py?",
    )

    payload, ok = run_seat_wait(
        recipient=lead_slot,
        timeout=5.0,
        deliver_mail=True,
        root=plane,
        tasks_dir=tasks,
        worker_id=lead_worker,
        config=cfg,
        journal_writer=fake_writer,
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok is True
    assert payload["event"] == "mail"
    assert payload["content_included"] is True
    assert payload["recipient"] == lead_slot
    # Routine mail was filed silently in the same tick; only the real question woke the lead with body and fence.
    assert len(journal_entries) == 1
    assert journal_entries[0].author_seat == lead_worker
    assert len(payload["deliveries"]) == 1
    delivered = payload["deliveries"][0]
    assert delivered["message_id"] == urgent.message_id
    assert delivered["body"] == "question: grant path foo.py?"
    assert delivered["fence_token"] == 1
    assert payload["mail"]["body"] == "question: grant path foo.py?"
    assert payload["mail"]["fence_token"] == 1

    # Lead settles the real mail directly with the fence token from the wake — no second receive turn.
    with AuthorityService(root=plane) as service:
        acked = service.acknowledge_delivery(
            delivered["delivery_id"], worker_id=lead_worker, fence_token=delivered["fence_token"]
        )
    assert acked.state == "acknowledged"

    # Next wait after the 15s delay finishes acknowledging the routine delivery using seat-wait-effect.
    clock.advance(20.0)
    payload_next, ok_next = run_seat_wait(
        recipient=lead_slot,
        timeout=1.0,
        deliver_mail=True,
        root=plane,
        tasks_dir=tasks,
        worker_id=lead_worker,
        config=cfg,
        journal_writer=fake_writer,
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok_next is True
    assert payload_next["event"] == "timeout"
    assert payload_next["filed_count"] == 1


def test_seat_wait_deliver_requires_worker_id_and_leaves_unreadable_body_unclaimed(
    isolated_env: tuple[Path, Path, Path],
) -> None:
    """Defect class: --deliver claims without a consumer identity or attaches a fence to an unreadable delivery."""
    plane, tasks, _ = isolated_env
    _write_worker_task(tasks, "lead-cheap", status="running", run_nonce="6" * 32, orchestrator_stream_id="epic:6943", repo=None)
    clock = FakeClock()

    missing_id_payload, ok_missing = run_seat_wait(
        recipient="claude-infra",
        timeout=1.0,
        deliver_mail=True,
        root=plane,
        tasks_dir=tasks,
        worker_id=None,
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok_missing is False
    assert missing_id_payload["event"] == "unknown"
    assert missing_id_payload["reason"] == "worker_id_required"

    # Corrupt/missing artifact body: --deliver must wake without claiming or issuing a fence token.
    _publish(plane, sender="infra-worker-2", recipient="claude-infra", kind="message", body="will corrupt")
    for blob in (plane / "blobs").rglob("*"):
        if blob.is_file():
            blob.unlink()

    payload_bad, ok_bad = run_seat_wait(
        recipient="claude-infra",
        timeout=1.0,
        deliver_mail=True,
        root=plane,
        tasks_dir=tasks,
        worker_id="claude-infra-sess1",
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok_bad is True
    assert payload_bad["event"] == "mail"
    assert payload_bad["content_included"] is False
    assert payload_bad["deliveries"][0]["error"] == "delivery_body_unavailable"
    assert "fence_token" not in payload_bad["deliveries"][0]


def test_lead_seat_watches_own_initiator_and_parent_workers_via_cli(
    isolated_env: tuple[Path, Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: lead seat-wait watches CTO tasks instead of its own initiated or child workers."""
    plane, tasks, _ = isolated_env
    _write_worker_task(tasks, "lead-cheap", status="running", run_nonce="6" * 32, orchestrator_stream_id="epic:6943", repo=None)
    clock = FakeClock()
    _write_task(tasks, "cto-other", status="done", run_nonce="1" * 32, initiator="claude-cto")
    _write_task(tasks, "infra-live", status="running", run_nonce="2" * 32, initiator="claude-infra-sess1")
    _write_task(tasks, "turn-infra-1", status="running", run_nonce="4" * 32, orchestrator_stream_id="epic:7994")
    _write_task(tasks, "turn-child", status="running", run_nonce="3" * 32, initiator="claude-cto", parent_task_id="turn-infra-1")

    # Watch by initiator: ignores cto-other and turn-child, wakes when infra-live finishes.
    polls = {"n": 0}

    def finish_infra(seconds: float) -> None:
        clock.sleep(seconds)
        polls["n"] += 1
        if polls["n"] == 1:
            _write_task(tasks, "infra-live", status="done", run_nonce="2" * 32, initiator="claude-infra-sess1")

    payload_init, ok_init = run_seat_wait(
        recipient="claude-infra",
        timeout=5.0,
        watch_initiator="claude-infra",
        root=plane,
        tasks_dir=tasks,
        worker_id="claude-infra-sess1",
        clock=clock.monotonic,
        sleep_fn=finish_infra,
        utc_now=clock.utc_now,
    )
    assert ok_init is True
    assert payload_init["event"] == "workers"
    assert [w["task_id"] for w in payload_init["workers"]] == ["infra-live"]

    # Watch by parent_task_id: wakes only when turn-child finishes.
    parent_polls = {"n": 0}

    def finish_child(seconds: float) -> None:
        clock.sleep(seconds)
        parent_polls["n"] += 1
        if parent_polls["n"] == 1:
            _write_task(
                tasks, "turn-child", status="failed", run_nonce="3" * 32,
                initiator="claude-cto", parent_task_id="turn-infra-1",
            )

    payload_parent, ok_parent = run_seat_wait(
        recipient="turn-infra-1",
        timeout=5.0,
        watch_parent_task_id="turn-infra-1",
        root=plane,
        tasks_dir=tasks,
        worker_id="turn-infra-1",
        clock=clock.monotonic,
        sleep_fn=finish_child,
        utc_now=clock.utc_now,
    )
    assert ok_parent is True
    assert payload_parent["event"] == "workers"
    assert payload_parent["workers"] == [{"task_id": "turn-child", "run_nonce": "3" * 32, "status": "failed"}]

    # Both fleet_comms seat-wait and standalone seat_wait.main exercise --deliver and --watch-initiator.
    rc_fc = cli.main([
        "seat-wait",
        "--recipient", "claude-infra",
        "--worker-id", "claude-infra-sess1",
        "--deliver",
        "--watch-initiator", "claude-infra",
        "--timeout", "0",
        "--root", str(plane),
        "--tasks-dir", str(tasks),
    ])
    assert rc_fc == cli.EXIT_OK
    fc_out = json.loads(capsys.readouterr().out)
    assert fc_out["event"] == "timeout"

    rc = seat_wait.main([
        "--recipient", "claude-infra",
        "--worker-id", "claude-infra-sess1",
        "--deliver",
        "--watch-initiator", "claude-infra",
        "--timeout", "0",
        "--root", str(plane),
        "--tasks-dir", str(tasks),
    ])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["event"] == "timeout"


def _write_worker_task(
    tasks_dir: Path,
    task_id: str,
    *,
    status: str = "running",
    run_nonce: str,
    parent_task_id: str | None = None,
    parent_run_nonce: str | None = None,
    repo: str | None = "agentic-machinery/machinery",
    worktree_branch: str | None = None,
    head_sha: str | None = None,
    delivery_pr: str | None = None,
    delivery_merge_sha: str | None = None,
    orchestrator_stream_id: str | None = None,
) -> Path:
    record: dict[str, Any] = {
        "schema_version": 2,
        "task_id": task_id,
        "run_nonce": run_nonce,
        "status": status,
        "initiator": "claude-cto",
        "mode": "workspace-write",
        "started_at": "2026-12-28T12:00:00+00:00",
    }
    if parent_task_id is not None:
        record["parent_task_id"] = parent_task_id
    if parent_run_nonce is not None:
        record["parent_run_nonce"] = parent_run_nonce
    if repo is not None:
        record["repository"] = repo
    if worktree_branch is not None:
        record["worktree_branch"] = worktree_branch
    if head_sha is not None:
        record["head_sha"] = head_sha
    if delivery_pr is not None:
        record["delivery_pr"] = delivery_pr
    if delivery_merge_sha is not None:
        record["delivery_merge_sha"] = delivery_merge_sha
    if orchestrator_stream_id is not None:
        record["orchestrator"] = {"stream": orchestrator_stream_id}
    path = tasks_dir / f"{task_id}.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def _record_takeover(tasks_dir: Path, pred_id: str, pred_nonce: str, succ_id: str, succ_nonce: str) -> None:
    artifacts = tasks_dir / f"{pred_id}.artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / f"adopted-by-{pred_nonce}").write_text(f"{succ_id} {succ_nonce}\n", encoding="utf-8")


def test_ac01_no_flags_resolves_turn_env_and_harness_timeout(
    isolated_env: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: lead turn must pass four flags and explicit timeout instead of running seat-wait with no flags (AC-01)."""
    plane, tasks, _ = isolated_env
    lead_id = "turn-debt-lead8"
    lead_nonce = "a" * 32
    _write_worker_task(tasks, lead_id, status="running", run_nonce=lead_nonce, orchestrator_stream_id="epic:6943")

    parser = seat_wait.build_parser()
    opts_agy = seat_wait.resolve_cli_options(
        parser.parse_args([]),
        environ={
            "LEARN_UKRAINIAN_DISPATCH_TASK_ID": lead_id,
            "LU_INBOX_WORKER": f"{lead_id}-{lead_nonce}",
            "LEARN_UKRAINIAN_DISPATCH_AGENT": "agy",
        },
    )
    assert opts_agy["recipient"] == lead_id
    assert opts_agy["worker_id"] == f"{lead_id}-{lead_nonce}"
    assert opts_agy["watch_parent_task_id"] == lead_id
    assert opts_agy["deliver_mail"] is True
    assert opts_agy["timeout"] == 900.0

    opts_claude = seat_wait.resolve_cli_options(
        parser.parse_args(["--pr", "agentic-machinery/machinery#3909", "--pr", "agentic-machinery/machinery#3910"]),
        environ={
            "SESSION_HANDOFF_AGENT": "claude-infra",
            "LEARN_UKRAINIAN_DISPATCH_AGENT": "claude",
        },
    )
    assert opts_claude["recipient"] == "claude-infra"
    assert opts_claude["worker_id"] == "claude-infra"
    assert opts_claude["watch_initiator"] == "claude-infra"
    assert opts_claude["deliver_mail"] is True
    assert opts_claude["timeout"] == 540.0
    assert opts_claude["prs"] == (("agentic-machinery/machinery", 3909), ("agentic-machinery/machinery", 3910))

    with pytest.raises(ValueError, match="--recipient is required"):
        seat_wait.resolve_cli_options(parser.parse_args([]), environ={})

    # Real end-to-end `fleet_comms seat-wait` with zero flags and BOTH turn task ID and slot set:
    # watches both inboxes, waking on an order sent to the registered slot AND on mail to the turn task ID.
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", lead_id)
    monkeypatch.setenv("SESSION_HANDOFF_AGENT", "claude-infra")
    monkeypatch.setenv("LU_INBOX_WORKER", f"{lead_id}-{lead_nonce}")
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_AGENT", "agy")

    opts_both = seat_wait.resolve_cli_options(parser.parse_args([]))
    assert opts_both["recipient"] == lead_id
    assert opts_both["extra_recipients"] == ("claude-infra",)

    _publish(plane, sender="claude-cto", recipient="claude-infra", kind="question", body="order: prioritize PR #3909")
    rc_slot = cli.main(["seat-wait"])
    assert rc_slot == cli.EXIT_OK
    out_slot = json.loads(capsys.readouterr().out)
    assert out_slot["event"] == "mail"
    assert out_slot["recipient"] == "claude-infra"
    assert out_slot["content_included"] is True
    assert out_slot["mail"]["body"] == "order: prioritize PR #3909"
    assert out_slot["mail"]["fence_token"] == 1
    with AuthorityService(root=plane) as svc:
        svc.acknowledge_delivery(
            out_slot["mail"]["delivery_id"], worker_id=f"{lead_id}-{lead_nonce}", fence_token=out_slot["mail"]["fence_token"]
        )

    _publish(plane, sender="worker-a", recipient=lead_id, kind="question", body="question: approve route?")
    rc = cli.main(["seat-wait"])
    assert rc == cli.EXIT_OK
    out = json.loads(capsys.readouterr().out)
    assert out["event"] == "mail"
    assert out["recipient"] == lead_id
    assert out["content_included"] is True
    assert out["mail"]["body"] == "question: approve route?"
    assert out["mail"]["fence_token"] == 1


def test_ac02_adopted_workers_chain_of_two_takeovers_and_foreign_isolation(
    isolated_env: tuple[Path, Path, Path],
) -> None:
    """Defect class: lead after two take-overs misses predecessor workers, or an unrelated lead sees foreign workers (AC-02)."""
    plane, tasks, _ = isolated_env
    n1, n2, n3, nf = "1" * 32, "2" * 32, "3" * 32, "f" * 32
    _write_worker_task(tasks, "turn-lead-1", status="no_deliverable", run_nonce=n1, orchestrator_stream_id="epic:6943")
    _write_worker_task(tasks, "turn-lead-2", status="no_deliverable", run_nonce=n2, orchestrator_stream_id="epic:6943")
    _write_worker_task(tasks, "turn-lead-3", status="running", run_nonce=n3, orchestrator_stream_id="epic:6943")
    _write_worker_task(tasks, "turn-foreign", status="running", run_nonce=nf, orchestrator_stream_id="epic:7994")

    _record_takeover(tasks, "turn-lead-1", n1, "turn-lead-2", n2)
    _record_takeover(tasks, "turn-lead-2", n2, "turn-lead-3", n3)

    _write_worker_task(tasks, "w1-from-lead1", status="running", run_nonce="a" * 32, parent_task_id="turn-lead-1", parent_run_nonce=n1, repo=None)
    _write_worker_task(tasks, "w2-from-lead2", status="running", run_nonce="b" * 32, parent_task_id="turn-lead-2", parent_run_nonce=n2, repo=None)
    _write_worker_task(tasks, "w3-from-lead3", status="running", run_nonce="c" * 32, parent_task_id="turn-lead-3", parent_run_nonce=n3, repo=None)
    _write_worker_task(tasks, "w-foreign", status="running", run_nonce="d" * 32, parent_task_id="turn-foreign", parent_run_nonce=nf, repo=None)

    clock = FakeClock()
    ticks = {"n": 0}

    def finish_w1_and_w2(seconds: float) -> None:
        clock.sleep(seconds)
        ticks["n"] += 1
        if ticks["n"] == 1:
            _write_worker_task(
                tasks, "w1-from-lead1", status="done", run_nonce="a" * 32,
                parent_task_id="turn-lead-1", parent_run_nonce=n1, repo=None,
            )

    payload_3, ok_3 = run_seat_wait(
        recipient="turn-lead-3",
        timeout=5.0,
        watch_parent_task_id="turn-lead-3",
        deliver_mail=True,
        root=plane,
        tasks_dir=tasks,
        worker_id=f"turn-lead-3-{n3}",
        clock=clock.monotonic,
        sleep_fn=finish_w1_and_w2,
        utc_now=clock.utc_now,
    )
    assert ok_3 is True
    assert payload_3["event"] == "workers"
    assert [w["task_id"] for w in payload_3["workers"]] == ["w1-from-lead1"]
    watched_ids = {w["task_id"] for w in payload_3["watched_workers"]}
    assert watched_ids == {"w1-from-lead1", "w2-from-lead2", "w3-from-lead3"}
    assert "w-foreign" not in watched_ids

    # Lead 3 also wakes when Lead 2's worker ends.
    _write_worker_task(
        tasks, "w2-from-lead2", status="failed", run_nonce="b" * 32,
        parent_task_id="turn-lead-2", parent_run_nonce=n2, repo=None,
    )
    payload_3b, ok_3b = run_seat_wait(
        recipient="turn-lead-3",
        timeout=0.0,
        watch_parent_task_id="turn-lead-3",
        deliver_mail=True,
        root=plane,
        tasks_dir=tasks,
        worker_id=f"turn-lead-3-{n3}",
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok_3b is True
    assert payload_3b["event"] == "workers"
    assert [w["task_id"] for w in payload_3b["workers"]] == ["w2-from-lead2"]

    # Foreign lead that adopted nothing sees only its own worker, never Lead 1/2/3's workers.
    payload_f, ok_f = run_seat_wait(
        recipient="turn-foreign",
        timeout=0.0,
        watch_parent_task_id="turn-foreign",
        deliver_mail=True,
        root=plane,
        tasks_dir=tasks,
        worker_id=f"turn-foreign-{nf}",
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok_f is True
    assert payload_f["event"] == "timeout"
    assert [w["task_id"] for w in payload_f["watched_workers"]] == ["w-foreign"]


@pytest.mark.parametrize(("event", "override"), [("mail", None), ("workers", None), ("pr", None), ("mail", 60)])
def test_lead_wakes_within_ten_seconds_of_new_information(
    isolated_env: tuple[Path, Path, Path], event: str, override: int | None,
) -> None:
    """A lead must wake within ten seconds of local news or a changed GitHub response."""
    from lu_machinery.orchestration import pr_wait

    plane, tasks, config_dir = isolated_env
    if override is not None:
        (config_dir / "fleet_communications.yaml").write_text(
            f"seat_wait:\n  poll_interval_seconds: {override}\n", encoding="utf-8",
        )
    lead = "turn-lead-latency"
    repo = "owner/repo"
    _write_worker_task(tasks, lead, run_nonce="a" * 32, orchestrator_stream_id="epic:1")
    worker = _write_worker_task(
        tasks, "worker", run_nonce="b" * 32, parent_task_id=lead, repo=repo,
    )
    clock = FakeClock()
    arrived: float | None = None

    def publish_after_poll(seconds: float) -> None:
        nonlocal arrived
        if arrived is None and event != "pr":
            arrived = clock.monotonic()
            if event == "mail":
                _publish(plane, sender="worker", recipient=lead, body="question: review?")
            else:
                record = json.loads(worker.read_text())
                worker.write_text(json.dumps({**record, "status": "done"}))
        clock.sleep(seconds)

    def read_pr(repo: str, **_kw: Any) -> pr_wait.RepoPRBatch:
        nonlocal arrived
        # The first response is pending. Time the wake from the next response.
        red = event == "pr" and bool(clock.sleeps)
        if red:
            arrived = clock.monotonic()
        pr = pr_wait.ObservedPR(
            repo=repo, number=1, state="OPEN", head_sha="c" * 40,
            checks_state="red" if red else "pending", failed_checks=("CI",) if red else (),
            verdict_state="needs-CF", in_merge_queue=False,
        )
        return pr_wait.RepoPRBatch(repo=repo, ok=True, by_number={1: pr})

    payload, ok = run_seat_wait(
        recipient=lead, timeout=60, watch_parent_task_id=lead, deliver_mail=True,
        prs=((repo, 1),) if event == "pr" else (),
        root=plane, tasks_dir=tasks, worker_id=lead, clock=clock.monotonic,
        sleep_fn=publish_after_poll, utc_now=clock.utc_now, repo_pr_reader=read_pr,
    )
    assert ok and payload["event"] == event
    assert arrived is not None and clock.monotonic() - arrived <= 10
    if event == "pr":
        assert payload["pr_event"] == "ci_red"


def test_live_worker_checks_stay_in_lines_without_waking(
    isolated_env: tuple[Path, Path, Path],
) -> None:
    """Red and pending checks on workers' PRs stay visible through the wait."""
    from lu_machinery.orchestration import pr_wait

    plane, tasks, _ = isolated_env
    repo = "agentic-machinery/machinery"
    h1, h2 = "1" * 40, "2" * 40
    lead_id, lead_nonce = "turn-lead-pr", "e" * 32
    _write_worker_task(tasks, lead_id, status="running", run_nonce=lead_nonce, orchestrator_stream_id="epic:6943")
    _write_worker_task(tasks, "w1", status="running", run_nonce="a" * 32, parent_task_id=lead_id, parent_run_nonce=lead_nonce, repo=repo, worktree_branch="agy/w1", head_sha=h1)
    _write_worker_task(tasks, "w2", status="running", run_nonce="b" * 32, parent_task_id=lead_id, parent_run_nonce=lead_nonce, repo=repo, worktree_branch="agy/w2", head_sha=h2)

    current_prs: dict[int, pr_wait.ObservedPR] = {
        101: pr_wait.ObservedPR(
            repo=repo, number=101, state="OPEN", head_sha=h1, head_ref="agy/w1",
            checks_state="pending", pending_checks=("CI Gate",), verdict_state="needs-CF", in_merge_queue=False,
        ),
        102: pr_wait.ObservedPR(
            repo=repo, number=102, state="OPEN", head_sha=h2, head_ref="agy/w2",
            checks_state="red", failed_checks=("Ruff",), verdict_state="needs-CF", in_merge_queue=False,
        ),
    }

    def fake_reader(r: str, *, pr_numbers: Any = (), include_open: bool = True, **_kw: Any) -> pr_wait.RepoPRBatch:
        open_list = tuple(p for p in current_prs.values() if p.state == "OPEN") if include_open else ()
        return pr_wait.RepoPRBatch(repo=r, ok=True, open_prs=open_list, by_number=dict(current_prs))

    clock = FakeClock()
    payload, ok = run_seat_wait(
        recipient=lead_id,
        timeout=5.0,
        watch_parent_task_id=lead_id,
        deliver_mail=True,
        root=plane,
        tasks_dir=tasks,
        worker_id=f"{lead_id}-{lead_nonce}",
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
        repo_pr_reader=fake_reader,
    )
    assert ok is True
    assert payload["event"] == "timeout"
    # Answer must include one line for EVERY watched worker and EVERY watched PR.
    lines = payload["lines"]
    assert any(line.startswith("worker w1 ") and "status=running" in line for line in lines)
    assert any(line.startswith("worker w2 ") and "status=running" in line for line in lines)
    assert any(line.startswith(f"pr {repo}#101 ") and f"head={h1}" in line and "checks=pending(CI Gate)" in line for line in lines)
    assert any(line.startswith(f"pr {repo}#102 ") and f"head={h2}" in line and "checks=red(Ruff)" in line for line in lines)


def test_workerless_prs_keep_actionable_wakes(isolated_env: tuple[Path, Path, Path]) -> None:
    """An explicit PR without a live worker still wakes on each actionable event once."""
    from lu_machinery.orchestration import pr_wait

    plane, tasks, _ = isolated_env
    clock = FakeClock()
    h1, h2, msha = "1" * 40, "2" * 40, "9" * 40
    _write_worker_task(tasks, "lead-explicit", run_nonce="9" * 32, orchestrator_stream_id="epic:6943", repo=None)
    extra_repo = "owner/extra"
    scenarios = [
        (
            "ci_red",
            pr_wait.ObservedPR(repo=extra_repo, number=501, state="OPEN", head_sha=h1, checks_state="red", failed_checks=("CI",), verdict_state="needs-CF", in_merge_queue=False),
        ),
        (
            "ready",
            pr_wait.ObservedPR(repo=extra_repo, number=501, state="OPEN", head_sha=h1, checks_state="green", verdict_state="APPROVED", in_merge_queue=False),
        ),
        (
            "verdict_rejected",
            pr_wait.ObservedPR(repo=extra_repo, number=501, state="OPEN", head_sha=h1, checks_state="green", verdict_state="CHANGES_REQUESTED", verdict_task="r1", in_merge_queue=False),
        ),
        (
            "ejected",
            pr_wait.ObservedPR(repo=extra_repo, number=501, state="OPEN", head_sha=h1, checks_state="green", verdict_state="APPROVED", in_merge_queue=False, queue_ejected_token="2026-12-28T01:00:00Z:CONFLICT"),
        ),
        (
            "merged",
            pr_wait.ObservedPR(repo=extra_repo, number=501, state="MERGED", head_sha=h1, checks_state="none", verdict_state="none", in_merge_queue=False, merge_commit=msha),
        ),
        (
            "closed",
            pr_wait.ObservedPR(repo=extra_repo, number=502, state="CLOSED", head_sha=h2, checks_state="none", verdict_state="none", in_merge_queue=False),
        ),
    ]
    for expected_event, obs in scenarios:
        clock.advance(46.0)
        wait = {
            "recipient": "lead-explicit", "timeout": 0.0, "prs": ((extra_repo, obs.number),),
            "root": plane, "tasks_dir": tasks, "worker_id": "lead-explicit-1",
            "clock": clock.monotonic, "sleep_fn": clock.sleep, "utc_now": clock.utc_now,
        }

        def read_pr(r: str, *, observation: pr_wait.ObservedPR = obs, **_kw: Any) -> pr_wait.RepoPRBatch:
            return pr_wait.RepoPRBatch(repo=r, ok=True, by_number={observation.number: observation})

        p_ev, ok_ev = run_seat_wait(**wait, repo_pr_reader=read_pr)
        assert ok_ev is True, expected_event
        assert p_ev["event"] == "pr", expected_event
        assert p_ev["pr_event"] == expected_event
        if expected_event == "merged":
            assert any(f"merge={msha}" in ln for ln in p_ev["lines"])
        again, ok_again = run_seat_wait(**wait, repo_pr_reader=read_pr)
        assert ok_again and again["event"] == "timeout", expected_event


@pytest.mark.parametrize(("worker_status", "checks", "verdict"), [
    ("running", "green", "APPROVED"),
    ("spawning", "pending", "CHANGES_REQUESTED"),
    ("queued", "red", "BLOCKED"),
])
def test_adopted_live_worker_verdict_does_not_wake(
    isolated_env: tuple[Path, Path, Path], worker_status: str, checks: str, verdict: str,
) -> None:
    """An adopted worker owns checks and review even when the PR is also watched explicitly."""
    from lu_machinery.dispatcher import queue, worker
    from lu_machinery.orchestration import pr_wait

    plane, tasks, _ = isolated_env
    repo = "owner/repo"
    lead, predecessor = "turn-live-pr", "turn-predecessor"
    lead_nonce, pred_nonce, worker_nonce = "a" * 32, "b" * 32, "c" * 32
    _write_worker_task(tasks, lead, run_nonce=lead_nonce, orchestrator_stream_id="epic:1")
    _write_worker_task(tasks, predecessor, status="done", run_nonce=pred_nonce, orchestrator_stream_id="epic:1")
    _record_takeover(tasks, predecessor, pred_nonce, lead, lead_nonce)
    if worker_status == "queued":
        queue_dir = tasks / queue.DIRECTORY
        queue_dir.mkdir()
        (queue_dir / "ticket.json").write_text(json.dumps({
            "task_id": "worker", "run_nonce": worker_nonce, "turn": pred_nonce,
            "repo": repo, "pr": 1, "queued_at": "2026-12-29T12:00:00Z",
            "pid": os.getpid(), "process_start": worker._identity(os.getpid()),
        }))
    else:
        _write_worker_task(
            tasks, "worker", status=worker_status, run_nonce=worker_nonce,
            parent_task_id=predecessor, parent_run_nonce=pred_nonce, repo=repo, delivery_pr=f"{repo}#1",
        )
    observed = pr_wait.ObservedPR(
        repo=repo, number=1, state="OPEN", head_sha="6" * 40, checks_state=checks,
        verdict_state=verdict, in_merge_queue=False,
    )
    clock = FakeClock()
    payload, ok = run_seat_wait(
        recipient=lead, timeout=0.0, watch_parent_task_id=lead, deliver_mail=True, prs=((repo, 1),),
        root=plane, tasks_dir=tasks, worker_id=f"{lead}-{lead_nonce}",
        clock=clock.monotonic, sleep_fn=clock.sleep, utc_now=clock.utc_now,
        repo_pr_reader=lambda r, **_kw: pr_wait.RepoPRBatch(repo=r, ok=True, by_number={1: observed}),
    )
    assert ok and payload["event"] == "timeout"
    assert any(line.startswith("worker worker ") and f"status={worker_status}" in line for line in payload["lines"])
    assert any(line.startswith(f"pr {repo}#1 ") and f"checks={checks} verdict={verdict}" in line
               for line in payload["lines"])


def test_live_worker_pr_ejection_does_not_wake_as_ready_on_restart(
    isolated_env: tuple[Path, Path, Path],
) -> None:
    """An unchanged PR wakes for a detected dequeue once, then for a later merge or closure."""
    from lu_machinery.orchestration import pr_wait

    plane, tasks, _ = isolated_env
    lead, nonce, repo = "lead-ejection", "a" * 32, "owner/repo"
    _write_worker_task(tasks, lead, run_nonce=nonce, orchestrator_stream_id="epic:1")
    _write_worker_task(tasks, "worker", run_nonce="b" * 32, parent_task_id=lead, repo=repo, delivery_pr=f"{repo}#1")
    clock = FakeClock()
    observed = pr_wait.ObservedPR(
        repo=repo, number=1, state="OPEN", head_sha="1" * 40, checks_state="green",
        verdict_state="APPROVED", in_merge_queue=True,
    )

    def wait() -> dict[str, Any]:
        payload, ok = run_seat_wait(
            recipient=lead, timeout=0.0, watch_parent_task_id=lead, deliver_mail=True,
            root=plane, tasks_dir=tasks, worker_id=f"{lead}-{nonce}",
            clock=clock.monotonic, sleep_fn=clock.sleep, utc_now=clock.utc_now,
            repo_pr_reader=lambda r, **_kw: pr_wait.RepoPRBatch(repo=r, ok=True, by_number={1: observed}),
        )
        assert ok
        return payload

    assert wait()["event"] == "timeout"
    clock.advance(46.0)
    observed = replace(observed, in_merge_queue=False)
    assert wait()["pr_event"] == "ejected"
    assert wait()["event"] == "timeout"
    for state, expected_event in [("CLOSED", "closed"), ("MERGED", "merged")]:
        clock.advance(46.0)
        observed = replace(observed, state=state)
        assert wait()["pr_event"] == expected_event
        assert wait()["event"] == "timeout"


def test_github_unavailable_wildcard_expires_when_its_worker_ends(
    isolated_env: tuple[Path, Path, Path],
) -> None:
    """An unavailable branch lookup describes a live worker and disappears when it ends."""
    from lu_machinery.orchestration import pr_wait

    plane, tasks, _ = isolated_env
    lead, nonce, repo = "lead-unknown-pr", "a" * 32, "owner/repo"
    _write_worker_task(tasks, lead, run_nonce=nonce, orchestrator_stream_id="epic:1")
    clock = FakeClock()

    def wait(status: str) -> dict[str, Any]:
        _write_worker_task(tasks, "worker", status=status, run_nonce="b" * 32, parent_task_id=lead,
                           repo=repo, worktree_branch="codex/worker")
        payload, ok = run_seat_wait(
            recipient=lead, timeout=0.0, watch_parent_task_id=lead, deliver_mail=True,
            root=plane, tasks_dir=tasks, worker_id=f"{lead}-{nonce}",
            clock=clock.monotonic, sleep_fn=clock.sleep, utc_now=clock.utc_now,
            repo_pr_reader=lambda r, **_kw: pr_wait.RepoPRBatch(repo=r, ok=False, reason="github_unavailable"),
        )
        assert ok
        return payload

    live = wait("running")
    assert live["event"] == "timeout"
    assert any(line.startswith(f"pr {repo}#* ") and "reason=github_unavailable" in line for line in live["lines"])
    ended = wait("done")
    assert ended["event"] == "workers"
    assert not any(line.startswith(f"pr {repo}#* ") for line in ended["lines"])


def test_ac04_github_or_task_store_unreadable_shows_unknown_and_mail_workers_keep_waking(
    isolated_env: tuple[Path, Path, Path],
) -> None:
    """Defect class: unreadable GitHub stops mail/worker wakes or shows PRs as green; unreadable task store omits unknown line (AC-04)."""
    from lu_machinery.orchestration import pr_wait

    plane, tasks, _ = isolated_env
    repo = "agentic-machinery/machinery"
    lead_id, lead_nonce = "turn-lead-err", "7" * 32
    _write_worker_task(tasks, lead_id, status="running", run_nonce=lead_nonce, orchestrator_stream_id="epic:6943")
    _write_worker_task(tasks, "w-live", status="running", run_nonce="a" * 32, parent_task_id=lead_id, parent_run_nonce=lead_nonce, repo=repo, worktree_branch="agy/w-live")

    def broken_github(r: str, **_kw: Any) -> pr_wait.RepoPRBatch:
        return pr_wait.RepoPRBatch(repo=r, ok=False, reason="github_rate_limited")

    clock = FakeClock()
    # 1. Mail keeps waking while GitHub is unreadable, and PR line says unknown (never green).
    sent = {"done": False}

    def deliver_mail_on_tick(seconds: float) -> None:
        clock.sleep(seconds)
        if not sent["done"]:
            sent["done"] = True
            _publish(plane, sender="w-live", recipient=lead_id, kind="question", body="question: need grant")

    p_mail, ok_mail = run_seat_wait(
        recipient=lead_id,
        timeout=5.0,
        watch_parent_task_id=lead_id,
        deliver_mail=True,
        prs=((repo, 3909),),
        root=plane,
        tasks_dir=tasks,
        worker_id=f"{lead_id}-{lead_nonce}",
        clock=clock.monotonic,
        sleep_fn=deliver_mail_on_tick,
        utc_now=clock.utc_now,
        repo_pr_reader=broken_github,
    )
    assert ok_mail is True
    assert p_mail["event"] == "mail"
    assert any(f"pr {repo}#3909 state=unknown" in ln and "checks=unknown" in ln and "verdict=unknown" in ln for ln in p_mail["lines"])
    assert not any("checks=green" in ln for ln in p_mail["lines"])

    # Ack the mail, then confirm worker completion ALSO keeps waking while GitHub is unreadable.
    with AuthorityService(root=plane) as svc:
        svc.acknowledge_delivery(
            p_mail["mail"]["delivery_id"], worker_id=f"{lead_id}-{lead_nonce}", fence_token=p_mail["mail"]["fence_token"]
        )

    w_tick = {"n": 0}

    def end_worker_on_tick(seconds: float) -> None:
        clock.sleep(seconds)
        w_tick["n"] += 1
        if w_tick["n"] == 1:
            _write_worker_task(tasks, "w-live", status="done", run_nonce="a" * 32, parent_task_id=lead_id, parent_run_nonce=lead_nonce, repo=repo, worktree_branch="agy/w-live")

    p_worker, ok_worker = run_seat_wait(
        recipient=lead_id,
        timeout=5.0,
        watch_parent_task_id=lead_id,
        deliver_mail=True,
        prs=((repo, 3909),),
        root=plane,
        tasks_dir=tasks,
        worker_id=f"{lead_id}-{lead_nonce}",
        clock=clock.monotonic,
        sleep_fn=end_worker_on_tick,
        utc_now=clock.utc_now,
        repo_pr_reader=broken_github,
    )
    assert ok_worker is True
    assert p_worker["event"] == "workers"
    assert any(f"pr {repo}#3909 state=unknown" in ln for ln in p_worker["lines"])

    # 2. Task store unreadable shows as unknown in its line and never ended/green.
    p_missing, ok_missing = run_seat_wait(
        recipient=lead_id,
        timeout=0.0,
        watch_parent_task_id=lead_id,
        deliver_mail=True,
        root=plane,
        tasks_dir=tasks / "does-not-exist",
        worker_id=f"{lead_id}-{lead_nonce}",
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
    )
    assert ok_missing is False
    assert p_missing["event"] == "unknown"
    assert any("workers unknown reason=task_store_missing" in ln for ln in p_missing["lines"])


def test_ac05_already_true_at_start_wakes_once_and_new_fact_wakes_again(
    isolated_env: tuple[Path, Path, Path],
) -> None:
    """Defect class: pre-existing event is swallowed at startup, or an already-reported event wakes repeatedly (AC-05)."""
    from lu_machinery.orchestration import pr_wait

    plane, tasks, _ = isolated_env
    repo = "agentic-machinery/machinery"
    h1, h2, msha = "1" * 40, "2" * 40, "3" * 40
    lead_id, lead_nonce = "turn-lead-ac05", "8" * 32
    _write_worker_task(tasks, lead_id, status="running", run_nonce=lead_nonce, orchestrator_stream_id="epic:6943")
    # Worker already ended BEFORE seat-wait starts.
    _write_worker_task(tasks, "w-already-done", status="done", run_nonce="a" * 32, parent_task_id=lead_id, parent_run_nonce=lead_nonce, repo=repo, delivery_pr=f"{repo}#701")

    state_box = {
        "pr": pr_wait.ObservedPR(
            repo=repo, number=701, state="OPEN", head_sha=h1, checks_state="red", failed_checks=("pytest",), verdict_state="needs-CF", in_merge_queue=False,
        )
    }

    def reader(r: str, **_kw: Any) -> pr_wait.RepoPRBatch:
        p = state_box["pr"]
        return pr_wait.RepoPRBatch(repo=r, ok=True, open_prs=(p,) if p.state == "OPEN" else (), by_number={p.number: p})

    clock = FakeClock()
    # Run 1: already-ended worker wakes once.
    p1, ok1 = run_seat_wait(
        recipient=lead_id, timeout=0.0, watch_parent_task_id=lead_id, deliver_mail=True,
        root=plane, tasks_dir=tasks, worker_id=f"{lead_id}-{lead_nonce}",
        clock=clock.monotonic, sleep_fn=clock.sleep, utc_now=clock.utc_now, repo_pr_reader=reader,
    )
    assert ok1 is True and p1["event"] == "workers" and p1["workers"][0]["task_id"] == "w-already-done"

    # Run 2: already-red PR wakes once; worker does NOT wake again.
    p2, ok2 = run_seat_wait(
        recipient=lead_id, timeout=0.0, watch_parent_task_id=lead_id, deliver_mail=True,
        root=plane, tasks_dir=tasks, worker_id=f"{lead_id}-{lead_nonce}",
        clock=clock.monotonic, sleep_fn=clock.sleep, utc_now=clock.utc_now, repo_pr_reader=reader,
    )
    assert ok2 is True and p2["event"] == "pr" and p2["pr_event"] == "ci_red"

    # Run 3: nothing changed -> timeout (no duplicate wake for worker or PR!).
    p3, ok3 = run_seat_wait(
        recipient=lead_id, timeout=0.0, watch_parent_task_id=lead_id, deliver_mail=True,
        root=plane, tasks_dir=tasks, worker_id=f"{lead_id}-{lead_nonce}",
        clock=clock.monotonic, sleep_fn=clock.sleep, utc_now=clock.utc_now, repo_pr_reader=reader,
    )
    assert ok3 is True and p3["event"] == "timeout"

    # Run 4: new fact (new head green + APPROVED -> ready) after 45s cache window wakes once.
    clock.advance(46.0)
    state_box["pr"] = pr_wait.ObservedPR(
        repo=repo, number=701, state="OPEN", head_sha=h2, checks_state="green", verdict_state="APPROVED", verdict_task="rev-2", in_merge_queue=False,
    )
    p4, ok4 = run_seat_wait(
        recipient=lead_id, timeout=0.0, watch_parent_task_id=lead_id, deliver_mail=True,
        root=plane, tasks_dir=tasks, worker_id=f"{lead_id}-{lead_nonce}",
        clock=clock.monotonic, sleep_fn=clock.sleep, utc_now=clock.utc_now, repo_pr_reader=reader,
    )
    assert ok4 is True and p4["event"] == "pr" and p4["pr_event"] == "ready"

    # Run 5: same ready state -> timeout; then merged after cache window -> wakes once.
    p5, ok5 = run_seat_wait(
        recipient=lead_id, timeout=0.0, watch_parent_task_id=lead_id, deliver_mail=True,
        root=plane, tasks_dir=tasks, worker_id=f"{lead_id}-{lead_nonce}",
        clock=clock.monotonic, sleep_fn=clock.sleep, utc_now=clock.utc_now, repo_pr_reader=reader,
    )
    assert ok5 is True and p5["event"] == "timeout"

    clock.advance(46.0)
    state_box["pr"] = pr_wait.ObservedPR(
        repo=repo, number=701, state="MERGED", head_sha=h2, checks_state="none", verdict_state="none", in_merge_queue=False, merge_commit=msha,
    )
    p6, ok6 = run_seat_wait(
        recipient=lead_id, timeout=0.0, watch_parent_task_id=lead_id, deliver_mail=True,
        root=plane, tasks_dir=tasks, worker_id=f"{lead_id}-{lead_nonce}",
        clock=clock.monotonic, sleep_fn=clock.sleep, utc_now=clock.utc_now, repo_pr_reader=reader,
    )
    assert ok6 is True and p6["event"] == "pr" and p6["pr_event"] == "merged"


def test_ac06_at_most_one_github_read_per_repo_in_45s_and_silent_while_waiting(
    isolated_env: tuple[Path, Path, Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: seat-wait polls GitHub more than once per repo per 45s or prints intermediate output while waiting (AC-06)."""
    from lu_machinery.orchestration import pr_wait

    plane, tasks, _ = isolated_env
    _write_worker_task(tasks, "lead-cheap", status="running", run_nonce="6" * 32, orchestrator_stream_id="epic:6943", repo=None)
    clock = FakeClock()
    call_times: dict[str, list[float]] = {"owner/repo-a": [], "owner/repo-b": []}

    def counting_reader(repo: str, *, pr_numbers: Any = (), **_kw: Any) -> pr_wait.RepoPRBatch:
        call_times[repo].append(clock.monotonic())
        by_num = {
            n: pr_wait.ObservedPR(
                repo=repo, number=n, state="OPEN", head_sha="a" * 40, checks_state="pending", verdict_state="needs-CF", in_merge_queue=False
            )
            for n in pr_numbers
        }
        return pr_wait.RepoPRBatch(repo=repo, ok=True, open_prs=tuple(by_num.values()), by_number=by_num)

    # 3 PRs in repo-a + 2 PRs in repo-b over an 89-second wait (with 1-second local ticks).
    payload, ok = run_seat_wait(
        recipient="lead-cheap",
        timeout=89.0,
        prs=(
            ("owner/repo-a", 1),
            ("owner/repo-a", 2),
            ("owner/repo-a", 3),
            ("owner/repo-b", 10),
            ("owner/repo-b", 11),
        ),
        root=plane,
        tasks_dir=tasks,
        worker_id="lead-cheap-1",
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        utc_now=clock.utc_now,
        repo_pr_reader=counting_reader,
    )
    assert ok is True
    assert payload["event"] == "timeout"
    # Zero stdout/stderr emitted during the wait.
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    # At most 1 read per repo per 45s regardless of PR count (t=1000 and t=1045 -> 2 reads each in 89s).
    for repo, times in call_times.items():
        assert len(times) == 2, (repo, times)
        assert times[1] - times[0] >= 45.0, (repo, times)

    # N2: restarting seat-wait 2 seconds later reuses the persisted per-repo cache with 0 extra GitHub reads;
    # 46 seconds after the last read, a new read occurs.
    clock.advance(2.0)  # now t=1091, last read at t=1045 -> 46s elapsed; first let's verify at t=1089 -> 44s elapsed!
    call_times_restart: dict[str, list[float]] = {"owner/repo-a": [], "owner/repo-b": []}

    def counting_reader_2(repo: str, *, pr_numbers: Any = (), **_kw: Any) -> pr_wait.RepoPRBatch:
        call_times_restart[repo].append(clock.monotonic())
        by_num = {
            n: pr_wait.ObservedPR(
                repo=repo, number=n, state="OPEN", head_sha="a" * 40, checks_state="pending", verdict_state="needs-CF", in_merge_queue=False
            )
            for n in pr_numbers
        }
        return pr_wait.RepoPRBatch(repo=repo, ok=True, open_prs=tuple(by_num.values()), by_number=by_num)

    # At t=1091 (46s after t=1045), this refreshes once; then another restart 2s later (t=1093) must make 0 reads.
    run_seat_wait(
        recipient="lead-cheap", timeout=0.0, prs=(("owner/repo-a", 1), ("owner/repo-a", 2), ("owner/repo-a", 3)),
        root=plane, tasks_dir=tasks, worker_id="lead-cheap-1",
        clock=clock.monotonic, sleep_fn=clock.sleep, utc_now=clock.utc_now, repo_pr_reader=counting_reader_2,
    )
    assert len(call_times_restart["owner/repo-a"]) == 1
    clock.advance(2.0)
    run_seat_wait(
        recipient="lead-cheap", timeout=0.0, prs=(("owner/repo-a", 1), ("owner/repo-a", 2), ("owner/repo-a", 3)),
        root=plane, tasks_dir=tasks, worker_id="lead-cheap-1",
        clock=clock.monotonic, sleep_fn=clock.sleep, utc_now=clock.utc_now, repo_pr_reader=counting_reader_2,
    )
    assert len(call_times_restart["owner/repo-a"]) == 1


def test_same_head_independent_pr_events_and_rerun_failure_wake(
    isolated_env: tuple[Path, Path, Path],
) -> None:
    """Defect class: a rejection, ejection, or rerun failure on the same head is masked or deduped away (F2)."""
    from lu_machinery.orchestration import pr_wait

    plane, tasks, _ = isolated_env
    repo = "agentic-machinery/machinery"
    head = "5" * 40
    lead_id, lead_nonce = "turn-lead-f2", "b" * 32
    _write_worker_task(tasks, lead_id, status="running", run_nonce=lead_nonce, orchestrator_stream_id="epic:6943", repo=None)
    clock = FakeClock()

    def _run_with(obs: pr_wait.ObservedPR) -> dict[str, Any]:
        clock.advance(46.0)
        payload, ok = run_seat_wait(
            recipient=lead_id, timeout=0.0, prs=((repo, obs.number),),
            root=plane, tasks_dir=tasks, worker_id=f"{lead_id}-{lead_nonce}",
            clock=clock.monotonic, sleep_fn=clock.sleep, utc_now=clock.utc_now,
            repo_pr_reader=lambda r, **_kw: pr_wait.RepoPRBatch(repo=r, ok=True, by_number={obs.number: obs}),
        )
        assert ok is True
        return payload

    # (a) CHANGES_REQUESTED while checks pending -> verdict_rejected; later ci_red on same head MUST still wake.
    p1 = _run_with(pr_wait.ObservedPR(
        repo=repo, number=801, state="OPEN", head_sha=head, checks_state="pending",
        verdict_state="CHANGES_REQUESTED", verdict_task="r1", in_merge_queue=False,
    ))
    assert p1["event"] == "pr" and p1["pr_event"] == "verdict_rejected"

    p2 = _run_with(pr_wait.ObservedPR(
        repo=repo, number=801, state="OPEN", head_sha=head, checks_state="red",
        failed_checks=("Ruff",), failed_check_keys=("Ruff@2026-12-28T01:00:00Z",),
        verdict_state="CHANGES_REQUESTED", verdict_task="r1", in_merge_queue=False,
    ))
    assert p2["event"] == "pr" and p2["pr_event"] == "ci_red"

    # (c) Same check fails again after a rerun (new completed_at key) on the same head -> MUST wake again.
    p3 = _run_with(pr_wait.ObservedPR(
        repo=repo, number=801, state="OPEN", head_sha=head, checks_state="red",
        failed_checks=("Ruff",), failed_check_keys=("Ruff@2026-12-28T01:10:00Z",),
        verdict_state="CHANGES_REQUESTED", verdict_task="r1", in_merge_queue=False,
    ))
    assert p3["event"] == "pr" and p3["pr_event"] == "ci_red"

    # (b) Ejected stays on timeline -> a subsequent rejection on the same head MUST still wake.
    p4 = _run_with(pr_wait.ObservedPR(
        repo=repo, number=802, state="OPEN", head_sha=head, checks_state="green",
        verdict_state="APPROVED", in_merge_queue=False, queue_ejected_token="2026-12-28T02:00:00Z:CONFLICT",
    ))
    assert p4["event"] == "pr" and p4["pr_event"] == "ejected"

    p5 = _run_with(pr_wait.ObservedPR(
        repo=repo, number=802, state="OPEN", head_sha=head, checks_state="green",
        verdict_state="CHANGES_REQUESTED", verdict_task="r2", in_merge_queue=False,
        queue_ejected_token="2026-12-28T02:00:00Z:CONFLICT",
    ))
    assert p5["event"] == "pr" and p5["pr_event"] == "verdict_rejected"


def test_settled_worker_merged_pr_and_takeover_gap_merge_wake(
    isolated_env: tuple[Path, Path, Path],
) -> None:
    """Defect class: worker PR merged before first look or during a take-over gap drops its merged event and merge SHA (F3)."""
    from lu_machinery.orchestration import pr_wait

    plane, tasks, _ = isolated_env
    repo = "agentic-machinery/machinery"
    head, msha1, msha2 = "6" * 40, "7" * 40, "8" * 40
    clock = FakeClock()

    # Case 1: Worker already settled done with delivery_pr and delivery_merge_sha before first wait.
    l1, n1 = "turn-f3-settled", "1" * 32
    _write_worker_task(tasks, l1, status="running", run_nonce=n1, orchestrator_stream_id="epic:6943", repo=None)
    _write_worker_task(
        tasks, "w-merged", status="done", run_nonce="a" * 32, parent_task_id=l1, parent_run_nonce=n1,
        repo=repo, delivery_pr=f"{repo}#901", delivery_merge_sha=msha1, head_sha=head,
    )
    merged_901 = pr_wait.ObservedPR(
        repo=repo, number=901, state="MERGED", head_sha=head, checks_state="none",
        verdict_state="none", in_merge_queue=False, merge_commit=msha1,
    )
    def reader_901(r: str, **_kw: Any) -> pr_wait.RepoPRBatch:
        return pr_wait.RepoPRBatch(repo=r, ok=True, by_number={901: merged_901})

    pw, okw = run_seat_wait(
        recipient=l1, timeout=0.0, watch_parent_task_id=l1, deliver_mail=True,
        root=plane, tasks_dir=tasks, worker_id=f"{l1}-{n1}",
        clock=clock.monotonic, sleep_fn=clock.sleep, utc_now=clock.utc_now, repo_pr_reader=reader_901,
    )
    assert okw is True and pw["event"] == "workers"
    assert any(f"pr={repo}#901" in ln and f"merge={msha1}" in ln for ln in pw["lines"])
    assert any(f"pr {repo}#901 state=MERGED" in ln and f"merge={msha1}" in ln for ln in pw["lines"])

    # Next wait delivers the unseen merged event once, then stops.
    pm, okm = run_seat_wait(
        recipient=l1, timeout=0.0, watch_parent_task_id=l1, deliver_mail=True,
        root=plane, tasks_dir=tasks, worker_id=f"{l1}-{n1}",
        clock=clock.monotonic, sleep_fn=clock.sleep, utc_now=clock.utc_now, repo_pr_reader=reader_901,
    )
    assert okm is True and pm["event"] == "pr" and pm["pr_event"] == "merged"

    clock.advance(46.0)
    pt, okt = run_seat_wait(
        recipient=l1, timeout=0.0, watch_parent_task_id=l1, deliver_mail=True,
        root=plane, tasks_dir=tasks, worker_id=f"{l1}-{n1}",
        clock=clock.monotonic, sleep_fn=clock.sleep, utc_now=clock.utc_now, repo_pr_reader=reader_901,
    )
    assert okt is True and pt["event"] == "timeout"

    # Case 2: Predecessor tracked open PR #902 by branch; PR merges during take-over gap before successor starts.
    p_id, p_nonce = "turn-f3-pred", "2" * 32
    s_id, s_nonce = "turn-f3-succ", "3" * 32
    _write_worker_task(tasks, p_id, status="running", run_nonce=p_nonce, orchestrator_stream_id="epic:6943", repo=None)
    _write_worker_task(
        tasks, "w-gap", status="running", run_nonce="c" * 32, parent_task_id=p_id, parent_run_nonce=p_nonce,
        repo=repo, worktree_branch="agy/w-gap",
    )
    open_902 = pr_wait.ObservedPR(
        repo=repo, number=902, state="OPEN", head_sha=head, head_ref="agy/w-gap",
        checks_state="pending", verdict_state="needs-CF", in_merge_queue=False,
    )
    run_seat_wait(
        recipient=p_id, timeout=0.0, watch_parent_task_id=p_id, deliver_mail=True,
        root=plane, tasks_dir=tasks, worker_id=f"{p_id}-{p_nonce}",
        clock=clock.monotonic, sleep_fn=clock.sleep, utc_now=clock.utc_now,
        repo_pr_reader=lambda r, **_kw: pr_wait.RepoPRBatch(repo=r, ok=True, open_prs=(open_902,), by_number={902: open_902}),
    )

    # Predecessor hands off to successor; PR #902 leaves OPEN and becomes MERGED during the gap.
    _write_worker_task(tasks, p_id, status="no_deliverable", run_nonce=p_nonce, orchestrator_stream_id="epic:6943", repo=None)
    _write_worker_task(tasks, s_id, status="running", run_nonce=s_nonce, orchestrator_stream_id="epic:6943", repo=None)
    _record_takeover(tasks, p_id, p_nonce, s_id, s_nonce)
    merged_902 = pr_wait.ObservedPR(
        repo=repo, number=902, state="MERGED", head_sha=head, head_ref="agy/w-gap",
        checks_state="none", verdict_state="none", in_merge_queue=False, merge_commit=msha2,
    )
    ps, oks = run_seat_wait(
        recipient=s_id, timeout=0.0, watch_parent_task_id=s_id, deliver_mail=True,
        root=plane, tasks_dir=tasks, worker_id=f"{s_id}-{s_nonce}",
        clock=clock.monotonic, sleep_fn=clock.sleep, utc_now=clock.utc_now,
        repo_pr_reader=lambda r, *, pr_numbers=(), **_kw: pr_wait.RepoPRBatch(
            repo=r, ok=True, open_prs=(), by_number={902: merged_902} if 902 in pr_numbers else {}
        ),
    )
    assert oks is True
    assert ps["event"] == "pr"
    assert ps["pr_event"] == "merged"
    assert any(f"pr {repo}#902 state=MERGED" in ln and f"merge={msha2}" in ln for ln in ps["lines"])


def test_documented_drive_epic_seat_wait_command_executes_in_lead_env(
    isolated_env: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: the seat-wait command documented in drive-epic fails to parse or misses lead mail when run verbatim."""
    plane, tasks, _ = isolated_env
    text = machinery_path("agents_extensions/shared/skills/drive-epic/SKILL.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```bash\n(.*?)```", text, re.DOTALL)
    seat_blocks = [b.strip() for b in blocks if "seat-wait" in b]
    assert len(seat_blocks) == 1
    tokens = shlex.split(seat_blocks[0])
    seat_argv = tokens[tokens.index("seat-wait") :]
    parsed = cli.build_parser().parse_args(seat_argv)
    assert parsed.command == "seat-wait"
    assert parsed.recipient is None
    assert parsed.timeout is None

    lead_id, lead_nonce = "turn-doc-cmd", "d" * 32
    _write_worker_task(tasks, lead_id, status="running", run_nonce=lead_nonce, orchestrator_stream_id="epic:6943", repo=None)
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", lead_id)
    monkeypatch.setenv("SESSION_HANDOFF_AGENT", "claude-infra")
    monkeypatch.setenv("LU_INBOX_WORKER", f"{lead_id}-{lead_nonce}")
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_AGENT", "claude")
    _publish(plane, sender="claude-cto", recipient="claude-infra", kind="question", body="order: check status")

    rc = cli.main(seat_argv)
    assert rc == cli.EXIT_OK
    out = json.loads(capsys.readouterr().out)
    assert out["event"] == "mail"
    assert out["recipient"] == "claude-infra"
    assert out["mail"]["body"] == "order: check status"


@pytest.fixture
def seat_graphql(monkeypatch):
    """Serve GitHub-shaped responses and count sends at the shared client's boundary."""
    from lu_machinery.common import github_client
    from tests.orchestration.test_pr_wait import RECORDER_LOGIN

    nodes, costs = {}, []

    def request(_client, method, endpoint, *, payload, **_kwargs):
        assert (method, endpoint) == ("POST", "graphql")
        query = payload["query"]
        fields = {}
        numbers = [int(n) for n in re.findall(r"pullRequest\(number:\s*(\d+)\)", query)]
        for n in numbers:
            fields[f"p_{n}"] = nodes.get(n)
        if "pullRequests(" in query:
            opened = [node for node in nodes.values() if node["state"] == "OPEN"]
            if "nodes { ...PrWaitFields }" in query:
                cost = 6  # Incident query, also sampled with 2 or 3 numbered aliases.
            else:
                cost = 1
                opened = [{k: row[k] for k in ("number", "isCrossRepository", "headRefName")} for row in opened]
            fields["pullRequests"] = {"nodes": opened, "pageInfo": {"hasNextPage": False}}
        else:
            cost = 2 if len(numbers) == 25 else 1
        costs.append(cost)
        data = {"viewer": {"login": RECORDER_LOGIN}, "rateLimit": {"cost": cost},
                "repository": fields, "r0": fields}
        return github_client.Result(value={"data": data})

    monkeypatch.setattr(github_client.GitHubClient, "request", request)
    return nodes, costs


def test_ten_waiting_leads_share_hour_of_pr_reads(isolated_env, seat_graphql):
    """Separate leads watching disjoint workers cannot each spend a repo scan per interval."""
    from tests.orchestration.test_pr_wait import REPO, _gql_pr_node

    plane, _, _ = isolated_env
    nodes, costs = seat_graphql
    clock = FakeClock()
    leads = [seat_wait._PRWatcher(state_path=plane / f"lead-{i}.json") for i in range(10)]
    for n in range(1, 26):
        nodes[n] = _gql_pr_node(n, head_ref=f"branch-{n}", comments_truncated=True)
    for _ in range(80):
        for i, lead in enumerate(leads):
            workers = [
                {"task_id": f"worker-{n}", "status": "running", "repo": REPO, "branches": (f"branch-{n}",)}
                for n in nodes if n % 10 == i
            ]
            events, rows = lead.poll(workers=workers, now_mono=clock.mono, now_utc=clock.utc.timestamp())
            assert not events
            assert {row["number"] for row in rows} == {n for n in nodes if n % 10 == i}
        clock.advance(45)
    assert sum(costs) <= 400, (len(costs), sum(costs))


@pytest.mark.parametrize("event", ["merged", "ci_red", "verdict_rejected", "opened"])
def test_shared_pr_refresh_wakes_owner_by_next_poll(isolated_env, seat_graphql, event):
    """A second lead must observe the first lead's refresh without another request or TTL."""
    from tests.orchestration.test_pr_wait import REPO, _gql_pr_node, _gql_verdict_comment

    plane, tasks, _ = isolated_env
    nodes, costs = seat_graphql
    clock = FakeClock()
    lead = "turn-observer"
    _write_worker_task(tasks, lead, run_nonce="a" * 32, orchestrator_stream_id="epic:1")
    if event == "opened":
        _write_worker_task(tasks, "worker", run_nonce="b" * 32, parent_task_id=lead,
                           repo=REPO, worktree_branch="new")
    else:
        nodes[7] = _gql_pr_node(7)
    peer = seat_wait._PRWatcher(state_path=plane / "seat_wait_state" / "peer.json", explicit_prs=[(REPO, 7)])
    shared_sends = []

    def publish(seconds):
        clock.sleep(seconds)
        if event == "merged":
            nodes[7] = _gql_pr_node(7, state="MERGED", merged=True, merge_sha="d" * 40)
        elif event == "ci_red":
            nodes[7]["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]["nodes"][0]["conclusion"] = "FAILURE"
        elif event == "verdict_rejected":
            nodes[7] = _gql_pr_node(7, comments=[_gql_verdict_comment("CHANGES_REQUESTED")])
        else:
            nodes[7] = _gql_pr_node(7, head_ref="new")
        if clock.mono == 1045:
            peer.poll(workers=[], now_mono=clock.mono, now_utc=clock.utc.timestamp())
            shared_sends.append(len(costs))

    payload, ok = run_seat_wait(
        recipient=lead, worker_id=lead, timeout=46, watch_parent_task_id=lead, deliver_mail=True,
        root=plane, tasks_dir=tasks, prs=[] if event == "opened" else [(REPO, 7)],
        clock=clock.monotonic, sleep_fn=publish, utc_now=clock.utc_now,
    )
    assert ok and payload.get("pr_event") == event, payload
    assert payload["pr_events"][0]["number"] == 7
    assert clock.mono == 1045 and shared_sends == [len(costs)]


@pytest.mark.parametrize("reason", ["pool_exhausted", "retry_after"])
def test_shared_hold_reports_once_and_does_not_delay_local_wakes(isolated_env, monkeypatch, capsys, reason):
    """A hold must survive rearming without repeat probes or blocking mail and worker ends."""
    from lu_machinery.common import github_client

    plane, tasks, _ = isolated_env
    clock = FakeClock()
    calls = []
    reset = int(clock.utc.timestamp()) + 300

    def refuse(*_args, **_kwargs):
        calls.append(clock.mono)
        return github_client.Result(error="github_rate_limited", reason=reason, reset_at=reset)

    monkeypatch.setattr(github_client.GitHubClient, "request", refuse)
    lead = "lead-budget"
    _write_worker_task(tasks, lead, run_nonce="a" * 32, orchestrator_stream_id="epic:1")
    worker = _write_worker_task(tasks, "worker", run_nonce="b" * 32, parent_task_id=lead)

    def wait(timeout):
        return run_seat_wait(
            recipient=lead, worker_id=lead, timeout=timeout, watch_parent_task_id=lead, deliver_mail=True,
            root=plane, tasks_dir=tasks, prs=[("owner/repo", 1)],
            clock=clock.monotonic, sleep_fn=clock.sleep, utc_now=clock.utc_now,
        )[0]

    assert wait(100)["event"] == "timeout"
    _publish(plane, sender="worker", recipient=lead, body="question: review?")
    assert wait(10)["event"] == "mail"
    worker.write_text(json.dumps({**json.loads(worker.read_text()), "status": "done"}))
    assert wait(10)["event"] == "workers"
    assert clock.mono == 1100 and calls == [1000]
    assert capsys.readouterr().err.count(reason) == 1


def test_joining_lead_does_not_move_expiry_or_refetch_its_peers(isolated_env, seat_graphql):
    """Cold arrivals must not multiply a large watch list or postpone an existing watch."""
    from tests.orchestration.test_pr_wait import REPO, _gql_pr_node

    plane, _, _ = isolated_env
    nodes, costs = seat_graphql
    clock = FakeClock()
    for n in range(1, 26):
        nodes[n] = _gql_pr_node(n, comments_truncated=True)
    first = seat_wait._PRWatcher(state_path=plane / "first.json", explicit_prs=[(REPO, n) for n in range(1, 25)])
    second = seat_wait._PRWatcher(state_path=plane / "second.json", explicit_prs=[(REPO, 25)])

    def poll(lead):
        return lead.poll(workers=[], now_mono=clock.mono, now_utc=clock.utc.timestamp())[0]

    assert not poll(first)
    clock.advance(44)
    assert not poll(second)
    nodes[1] = _gql_pr_node(1, state="MERGED", merged=True)
    clock.advance(1)
    assert [event["number"] for event in poll(first)] == [1]
    assert not poll(second)
    assert costs == [1, 1, 2]


def test_failed_shared_read_stays_unknown_until_next_interval(isolated_env, monkeypatch):
    """A gateway failure must not make each waiter immediately retry the same request."""
    from lu_machinery.common import github_client
    from tests.orchestration.test_pr_wait import REPO, _gql_pr_node

    plane, _, _ = isolated_env
    clock = FakeClock()
    calls = []

    def request(*_args, **_kwargs):
        calls.append(clock.mono)
        if clock.mono == 1000:
            return github_client.Result(status=502, error="github_unavailable")
        return github_client.Result(value={"data": {"r0": {"p_9": _gql_pr_node(9, state="MERGED")}}})

    monkeypatch.setattr(github_client.GitHubClient, "request", request)
    leads = [seat_wait._PRWatcher(state_path=plane / f"lead-{i}.json", explicit_prs=[(REPO, 9)]) for i in range(2)]
    for state in ("unknown", "MERGED"):
        for lead in leads:
            events, rows = lead.poll(workers=[], now_mono=clock.mono, now_utc=clock.utc.timestamp())
            assert rows[0]["state"] == state
            assert bool(events) == (state == "MERGED")
        clock.advance(45)
    assert calls == [1000, 1045]


@pytest.mark.parametrize("announced", [False, True])
def test_refused_start_wakes_orderer_once_and_remains_waitable(isolated_env, monkeypatch, announced):
    """An immediate refusal was silent or sent both a handover and the queue completion."""
    from lu_machinery.dispatcher import item_owner, ownership, store, worker
    from lu_machinery.dispatcher.types import StartRefusal

    plane, tasks, _ = isolated_env
    monkeypatch.delenv(ownership.TASK_ID_ENV, raising=False)
    clock = FakeClock()
    task = "refused-start"
    hold = {"schema_version": 2, "task_id": task, "run_nonce": "a" * 32, "started_at": store.now(),
            "status": "spawning", "admission_hold": True, "owner": task, "deputy": "claude-cto"}
    if announced:
        (tasks / f"{task}.json").write_text(json.dumps(hold))

    def refuse(seconds):
        clock.sleep(seconds)
        if len(clock.sleeps) == 1:
            store.record_admission_refusal(
                task, "codex", {"initiator": "claude-cto"}, StartRefusal.ELIGIBILITY,
                detail="private diagnostics", hold=hold if announced else None,
                trace={"announced_run_nonce": hold["run_nonce"]} if announced else None,
            )

    payload, ok = run_seat_wait(recipient="claude-cto", timeout=10, root=plane, tasks_dir=tasks,
                                clock=clock.monotonic, sleep_fn=refuse, utc_now=clock.utc_now)
    assert ok and payload["event"] == "mail"
    [record] = store.list_tasks()
    waited, code = worker.wait(record["task_id"], record["run_nonce"], timeout=1)
    assert code == 1 and waited["never_started_reason"] == "route_eligibility"
    assert record["status"] == "failed"
    assert (record["task_id"] == task) == announced
    item_owner.hand_over([record])
    with AuthorityService(root=plane) as service:
        [lease] = service.claim_deliveries("claude-cto", "reader", lease_seconds=60, max_attempts=3)
        assert payload["mail"]["message_id"] == lease.delivery.message_id
        body = service.read_message_body(lease.delivery.message_id)
        assert task in body and "route_eligibility" in body and "private diagnostics" not in body
        assert "will not start automatically" in body


@pytest.mark.parametrize("handover", ["immediate", "delayed", "archived"])
def test_watched_refusal_does_not_wake_again_as_a_worker_end(isolated_env, handover):
    """The worker watch could wake the seat before or after its refusal mail for the same run."""
    from lu_machinery.dispatcher import item_owner, store

    plane, tasks, _ = isolated_env
    clock = FakeClock()
    path = _write_task(tasks, "child")
    record = json.loads(path.read_text())

    def settle(seconds):
        clock.sleep(seconds)
        if record["status"] == "running":
            record.update(owner="child", status="failed", never_started_reason="worker_placement")
            store._write(path, record)
            if handover == "delayed":
                return
        if not record.get("owner_handover"):
            item_owner.hand_over([record])
            if handover == "archived":
                archive = tasks / "archive"
                archive.mkdir(exist_ok=True)
                path.rename(archive / path.name)

    def wait():
        event, ok = run_seat_wait(recipient="claude-cto", timeout=10, root=plane, tasks_dir=tasks,
                                  watch_cto_tasks=True, clock=clock.monotonic, sleep_fn=settle, utc_now=clock.utc_now)
        assert ok
        return event["event"]

    assert wait() == "mail"
    with AuthorityService(root=plane) as service:
        assert service.claim_next_delivery("claude-cto", "reader", lease_seconds=300)
    assert wait() == "timeout"

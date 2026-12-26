"""Cross-agent epic-stream handoff status + claim (#5530)."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.session_streams.db import SessionStreamDatabase
from lu_machinery.session_streams.handoff import (
    claim_stream,
    diagnose_handoff,
    remote_lease_reason,
)
from lu_machinery.session_streams.model import EntryType, Lease, LeaseHolder
from lu_machinery.session_streams.store import SessionStreamStore

NOW = datetime(2026, 7, 20, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize("expired", [False, True])
def test_remote_diagnosis_is_actionable_without_local_recovery(tmp_path: Path, expired: bool) -> None:
    def forbidden_probe(_process_id: int) -> bool:
        pytest.fail("remote diagnosis must not probe the holder process")

    store = SessionStreamStore(SessionStreamDatabase(tmp_path / "remote.sqlite3"), _process_probe=forbidden_probe)
    holder = LeaseHolder("codex", "codex-cli", "remote-predecessor", process_id=os.getpid())
    lease, _ = store.claim_remote_session(
        stream_id="epic:999991",  # allow-hardcoded-epic: synthetic remote diagnosis fixture
        holder=holder,
        lineage_id="remote-diagnosis",
        ttl_seconds=30,
        session_id="predecessor-session",
        lease_id="predecessor-lease",
        now=NOW,
    )
    observed = NOW + timedelta(seconds=30 if expired else 29)
    before = store.dump_stream(lease.stream_id)
    status = diagnose_handoff(store, lease.stream_id, now=observed)
    assert status.claimable_force_close is False
    assert status.holder_process_alive is None
    assert status.lease_expired is expired
    assert "local PID recovery refused" in status.reason
    if expired:
        assert "claim through Monitor TTL/CAS now" in status.reason
        assert "retry" not in status.reason
    else:
        assert f"{holder.agent}/{holder.harness}" in status.reason
        assert f"retry the Monitor claim after {lease.expires_at}" in status.reason
    assert store.dump_stream(lease.stream_id) == before


def test_remote_diagnosis_without_expiry_does_not_infer_claimability() -> None:
    reason = remote_lease_reason(holder_agent="codex", holder_harness="codex-cli", expires_at="", now=NOW)
    assert "expiry is unknown" in reason
    assert "local PID recovery refused" in reason
    assert "claim through Monitor TTL/CAS now" not in reason


def _store(tmp_path: Path, process_state: dict[int, bool] | None = None) -> SessionStreamStore:
    state = process_state if process_state is not None else {}
    return SessionStreamStore(
        SessionStreamDatabase(tmp_path / "streams.sqlite3"),
        _process_probe=lambda process_id: state.get(process_id, False),
    )


def _holder(agent: str = "codex", pid: int = 1001, instance: str = "codex-inst-1") -> LeaseHolder:
    return LeaseHolder(
        agent=agent,
        harness="native_codex",
        instance_id=instance,
        process_id=pid,
        task_id=f"{agent}-task",
    )


def test_diagnose_empty_stream_is_claimable_open(tmp_path: Path) -> None:
    store = _store(tmp_path)
    # open once so stream exists, then close
    lease = store.open_session(
        stream_id="epic:4542",
        holder=_holder(),
        lineage_id="lineage-a",
        ttl_seconds=60,
        now=NOW,
    )
    store.close_session(lease, now=NOW + timedelta(seconds=1))
    status = diagnose_handoff(store, "epic:4542", now=NOW + timedelta(hours=1))
    assert status.session_id is None
    assert status.claimable_force_close is False
    assert "safe to open" in status.reason


def test_diagnose_expired_dead_holder_claimable(tmp_path: Path) -> None:
    state = {1001: True}
    store = _store(tmp_path, state)
    store.open_session(
        stream_id="epic:4542",
        holder=_holder(pid=1001),
        lineage_id="lineage-a",
        ttl_seconds=60,
        now=NOW,
    )
    # Simulate crash: process gone, time past TTL
    state[1001] = False
    status = diagnose_handoff(store, "epic:4542", now=NOW + timedelta(minutes=5))
    assert status.lease_expired is True
    assert status.holder_process_alive is False
    assert status.claimable_force_close is True


def test_diagnose_unexpired_dead_holder_claimable(tmp_path: Path) -> None:
    """Crash before TTL: dead PID must be reclaimable without waiting hours."""
    state = {1001: True}
    store = _store(tmp_path, state)
    store.open_session(
        stream_id="epic:4707",
        holder=_holder(pid=1001),
        lineage_id="lineage-a",
        ttl_seconds=6 * 3600,
        now=NOW,
    )
    state[1001] = False
    status = diagnose_handoff(store, "epic:4707", now=NOW + timedelta(seconds=30))
    assert status.lease_expired is False
    assert status.holder_process_alive is False
    assert status.claimable_force_close is True
    assert "dead holder" in status.reason


def test_claim_force_closes_and_opens(tmp_path: Path) -> None:
    state = {1001: True, 2002: True}
    store = _store(tmp_path, state)
    store.open_session(
        stream_id="epic:4542",
        holder=_holder(pid=1001, instance="codex-dead"),
        lineage_id="lineage-codex",
        ttl_seconds=60,
        now=NOW,
    )
    state[1001] = False
    receipt = claim_stream(
        store,
        stream_id="epic:4542",
        agent="claude",
        harness="claude-code",
        instance_id="claude-hramatka-1",
        process_id=2002,
        lineage_id="lineage-claude",
        ttl_seconds=3600,
        now=NOW + timedelta(minutes=5),
    )
    assert receipt["force_closed"] is not None
    assert receipt["lease"]["holder"]["agent"] == "claude"
    status = diagnose_handoff(store, "epic:4542", now=NOW + timedelta(minutes=6))
    assert status.holder_agent == "claude"
    assert status.claimable_force_close is False
    assert status.lease_expired is False


def test_claim_force_closes_unexpired_dead_holder(tmp_path: Path) -> None:
    state = {1001: True, 2002: True}
    store = _store(tmp_path, state)
    store.open_session(
        stream_id="epic:4707",
        holder=_holder(pid=1001, instance="grok-dead"),
        lineage_id="lineage-grok",
        ttl_seconds=6 * 3600,
        now=NOW,
    )
    state[1001] = False
    receipt = claim_stream(
        store,
        stream_id="epic:4707",
        agent="grok",
        harness="grok-tui",
        instance_id="grok-fresh",
        process_id=2002,
        lineage_id="lineage-grok-2",
        ttl_seconds=6 * 3600,
        now=NOW + timedelta(seconds=45),
    )
    assert receipt["force_closed"] is not None
    assert receipt["prior_status"]["lease_expired"] is False
    assert receipt["lease"]["holder"]["agent"] == "grok"


def test_claim_refuses_live_lease(tmp_path: Path) -> None:
    state = {1001: True, 2002: True}
    store = _store(tmp_path, state)
    store.open_session(
        stream_id="epic:4542",
        holder=_holder(pid=1001),
        lineage_id="lineage-codex",
        ttl_seconds=3600,
        now=NOW,
    )
    with pytest.raises(ValueError, match="cannot claim"):
        claim_stream(
            store,
            stream_id="epic:4542",
            agent="claude",
            harness="claude-code",
            instance_id="claude-1",
            process_id=2002,
            lineage_id="lineage-claude",
            now=NOW + timedelta(seconds=10),
        )


def _on_connect(store: SessionStreamStore, monkeypatch: pytest.MonkeyPatch, prepare: Callable[[Any], None]) -> None:
    connect = store.database.connect

    def prepared(**kwargs: Any) -> Any:
        connection = connect(**kwargs)
        prepare(connection)
        return connection

    monkeypatch.setattr(store.database, "connect", prepared)


def _stream_with_history(tmp_path: Path) -> tuple[SessionStreamStore, Lease]:
    store = _store(tmp_path, {1001: True})
    for number in range(3):
        opened = NOW + timedelta(minutes=number)
        lease = store.open_session(
            stream_id="epic:4542", holder=_holder(), lineage_id="history", ttl_seconds=3600, now=opened
        )
        store.append_entry(lease, entry_type=EntryType.NOTE, body="Note.", idempotency_key=str(number), now=opened)
        if number < 2:
            store.close_session(lease, now=opened + timedelta(seconds=1))
    return store, lease


def test_status_does_not_read_the_history_of_the_stream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: the cost of a status grows with every entry and heartbeat ever written to the stream."""
    store, lease = _stream_with_history(tmp_path)
    dump = store.dump_stream(lease.stream_id)
    tables: set[str] = set()

    def record(action: int, table: str | None, *_: Any) -> int:
        if action == sqlite3.SQLITE_READ and table:
            tables.add(table)
        return sqlite3.SQLITE_OK

    _on_connect(store, monkeypatch, lambda connection: connection.set_authorizer(record))
    status = diagnose_handoff(store, lease.stream_id, now=NOW + timedelta(minutes=3))
    assert status.session_id == lease.session_id
    assert {"sessions", "stream_leases"} <= tables
    assert not tables & {"entries", "entry_refs", "lease_events"}

    assert store.dump_live_session(lease.stream_id) == {
        "sessions": [row for row in dump["sessions"] if row["session_id"] == lease.session_id],
        "session_events": [row for row in dump["session_events"] if row["session_id"] == lease.session_id],
        "lease": dump["lease"],
    }


def test_status_reads_session_and_lease_from_one_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a handover between two reads pairs the old session with the lease of the next one."""
    store, lease = _stream_with_history(tmp_path)
    writer = _store(tmp_path, {1001: True})
    successors: list[Lease] = []

    def hand_over(statement: str) -> None:
        if "FROM stream_leases" in statement and not successors:
            writer.close_session(lease, now=NOW + timedelta(minutes=3))
            successors.append(
                writer.open_session(
                    stream_id=lease.stream_id,
                    holder=_holder(instance="successor"),
                    lineage_id="successor",
                    ttl_seconds=3600,
                    now=NOW + timedelta(minutes=3),
                )
            )

    _on_connect(store, monkeypatch, lambda connection: connection.set_trace_callback(hand_over))
    status = diagnose_handoff(store, lease.stream_id, now=NOW + timedelta(minutes=4))
    assert (status.session_id, status.holder_instance_id) == (lease.session_id, lease.holder.instance_id)
    after = diagnose_handoff(store, lease.stream_id, now=NOW + timedelta(minutes=4))
    assert [(after.session_id, after.holder_instance_id)] == [(s.session_id, "successor") for s in successors]

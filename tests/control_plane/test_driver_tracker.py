"""Owner-order digest through the CLI with an isolated journal and a captured outbox."""

import json
import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from lu_machinery.control_plane import driver_tracker as tracker
from tests.test_driver_tracker import _OrderFakeConn, _watch_item


@pytest.fixture
def outbox(monkeypatch, tmp_path):
    conn = _OrderFakeConn(now=datetime(2026, 12, 26, 6, 30, tzinfo=UTC))
    sent = []
    monkeypatch.setattr(tracker, "connect", lambda: conn)
    monkeypatch.setenv(tracker.OWNER_MESSAGES_DIR_ENV, str(tmp_path))

    def capture(cmd, *, input, **kwargs):
        sent.append(input.decode())
        return subprocess.CompletedProcess(cmd, 0, b"{}", b"")

    monkeypatch.setattr(tracker.subprocess, "run", capture)
    return conn, sent


def test_large_digest_never_fans_out_or_resends_in_the_evening(outbox, capsys):
    conn, sent = outbox
    for number in range(1, 5001):
        _watch_item(conn, number, age=number)
    for number in range(5001, 5101):
        _watch_item(conn, number, kind="owner_wait")
    _watch_item(conn, 1, age=1, target_utc=conn.now - timedelta(hours=1))
    _watch_item(conn, 2, age=2, target_utc=conn.now - timedelta(hours=1))

    args = ["owner-orders", "digest", "--publish", "--sender", "devops"]
    assert tracker.main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert len(sent) == 1
    assert result["digest"]["messages"] == sent
    lines = sent[0].splitlines()
    assert len(lines) <= 25
    assert "5000" in sent[0] and "100" in sent[0]
    assert "lu-driver-state owner-orders list --all --json" in sent[0]
    assert [line.split()[1] for line in lines if line[0].isdigit()] == [
        "C-0002", "C-0001", *(f"C-{n}" for n in range(5000, 4992, -1))
    ]
    assert len(conn.journal) == 1 and len(conn.journal[0]["body"]) <= 2000

    conn.now += timedelta(hours=12)
    _watch_item(conn, 5101, age=0)
    assert tracker.main(args) == 0
    assert json.loads(capsys.readouterr().out)["published"] is False
    assert len(sent) == len(conn.journal) == 1


def test_previous_digest_cutoff_distinguishes_new_and_newly_overdue(outbox):
    conn, sent = outbox
    _watch_item(conn, 1, age=10, target_utc=conn.now - timedelta(days=1))
    _watch_item(conn, 2, age=9, target_utc=conn.now + timedelta(hours=1))
    _watch_item(conn, 3, age=0, statement="Check every day")
    tracker.owner_orders_digest(conn, publish=True)
    conn.now += timedelta(days=1)
    _watch_item(conn, 4, age=0)
    tracker.owner_orders_digest(conn, publish=True)
    assert len(sent) == 2
    assert "1 new" in sent[1] and "2 newly overdue" in sent[1]
    assert "3 overdue" in sent[1]


def test_legacy_slot_journal_prevents_replaying_a_partial_digest(outbox):
    conn, sent = outbox
    conn.journal.append({
        "id": 1, "occurred_at": conn.now, "source_key": "owner-orders-digest:2026-12-26:morning",
    })
    conn.now += timedelta(hours=12)
    tracker.owner_orders_digest(conn, publish=True)
    assert sent == []
    assert len(conn.journal) == 1


@pytest.mark.parametrize("timeout", [False, True])
def test_failed_fleet_send_does_not_consume_the_day(outbox, monkeypatch, timeout):
    conn, sent = outbox
    capture = tracker.subprocess.run

    def fail(cmd, **kwargs):
        if timeout:
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        return subprocess.CompletedProcess(cmd, 3, b"", b"")

    monkeypatch.setattr(tracker.subprocess, "run", fail)
    with pytest.raises(ValueError, match="fleet_comms publish"):
        tracker.owner_orders_digest(conn, publish=True)
    assert not conn.journal
    monkeypatch.setattr(tracker.subprocess, "run", capture)
    tracker.owner_orders_digest(conn, publish=True)
    assert len(sent) == len(conn.journal) == 1

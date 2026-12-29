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


@pytest.mark.parametrize(
    ("slot", "total", "overdue", "checks", "answers", "messages", "finished"),
    [
        ("morning", 1539, 44, 15, 0, 1788, 828),
        ("morning", 123456, 112233, 100001, 100, 666666, 555555),
        ("evening", 123456, 112233, 100001, 100, 666666, 555555),
    ],
)
def test_digest_fits_journal_without_losing_fleet_counts(
    outbox, monkeypatch, slot, total, overdue, checks, answers, messages, finished,
):
    """A full Fleet headline must never overflow the journal after the daily key is spent."""
    conn, sent = outbox
    conn.now = datetime(2026, 12, 29, 6, 30, tzinfo=UTC)
    _watch_item(conn, 1)
    report = tracker.owner_orders_list(conn, include_all=True)
    item = report["items"][0]
    # Reuse the two row shapes so a six-digit list needs no extra database fixtures.
    report["items"] = [{**item, "overdue": True}] * overdue + [item] * (total - overdue)
    counts = report["counts"]
    counts["unproven_total"] = total
    counts["waiting"] = [counts["oldest"]] * answers
    counts["messages_not_looked_at"] = {"count": messages, "oldest": counts["oldest"]}
    counts["dispositions"].update(red_standing_steps=checks, finished_without_later_proof=finished)
    monkeypatch.setattr(tracker, "owner_orders_list", lambda *args, **kwargs: report)

    result = tracker.owner_orders_digest(conn, publish=True, slot=slot)
    [entry] = conn.journal
    assert 1 <= len(entry["headline"]) <= 140
    assert entry["body"] == sent[0][:2000]
    assert result["digest"]["headline"] in sent[0].splitlines()
    for count in (f"{total} unproven", f"{overdue} overdue", f"{answers} awaiting answers"):
        assert count in entry["headline"]
    for count in (f"{checks} checks", f"orders: {messages}", f"later proof: {finished}"):
        assert count in result["digest"]["headline"]


@pytest.mark.parametrize(
    ("field", "text"), [("headline", ""), ("headline", "x" * 141), ("body", "x" * 2001)],
    ids=["empty-headline", "long-headline", "long-body"],
)
def test_invalid_digest_text_names_field_before_delivery(outbox, monkeypatch, capsys, field, text):
    """An invalid journal field must fail the CLI before Fleet receives the report."""
    conn, sent = outbox
    format_digest = tracker.format_owner_orders_digest

    def invalid(*args, **kwargs):
        digest = format_digest(*args, **kwargs)
        digest["journal_body" if field == "body" else "journal_headline"] = text
        return digest

    monkeypatch.setattr(tracker, "format_owner_orders_digest", invalid)
    assert tracker.main(["owner-orders", "digest", "--publish"]) == 2
    assert field in capsys.readouterr().err
    assert not sent and not conn.journal


def test_large_digest_stays_within_ten_lines_and_sends_once_per_utc_day(outbox, capsys):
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
    assert len(lines) <= 10
    assert "5000 unproven" in sent[0] and "100 awaiting answers" in sent[0]
    assert "2 overdue" in sent[0] and "overdue target" in sent[0]
    assert "lu-driver-state owner-orders list --all --json" in sent[0]
    assert [line.split()[1] for line in lines if line[0].isdigit()] == [
        "C-0002", "C-0001", "C-5000", "C-4999", "C-4998", "C-4997"
    ]
    assert len(conn.journal) == 1 and len(conn.journal[0]["body"]) <= 2000

    conn.now += timedelta(hours=12)
    _watch_item(conn, 5101, age=0)
    assert tracker.main(args) == 0
    retry = json.loads(capsys.readouterr().out)
    assert retry["published"] is False and retry["journal_id"] == result["journal_id"]
    assert len(sent) == len(conn.journal) == 1

    conn.now += timedelta(days=1)
    assert tracker.main(args) == 0
    tomorrow = json.loads(capsys.readouterr().out)
    assert tomorrow["published"] is True and tomorrow["journal_id"] != result["journal_id"]
    assert len(sent) == len(conn.journal) == 2
    assert len(sent[1].splitlines()) <= 10
    assert "5001 unproven" in sent[1] and "C-4996" in sent[1]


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


@pytest.mark.parametrize(("hours", "renewed"), [(24, False), (12, True), (24, True)])
def test_past_target_does_not_hide_expiry_of_previously_fresh_standing_proof(outbox, hours, renewed):
    conn, sent = outbox
    ident = _watch_item(conn, 1, statement="Check every day", target_utc=conn.now - timedelta(days=3))
    conn.events.append({
        "item_id": ident, "what": tracker.STANDING_CHECK_EVENT, "utc": conn.now,
        "to_value": json.dumps({"check": "verify release", "period_hours": hours}),
    })
    tracker.record_evidence(conn, ident, "Checked", "gh run view 123", "success")
    assert tracker.owner_orders_digest(conn, publish=True)["counts"]["unproven_total"] == 0
    if renewed:
        conn.now += timedelta(hours=1)
        tracker.record_evidence(conn, ident, "Rechecked", "gh run view 124", "success")
        if hours == 24:
            conn.now += timedelta(days=1)
    conn.now += timedelta(days=1)
    tracker.owner_orders_digest(conn, publish=True)
    assert "1 newly overdue" in sent[1]


@pytest.mark.parametrize("changed", [False, True])
def test_interrupted_journal_write_recovers_daily_key_without_resending(outbox, monkeypatch, changed):
    conn, sent = outbox
    capture = tracker.subprocess.run
    append = tracker.add_journal

    def interrupt(*args):
        raise OSError("journal unavailable")

    def keyed_send(cmd, *, input, **kwargs):
        assert cmd[-1] == "owner-orders-digest-2026-12-26"
        if sent:
            if input == sent[0].encode():
                return subprocess.CompletedProcess(cmd, 0, b"{}", b"")
            return subprocess.CompletedProcess(cmd, 3, b"", b"idempotency_key_reused_with_different_payload\n")
        return capture(cmd, input=input, **kwargs)

    monkeypatch.setattr(tracker.subprocess, "run", keyed_send)
    monkeypatch.setattr(tracker, "add_journal", interrupt)
    with pytest.raises(OSError, match="journal unavailable"):
        tracker.owner_orders_digest(conn, publish=True)
    assert len(sent) == 1 and not conn.journal
    monkeypatch.setattr(tracker, "add_journal", append)
    if changed:
        conn.now += timedelta(hours=12)
    result = tracker.owner_orders_digest(conn, publish=True)
    assert len(sent) == len(conn.journal) == 1
    if changed:
        assert result["published"] is False
        assert conn.journal[0]["body"] != result["digest"]["fleet_body"]
    else:
        assert conn.journal[0]["body"] == sent[0]
    assert len(conn.journal[0]["headline"]) <= 140
    assert conn.journal[0]["occurred_at"].date() == conn.now.date()
    assert tracker.owner_orders_digest(conn, publish=True)["journal_id"] == result["journal_id"]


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


def test_monitor_line_and_daily_summary_report_the_same_order_message_and_legacy_done_numbers(outbox, tmp_path):
    """Defect class: Monitor's owner_line and the daily summary diverge on open orders, unreviewed messages, or pre-#3536 done count (#3539)."""
    conn, _sent = outbox
    conn.now = datetime(2026, 12, 28, 6, 30, tzinfo=UTC)
    (tmp_path / "2026-12-19.md").write_text("07:00Z Check the export button.\n", encoding="utf-8")
    (tmp_path / "2026-12-21.md").write_text("08:00Z Check another button.\n", encoding="utf-8")
    _watch_item(conn, 1, age=5, statement="Open order one")
    _watch_item(conn, 2, age=4, statement="Open order two")
    legacy = _watch_item(conn, 3, age=10, status="done", statement="Legacy finished order")
    conn.events.append({
        "item_id": legacy, "what": "status", "to_value": "done", "reason": "legacy",
        "utc": tracker.ORDER_PROOF_RULE_MERGED_UTC - timedelta(days=1),
    })

    listing = tracker.owner_orders_list(conn, owner_messages_dir=tmp_path)
    digest = tracker.owner_orders_digest(conn, slot="morning")
    monitor_line = listing["counts"]["owner_line"]
    body = digest["digest"]["fleet_body"]
    headline = digest["digest"]["headline"]

    assert "2 open orders" in monitor_line
    assert "messages not looked at for orders: 2, oldest 2026-12-19" in monitor_line
    assert "finished without the later proof: 1" in monitor_line
    assert f"For the owner — {monitor_line}" == body.splitlines()[0]
    assert "2 unproven" in headline
    assert "messages not looked at for orders: 2, oldest 2026-12-19" in headline
    assert "finished without the later proof: 1" in headline


def test_message_verdict_and_retraction_update_monitor_line_and_daily_digest_together(outbox, tmp_path):
    """Defect class: Monitor's owner_line and daily digest diverge or ignore NO_ORDER verdicts and retractions (#3539 AC-01/AC-02)."""
    conn, _sent = outbox
    conn.now = datetime(2026, 12, 28, 6, 30, tzinfo=UTC)
    (tmp_path / "2026-12-19.md").write_text("07:00Z Should we keep synthetic draft one?\n", encoding="utf-8")
    (tmp_path / "2026-12-21.md").write_text("08:00Z Check synthetic draft two.\n", encoding="utf-8")
    _watch_item(conn, 1, age=5, statement="Open order one")

    tsv = tmp_path / "verdicts.tsv"
    tsv.write_text("MSG-20261219-0700\tNO_ORDER\tShort chat reply\n", encoding="utf-8")
    tracker.owner_orders_apply(
        conn, tsv, apply=True, operator_ref="yes of 2026-12-28 06:00Z", owner_messages_dir=tmp_path
    )

    listing = tracker.owner_orders_list(conn, owner_messages_dir=tmp_path)
    digest = tracker.owner_orders_digest(conn, slot="morning")
    assert "messages not looked at for orders: 1, oldest 2026-12-21" in listing["counts"]["owner_line"]
    assert f"For the owner — {listing['counts']['owner_line']}" == digest["digest"]["fleet_body"].splitlines()[0]
    assert "messages not looked at for orders: 1, oldest 2026-12-21" in digest["digest"]["headline"]

    conn.now += timedelta(minutes=1)
    tracker.owner_orders_retract_verdict(conn, "MSG-20261219-0700", "Needs second look")
    after_retract = tracker.owner_orders_list(conn, owner_messages_dir=tmp_path)
    digest_after = tracker.owner_orders_digest(conn, slot="morning")
    assert "messages not looked at for orders: 2, oldest 2026-12-19" in after_retract["counts"]["owner_line"]
    assert f"For the owner — {after_retract['counts']['owner_line']}" == digest_after["digest"]["fleet_body"].splitlines()[0]

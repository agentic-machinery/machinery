"""Lost and duplicate external wakes, using a local gateway and a manually advanced clock."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from itertools import pairwise

import pytest

from lu_machinery.fleet_comms import authority, cli
from lu_machinery.fleet_comms import external_wake as wake
from lu_machinery.fleet_comms.authority import AuthorityService

START = "2026-01-01T00:00:00Z"
SENT = "2026-01-01T00:00:01Z"
BODY = "private message sentinel"


class Idle(Exception):
    """Stop the foreground loop at its first idle wait."""


@pytest.fixture
def plane(tmp_path, monkeypatch):
    root = tmp_path / "plane"
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(root))
    assignments = tmp_path / "assignments.yaml"
    assignments.write_text("external_recipients: [alpha, beta, gamma]\n")
    monkeypatch.setattr(wake.agent_identity, "ASSIGNMENTS_PATH", assignments)
    monkeypatch.setattr(authority, "_load_roster", lambda: (frozenset({"alpha", "beta", "gamma"}), True))
    monkeypatch.setenv(wake.SETTINGS_ENV, json.dumps({"alpha": START, "beta": START}))
    script = tmp_path / "private-script.py"
    config = tmp_path / "private-config"
    script.write_text("""
import json, sys
from pathlib import Path
assert sys.argv[1] == "--config" and sys.stdin.read() == ""
settings = json.loads(Path(sys.argv[2]).read_text())
assert sys.prefix == settings["prefix"]
assert settings["private"] not in Path("/proc/self/cmdline").read_bytes().decode()
with Path(settings['record']).open('a') as log:
    print(json.dumps(sys.argv), file=log)
print(settings['secret'], file=sys.stderr)
sys.stdout.buffer.write(settings['answer'].encode())
sys.exit(settings['exit'])
""")
    monkeypatch.setenv(wake.BOT_SCRIPT_ENV, str(script))
    monkeypatch.setenv(wake.BOT_CONFIG_ENV, str(config))

    def reply(answer="accepted\n", status=0):
        config.write_text(json.dumps({
            "secret": "private key sentinel", "answer": answer, "exit": status, "record": str(tmp_path / "calls"),
            "prefix": sys.prefix, "private": str(tmp_path),
        }))

    reply()

    class Clock(datetime):
        seconds = 0

        @classmethod
        def now(cls, tz):
            return datetime(2026, 1, 1, 0, 0, 10, tzinfo=UTC) + timedelta(seconds=cls.seconds)

    def idle(seconds):
        raise Idle

    monkeypatch.setattr(wake, "sleep", idle)
    monkeypatch.setattr(wake, "datetime", Clock)
    monkeypatch.setattr(wake, "monotonic", lambda: Clock.seconds)
    with AuthorityService(root=root) as service:
        yield service, Clock, reply


def publish(service, bot="alpha", **kwargs):
    return service.publish_message(
        sender="test", recipients=[bot], body=BODY, created_at=kwargs.pop("created_at", SENT), **kwargs,
    ).delivery_ids[0]


def drain():
    with pytest.raises(Idle):
        cli.main(["external-wake"])


@pytest.mark.parametrize("setting", [None, " ", "{}"])
def test_empty_map_must_not_even_resolve_the_store_or_start_a_child(monkeypatch, capsys, setting):
    if setting is None:
        monkeypatch.delenv(wake.SETTINGS_ENV, raising=False)
    else:
        monkeypatch.setenv(wake.SETTINGS_ENV, setting)
    monkeypatch.setattr(wake, "default_plane_root", lambda: pytest.fail("store accessed"))
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("child started"))
    assert cli.main(["external-wake"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "switched off"


@pytest.mark.parametrize("settings", [
    '{"unregistered":"2026-01-01T00:00:00Z"}', '{"alpha":"private-place"}',
    '{"alpha":"2026-01-01T00:00:00Z","alpha":"2026-01-02T00:00:00Z"}',
])
def test_untrusted_or_ambiguous_activation_must_fail_closed(plane, monkeypatch, capsys, settings):
    monkeypatch.setenv(wake.SETTINGS_ENV, settings)
    assert cli.main(["external-wake"]) == cli.EXIT_ERROR
    assert "private-place" not in capsys.readouterr().err


def test_republish_fanout_and_restart_cannot_duplicate_or_settle_mail(plane, tmp_path, capsys, caplog):
    service, _, _ = plane
    direct = publish(service, idempotency_key="twice")
    assert publish(service, idempotency_key="twice") == direct
    service.create_channel("all", subscribers=["alpha", "beta", "gamma"])
    fanout = service.publish_message(sender="test", body=BODY, channel="all", created_at=SENT)
    expected = {direct, *(did for did in fanout.delivery_ids if service.get_delivery(did).recipient != "gamma")}
    before = [service.get_delivery(did) for did in expected]
    schema = service.store.connection.execute("PRAGMA schema_version").fetchone()[0]
    drain()
    drain()
    calls = (tmp_path / "calls").read_text()
    out, err = capsys.readouterr()
    for private in (str(tmp_path), BODY, "private key sentinel"):
        assert private not in calls + out + err + caplog.text
    assert sorted(json.loads(line)[3:] for line in calls.splitlines()) == sorted(
        ["wake", "--bot", row.recipient, "--delivery-id", row.delivery_id] for row in before
    )
    assert [service.get_delivery(did) for did in expected] == before
    assert service.store.connection.execute("PRAGMA schema_version").fetchone()[0] == schema
    assert {tuple(row) for row in service.store.connection.execute(
        "SELECT idempotency_key, subject_id FROM authority_idempotency WHERE namespace='external-wake'"
    )} == {(did, "accepted") for did in expected}


def test_pre_activation_digest_expired_and_claimed_mail_cannot_wake(plane, tmp_path, monkeypatch):
    service, _, _ = plane
    monkeypatch.setenv(wake.SETTINGS_ENV, json.dumps({"alpha": START, "beta": SENT}))
    publish(service, created_at=START)
    publish(service, "beta")
    publish(service, deadline_at="2026-01-01T00:00:10Z")
    service.publish_notice(sender="test", recipient="alpha", body=BODY, idempotency_key="notice", now=SENT)
    publish(service, "beta", created_at="2026-01-01T00:00:02Z", kind="question")
    assert service.claim_next_delivery("beta", "reader", now="2026-01-01T00:00:03Z")
    drain()
    assert not (tmp_path / "calls").exists()


def test_full_page_of_receipts_cannot_hide_a_tied_or_late_delivery(plane, monkeypatch):
    service, clock, _ = plane
    monkeypatch.setattr(wake, "_PAGE", 2)
    tied = sorted(publish(service, created_at="2026-01-01T00:00:02Z") for _ in range(3))
    for did in tied[:2]:
        service.record_external_wake(did, "accepted")
    peer = publish(service, "beta")
    calls = []
    late = []

    def gateway(bot, did):
        calls.append(did)
        if did == peer:
            late.append(publish(service))
        assert len(calls) <= 3
        return "accepted"

    def idle(seconds):
        if clock.seconds:
            raise Idle
        clock.seconds += seconds

    monkeypatch.setattr(wake, "_wake", gateway)
    monkeypatch.setattr(wake, "sleep", idle)
    drain()
    assert calls == [peer, tied[2], late[0]]


def test_timeout_of_100_queued_cannot_starve_peer_or_retry_per_delivery(plane, monkeypatch):
    service, clock, _ = plane
    for _ in range(100):
        publish(service)
    publish(service, "beta")
    calls = []

    def gateway(argv, **kwargs):
        bot = argv[-3]
        calls.append((bot, clock.seconds, argv[-1]))
        if bot == "alpha":
            clock.seconds += kwargs["timeout"]
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output=b"accepted")
        return subprocess.CompletedProcess(argv, 0, b"accepted")

    def advance(seconds):
        if len(calls) == 8:
            raise Idle
        clock.seconds += seconds
        assert clock.seconds <= 240, "lost retry"

    monkeypatch.setattr(wake, "sleep", advance)
    monkeypatch.setattr(subprocess, "run", gateway)
    drain()
    assert calls[1][0] == "beta" and calls[1][1] < 10
    dead = [(when, did) for bot, when, did in calls if bot == "alpha"]
    assert len({did for _, did in dead}) == 1
    assert [b - a - 3 for (a, _), (b, _) in pairwise(dead)] == [5, 10, 20, 40, 60, 60]


def test_late_acceptance_does_not_lock_writer_or_undo_ack_and_second_sender_is_excluded(plane, monkeypatch):
    service, _, _ = plane
    did = publish(service)
    original = wake._wake

    def inside_gateway(bot, delivery):
        monkeypatch.setattr(wake, "_wake", lambda *_: pytest.fail("overlapping gateway call"))
        with pytest.raises(BlockingIOError):
            wake.run()
        service.store.connection.execute("PRAGMA busy_timeout=0")
        lease = service.claim_next_delivery(bot, "reader", now=SENT)
        service.acknowledge_delivery(delivery, worker_id="reader", fence_token=lease.fence_token, now=SENT)
        return original(bot, delivery)

    monkeypatch.setattr(wake, "_wake", inside_gateway)
    drain()
    assert service.get_delivery(did).state == "acknowledged"
    assert service.store.connection.execute(
        "SELECT subject_id FROM authority_idempotency WHERE namespace='external-wake' AND idempotency_key=?", (did,)
    ).fetchone()[0] == "accepted"


def test_rejection_ends_only_one_delivery_and_auth_failure_parks_only_one_bot(plane, monkeypatch, capsys):
    service, clock, reply = plane
    blocked = publish(service)
    behind = publish(service, created_at="2026-01-01T00:00:02Z")
    rejected = publish(service, "beta")
    other = publish(service, "beta", created_at="2026-01-01T00:00:02Z")
    replies = {blocked: "auth_failed", rejected: "permanent_rejected"}
    calls = []
    original = wake._wake

    def gateway(bot, did):
        calls.append(did)
        clock.seconds += 1000
        reply(replies.get(did, "accepted"))
        return original(bot, did)

    monkeypatch.setattr(wake, "_wake", gateway)
    drain()
    assert calls == [blocked, rejected, other]
    assert [json.loads(line)["status"] for line in capsys.readouterr().out.splitlines()] == [
        "auth_failed", "permanent_rejected",
    ]
    replies.clear()
    drain()
    assert calls == [blocked, rejected, other, blocked, behind]
    assert service.get_delivery(rejected).state == "queued"


@pytest.mark.parametrize(("answer", "code"), [
    ("retryable", 0), ("accepted", 1), ("accepted\nprivate diagnostic", 0), (" accepted ", 0), ("", 0),
])
def test_non_success_reply_must_retry_same_id_without_leaking_diagnostics(plane, tmp_path, capsys, answer, code):
    service, _, reply = plane
    did = publish(service)
    reply(answer, code)
    drain()
    reply()
    drain()
    assert [json.loads(line)[-1] for line in (tmp_path / "calls").read_text().splitlines()] == [did, did]
    out, err = capsys.readouterr()
    assert "private" not in out + err


def test_non_regular_config_cannot_reach_the_gateway(plane, tmp_path, monkeypatch):
    service, _, _ = plane
    pipe = tmp_path / "fifo"
    os.mkfifo(pipe)
    monkeypatch.setenv(wake.BOT_CONFIG_ENV, str(pipe))
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("passed a pipe"))
    assert wake._wake("alpha", publish(service)) == "retryable"


def test_scan_refuses_stale_schema_without_migrating_or_calling_gateway(plane, tmp_path):
    service, _, _ = plane
    publish(service)
    conn = service.store.connection
    conn.execute("DELETE FROM comms_schema_migrations WHERE version=(SELECT MAX(version) FROM comms_schema_migrations)")
    conn.commit()
    before = conn.execute("SELECT * FROM comms_schema_migrations").fetchall()
    assert cli.main(["external-wake"]) == cli.EXIT_ERROR
    assert conn.execute("SELECT * FROM comms_schema_migrations").fetchall() == before
    assert not (tmp_path / "calls").exists()

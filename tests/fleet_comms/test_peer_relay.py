"""A write worker placed on a peer reaches main's Fleet Comms authority through the SSH relay."""

from __future__ import annotations

import io
import json
import subprocess
import sys

import pytest

from lu_machinery.fleet_comms import peer_relay
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.fleet_comms.cli import EXIT_ERROR, EXIT_OK, main

PEER = "review-peer"
TASK = "cto-7923-placed"
ALIAS = "main-fleet"


@pytest.fixture
def plane(tmp_path, monkeypatch):
    root = tmp_path / "plane"
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(root))
    monkeypatch.setenv("AB_DB_PATH", str(tmp_path / "unused-legacy.db"))
    return root


@pytest.fixture
def tasks(tmp_path, monkeypatch):
    """Main's task store; ``tasks(task_id, status, server)`` writes one record."""
    root = tmp_path / "tasks"
    root.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(root))

    def write(task_id, status="running", server=PEER):
        record = {"schema_version": 2, "task_id": task_id, "run_nonce": "n", "status": status}
        if server is not None:
            record["placement"] = {"server": server, "reason": "--server"}
        (root / f"{task_id}.json").write_text(json.dumps(record))
        return task_id

    return write


def serve(raw, body=b""):
    """Main's half as sshd runs it: the request in SSH_ORIGINAL_COMMAND, the body on stdin."""
    out, err, stdin = io.StringIO(), io.StringIO(), sys.stdin
    real_out, real_err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = out, err
    try:
        code = peer_relay.serve(PEER, raw, io.BytesIO(body))
    finally:
        sys.stdout, sys.stderr, sys.stdin = real_out, real_err, stdin
    return code, out.getvalue(), err.getvalue()


@pytest.fixture
def ssh(monkeypatch):
    """The peer's ssh to main's forced command; records every argv it was given."""
    calls = []

    def run(argv, *, input, capture_output, timeout, check):
        calls.append(argv)
        assert argv[:4] == ["ssh", "-T", "-o", "BatchMode=yes"] and argv[-3:-1] == ["--", ALIAS]
        code, out, err = serve(argv[-1], input or b"")
        monkeypatch.setenv(peer_relay.RELAY_ENV, ALIAS)  # main's half drops it from this shared process
        return subprocess.CompletedProcess(argv, code, out.encode(), err.encode())

    monkeypatch.setattr(peer_relay.subprocess, "run", run)
    monkeypatch.setenv(peer_relay.RELAY_ENV, ALIAS)
    return calls


def test_placed_worker_publishes_receives_and_acks_on_mains_authority(plane, tasks, ssh, capsys, monkeypatch):
    """Defect class: a placed worker's Fleet publish and receive reach the peer's own empty store
    (channel_not_found), so its messages never reach claude-cto and replies never reach it."""
    tasks(TASK)
    with AuthorityService(root=plane) as service:
        service.create_channel("cto")
    monkeypatch.setattr("sys.stdin", io.StringIO("final report"))
    assert main(["channel", "publish", "cto", "-", "--sender", TASK, "--source", "cto",
                 "--recipient", "claude-cto", "--idempotency-key", f"final-{TASK}"]) == EXIT_OK
    published = json.loads(capsys.readouterr().out)
    assert (published["sender"], published["recipient"]) == (TASK, "claude-cto")
    with AuthorityService(root=plane) as service:
        lease = service.claim_next_delivery("claude-cto", "cto-session")
        assert lease is not None and lease.delivery.message_id == published["message_id"]
        assert service.read_delivery_body(lease.delivery.delivery_id, worker_id="cto-session",
                                          fence_token=lease.fence_token) == "final report"
        service.publish_message(sender="claude-cto", body="grant: docs/", channel="cto", recipients=(TASK,),
                                idempotency_key="reply-1")

    assert main(["deliveries", "receive", "--recipient", TASK, "--worker-id", TASK]) == EXIT_OK
    delivery = json.loads(capsys.readouterr().out)["delivery"]
    assert (delivery["body"], delivery["sender"], delivery["lease_owner"]) == ("grant: docs/", "claude-cto", TASK)
    assert main(["deliveries", "ack", delivery["delivery_id"], "--worker-id", TASK,
                 "--fence-token", str(delivery["fence_token"])]) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["state"] == "acknowledged"
    assert len(ssh) == 3


def published_count(plane):
    with AuthorityService(root=plane) as service:
        return service.store.connection.execute("SELECT COUNT(*) FROM comms_messages").fetchone()[0]


@pytest.mark.parametrize("case", ["other_server", "settled", "unknown_task", "not_placed", "sender_field",
                                  "option_recipient", "body_too_large", "fence_bool"])
def test_relay_acts_only_as_a_live_task_placed_on_its_server(plane, tasks, case):
    """Defect class: a peer's key lets it publish as another identity (a forged sender, an option smuggled into the
    command line) or act for a task it does not run (placed elsewhere, settled, unknown), on main's authority."""
    with AuthorityService(root=plane) as service:
        service.create_channel("cto")
    task = {"other_server": tasks(TASK, server="other-peer"), "settled": tasks(TASK, status="done"),
            "not_placed": tasks(TASK, server=None)}.get(case) or tasks(TASK)
    request = {"verb": "publish", "task": "cto-0-absent" if case == "unknown_task" else task, "channel": "cto",
               "recipients": ["claude-cto"], "idempotency_key": "k1"}
    body = b"report"
    if case == "sender_field":
        request["sender"] = "claude-cto"
    elif case == "option_recipient":
        request["recipients"] = ["--root=/tmp/elsewhere"]
    elif case == "body_too_large":
        body = b"x" * (peer_relay.BODY_MAX_BYTES + 1)
    elif case == "fence_bool":
        request = {"verb": "ack", "task": task, "delivery_id": "authority-delivery_" + "0" * 32, "fence_token": True}
    code, out, _ = serve(json.dumps(request), body)
    expected = {"other_server": "relay_task_not_placed_here", "settled": "relay_task_not_placed_here",
                "unknown_task": "relay_task_not_placed_here", "not_placed": "relay_task_not_placed_here",
                "body_too_large": "relay_body_too_large"}.get(case, "relay_request_invalid")
    assert (code, json.loads(out)) == (EXIT_ERROR, {"error": expected, "content_included": False})
    assert published_count(plane) == 0

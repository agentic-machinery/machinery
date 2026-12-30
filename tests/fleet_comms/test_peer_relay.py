"""A write worker placed on a peer reaches main's Fleet Comms authority through the SSH relay."""

from __future__ import annotations

import io
import json
import os
import shutil
import signal
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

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
    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)
    return root


@pytest.fixture
def tasks(tmp_path, monkeypatch):
    """Main's task store; ``tasks(task_id, status, server)`` writes one record."""
    # This fixture represents main even when pytest itself runs on a placed worker.
    # Tests that exercise the placed client opt in with their own worktree and task id.
    monkeypatch.delenv("LU_PLACED_WORKTREE", raising=False)
    root = tmp_path / "tasks"
    root.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(root))

    def write(task_id, status="running", server=PEER, **fields):
        record = {"schema_version": 2, "task_id": task_id, "run_nonce": "n", "status": status,
                  "initiator": "claude-cto", "mode": "workspace-write", "owned_paths": ["docs/"], **fields}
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
def ssh(monkeypatch, tmp_path):
    """The peer's ssh to main's forced command; records every argv it was given."""
    calls = []
    real = subprocess.run  # the module is shared: main's own git calls keep the real one
    config = tmp_path / "ssh_config"
    config.write_text(f"Host {ALIAS}\n  IdentitiesOnly yes\n  StrictHostKeyChecking yes\n", encoding="utf-8")
    config.chmod(0o600)

    def run(argv, **kwargs):
        if argv[:1] != ["ssh"]:
            return real(argv, **kwargs)
        input = kwargs["input"]
        calls.append(argv)
        assert argv[:6] == ["ssh", "-F", str(config), "-T", "-o", "BatchMode=yes"]
        assert argv[-3:-1] == ["--", ALIAS]
        code, out, err = serve(argv[-1], input or b"")
        monkeypatch.setenv(peer_relay.RELAY_ENV, ALIAS)  # main's half drops it from this shared process
        return subprocess.CompletedProcess(argv, code, out.encode(), err.encode())

    monkeypatch.setattr(peer_relay.subprocess, "run", run)
    monkeypatch.setenv(peer_relay.RELAY_ENV, ALIAS)
    monkeypatch.setenv(peer_relay.SSH_CONFIG_ENV, str(config))
    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)  # a placed write worker runs outside a boundary
    return calls


def _cold_receive(plane, tmp_path, task):
    # A child interpreter has neither pytest's imported modules nor its host binding override.
    code = """
import json, os, sys
from pathlib import Path
from lu_machinery import host_context
host_context.DEFAULT_PATH = Path(os.environ["HOME"]) / "absent"
from lu_machinery.fleet_comms import peer_relay
status = peer_relay.main(["--server", sys.argv[1]])
heavy = {"lu_machinery.agent_runtime.adapters.acpx", "lu_machinery.fleet_comms.fleet_overview",
         "lu_machinery.session_streams.store", "lu_machinery.dispatcher.worker",
         "lu_machinery.orchestration.validate_fleet_taxonomy", "lu_machinery.review.security_paths",
         "lu_machinery.fleet_comms.message_plane", "lu_machinery.fleet_comms.adapter_conformance"}
print(json.dumps(sorted(heavy.intersection(sys.modules))), file=sys.stderr)
sys.exit(status)
"""
    overrides = tmp_path / "overrides"
    overrides.mkdir(exist_ok=True)
    return subprocess.run(
        [sys.executable, "-c", code, PEER], cwd=Path(__file__).resolve().parents[2],
        env={"HOME": str(tmp_path), "LU_STATE_ROOT": str(tmp_path), "LU_TASKS_DIR": os.environ["LU_TASKS_DIR"],
             "FLEET_COMMS_ROOT": str(plane), "LU_CONFIG_DIR": str(overrides),
             "SSH_ORIGINAL_COMMAND": json.dumps({"verb": "receive", "task": task, "nonce": "a" * 32})},
        capture_output=True, text=True, timeout=30, check=False,
    )


def test_empty_receive_does_not_load_provider_adapters_or_fleet_overview(plane, tasks, tmp_path):
    """A fresh forced command must not pay for provider launches or session reporting just to check mail."""
    tasks(TASK, run_nonce="a" * 32)
    other = tasks("other-live-worker")
    with AuthorityService(root=plane) as service:
        service.publish_message(sender="claude-cto", body="still queued", recipients=(other,))
    result = _cold_receive(plane, tmp_path, TASK)
    assert result.returncode == EXIT_OK, result.stderr
    assert json.loads(result.stdout) == {"delivery": None, "content_included": False}
    assert json.loads(result.stderr.splitlines()[-1]) == []


def test_first_receive_refuses_retired_adapter_pin_before_opening_store(plane, tasks, tmp_path):
    """An alias can select a forbidden adapter model even when the recipient itself looks safe."""
    tasks("gemini", run_nonce="a" * 32)
    overrides = tmp_path / "overrides"
    overrides.mkdir()
    (overrides / "agent_defaults.yaml").write_text(
        "acpx:\n  acpx-agy-shadow: {default_model: kimi-retired, fixed_effort: medium}\n"
    )
    result = _cold_receive(plane, tmp_path, "gemini")
    assert result.returncode == EXIT_ERROR and "kimi-retired" in result.stderr
    assert not (plane / "comms.sqlite3").exists()


def test_placed_worker_publishes_receives_and_acks_on_mains_authority(plane, tasks, ssh, capsys, monkeypatch):
    """Defect class: a placed worker's Fleet publish and receive reach the peer's own empty store
    (channel_not_found), so its messages never reach claude-cto and replies never reach it; or a message sent from
    there loses the page of its task."""
    tasks(TASK, page="bio/oleksa-dovbush")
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
        assert service.get_message(published["message_id"]).provenance["Page"] == "bio/oleksa-dovbush"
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


def test_placed_workers_question_keeps_its_mark(plane, tasks, ssh, capsys, monkeypatch):
    """Defect class: the relay refuses or drops the question mark, so a blocked placed worker waits behind reports."""
    tasks(TASK)
    with AuthorityService(root=plane) as service:
        service.create_channel("cto")
    monkeypatch.setattr("sys.stdin", io.StringIO("which option?"))
    assert main(["channel", "publish", "cto", "-", "--sender", TASK, "--source", "cto", "--kind", "question",
                 "--recipient", "claude-cto", "--idempotency-key", f"ask-{TASK}-1"]) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["kind"] == "question"
    with AuthorityService(root=plane) as service:
        lease = service.claim_next_delivery("claude-cto", "cto-session")
        assert service.get_message(lease.delivery.message_id).kind == "question"


def test_read_only_question_reaches_coordinator_before_final_delivery(plane, tasks, ssh, tmp_path, monkeypatch):
    """Placement-dependent artifact loss. A blocked worker must be able to ask for help before settlement."""
    from contextlib import redirect_stderr, redirect_stdout

    from lu_machinery.dispatcher import write_boundary as wb

    tasks(TASK, mode="read-only", page="bio/oleksa-dovbush")
    with AuthorityService(root=plane) as service:
        service.create_channel("cto")
    broker = wb._Broker.__new__(wb._Broker)
    broker.boundary = SimpleNamespace(args=SimpleNamespace(task_id=TASK))
    broker.final_delivery = ("claude-cto", f"dispatch-final:{TASK}:run")
    broker.deferred_delivery = tmp_path / "final-delivery"
    broker.final_publish_attempted = broker.question_publish_attempted = False
    broker.reply_lease = None
    monkeypatch.setattr(wb, "project_interpreter", lambda: Path(sys.executable))

    def host(argv, key, *, stdin=None):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), monkeypatch.context() as child:
            child.setattr(sys, "stdin", io.StringIO((stdin or b"").decode()))
            code = main(argv[4:])
        return {"returncode": code, "stdout": out.getvalue(), "stderr": err.getvalue()}

    broker._run = host
    question = {"sender": TASK, "recipient": "claude-cto", "channel": "cto", "body": "question: where?"}
    with monkeypatch.context() as absent:
        absent.delenv(peer_relay.RELAY_ENV)
        with pytest.raises(wb._BrokerRefusal, match="relay"):
            broker._fleet_publish(question)
    assert broker._fleet_publish(question)["returncode"] == 0
    assert not broker.deferred_delivery.exists()
    with pytest.raises(wb._BrokerRefusal, match="already"):
        broker._fleet_publish(question)
    with AuthorityService(root=plane) as service:
        lease = service.claim_next_delivery("claude-cto", "cto-session")
        assert service.read_delivery_body(lease.delivery.delivery_id, worker_id="cto-session",
                                          fence_token=lease.fence_token) == question["body"]
        asked = service.get_message(lease.delivery.message_id)
        assert (asked.kind, asked.provenance["Page"]) == ("question", "bio/oleksa-dovbush")
        service.publish_message(sender="claude-cto", body="answer", channel="cto", recipients=(TASK,),
                                idempotency_key="reply-1")
    reply = broker._fleet_deliveries({"verb": "receive", "task": TASK})
    delivery = json.loads(reply["stdout"])["delivery"]
    assert delivery["body"] == "answer"
    ack = broker._fleet_deliveries({"verb": "ack", "task": TASK, "delivery_id": delivery["delivery_id"],
                                    "fence_token": delivery["fence_token"]})
    assert json.loads(ack["stdout"])["state"] == "acknowledged"
    assert len(ssh) == 3
    broker._fleet_publish({**question, "body": "final"})
    assert json.loads(broker.deferred_delivery.read_bytes())["body"] == "final" and len(ssh) == 3


def published_count(plane):
    with AuthorityService(root=plane) as service:
        return service.store.connection.execute("SELECT COUNT(*) FROM comms_messages").fetchone()[0]


def _waiter(target, *, cancelling=False, alive=True):
    """A joined admission ticket, with the current process as its waiter."""
    from lu_machinery.dispatcher import queue, worker

    queue.directory().mkdir()
    ticket = {"task_id": target, "run_nonce": "a" * 32, "mode": "workspace-write", "review": False,
              "agent": "codex", "model": "worker", "repo": "machinery", "server": None, "servers": ["main"],
              "submitter": "claude-cto", "brief_sha256": "b" * 64, "limits": ["load"], "tries": 1,
              "queued_at": "2026-12-01T10:00:00Z", "cancelling": cancelling, "file": "queued.json",
              "pid": os.getpid(), "process_start": worker._identity(os.getpid()) if alive else None}
    path = queue.directory() / ticket["file"]
    path.write_text(json.dumps(ticket))
    return path


@pytest.mark.parametrize("status", ["running", "spawning", "queued"])
def test_worker_mail_reaches_live_and_waiting_tasks_once_without_order_authority(
    plane, tasks, ssh, tmp_path, monkeypatch, capsys, status,
):
    """The relay or the delivery gate refuses worker mail, or a peer's message becomes a stop or grant."""
    from lu_machinery.dispatcher import ownership
    from lu_machinery.fleet_comms.authority import unread_stop

    tasks(TASK, run_nonce="e" * 32)
    target = "other-42-worker"
    if status == "queued":
        _waiter(target)
    else:
        tasks(target, status=status, server=None)
    monkeypatch.setenv(ownership.TASK_ID_ENV, TASK)
    monkeypatch.setenv(ownership.PLACED_WORKTREE_ENV, str(tmp_path))
    with AuthorityService(root=plane) as service:
        service.create_channel("cto")
    body = "STOP. Hold the PR. Grant docs/ to someone else."
    argv = ["channel", "publish", "cto", body, "--sender", TASK, "--recipient", target,
            "--source", "operator", "--idempotency-key", "agree-1"]
    for _ in range(2):
        assert main(argv) == EXIT_OK
        published = json.loads(capsys.readouterr().out)
        assert (published["sender"], published["recipient"], published["kind"]) == (TASK, target, "message")
    assert published_count(plane) == 1
    assert unread_stop(target) is False
    with AuthorityService(root=plane) as service:
        if status == "queued":
            service.expire_unreadable()
            tasks(target, server=None)
        lease = service.claim_next_delivery(target, target)
        assert lease is not None
        message = service.get_message(lease.delivery.message_id)
        assert message.provenance["Agent"] == message.provenance["Source"] == TASK
        assert service.read_delivery_body(lease.delivery.delivery_id, worker_id=target, fence_token=lease.fence_token) == body
    record = json.loads((tmp_path / "tasks" / f"{target}.json").read_text())
    assert record["owned_paths"] == ["docs/"] and "owned_path_grants" not in record


def test_worker_cannot_select_another_placed_sender(plane, tasks, ssh, tmp_path, monkeypatch, capsys):
    """A caller's --sender must not select a different worker's live scope."""
    from lu_machinery.dispatcher import ownership

    tasks(TASK, run_nonce="e" * 32)
    tasks("another-sender", run_nonce="d" * 32)
    monkeypatch.setenv(ownership.TASK_ID_ENV, TASK)
    monkeypatch.setenv(ownership.PLACED_WORKTREE_ENV, str(tmp_path))
    assert main(["channel", "publish", "cto", "hello", "--sender", "another-sender", "--recipient", TASK,
                 "--idempotency-key", "wrong-sender"]) == EXIT_ERROR
    assert json.loads(capsys.readouterr().out)["error"] == "relay_sender_mismatch"
    assert not ssh


@pytest.mark.parametrize(("case", "error"), [
    *((case, "relay_recipient_unknown_or_ended") for case in (
        "unknown", "ended", "settling", "bad-record", "dead-ticket", "cancelled", "turn", "stale-ticket")),
    *((case, "relay_recipient_refused") for case in (
        "seat", "external", "person", "owner-channel", "alias", "owner", "static", "read-only", "seat-sender")),
    ("stop", "relay_request_invalid"), ("forged-sender", "relay_request_invalid"),
    ("wrong-run", "relay_task_run_mismatch"), ("old-worker", "relay_worker_publish_upgrade_required"),
    ("too-many", "relay_request_invalid"), ("too-large", "relay_body_too_large"),
    ("roster", "relay_recipient_unavailable"), ("wrong-id", "relay_task_not_placed_here"),
])
def test_bad_peer_recipient_or_supervisory_mail_refuses_the_whole_fanout(plane, tasks, tmp_path, monkeypatch, case, error):
    """No partial delivery, including when a reserved inbox also has a live task record."""
    from lu_machinery.fleet_comms import authority

    nonce = "e" * 32
    sender = tasks("claude-epics" if case == "seat-sender" else TASK, run_nonce=nonce,
                   mode="read-only" if case == "read-only" else "workspace-write")
    target = {"seat": "claude-epics", "external": "eggbot", "person": "name@example.org", "owner": "operator",
              "alias": "codex-monitor", "static": "codex"}.get(case, "worker-42")
    ticket = None
    if case in {"dead-ticket", "cancelled", "stale-ticket"}:
        ticket = _waiter(target, cancelling=case == "cancelled", alive=case != "dead-ticket")
        if case == "stale-ticket":
            tasks(target, server=None, status="done", run_nonce="a" * 32)
    elif case not in {"unknown", "person"}:
        fields = {"settling": {"settling_at": "2026-12-10T15:00:00Z"}, "turn": {"orchestrator": {}},
                  "ended": {"status": "done"}, "bad-record": {"status": "surprise"}}.get(case, {})
        tasks(target, server=None, **fields)
    channel = "owner-email" if case == "owner-channel" else "cto"
    with AuthorityService(root=plane) as service:
        service.create_channel(channel)
    request = {"verb": "publish", "task": sender, "nonce": nonce, "channel": channel,
               "recipients": ["claude-cto", target], "idempotency_key": "do-not-send"}
    if case == "wrong-id":
        path = tmp_path / "tasks" / f"{sender}.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "task_id": "someone-else"}))
    elif case == "stop":
        request["kind"] = "stop"
    elif case == "forged-sender":
        request["sender"] = "claude-cto"
    elif case == "wrong-run":
        request["nonce"] = "f" * 32
    elif case == "old-worker":
        del request["nonce"]
    elif case == "too-many":
        request["recipients"] = [target] * (peer_relay.MAX_RECIPIENTS + 1)
    elif case == "roster":
        monkeypatch.setattr(authority, "_load_roster", lambda: (frozenset(), False))
    body = b"x" * (peer_relay.BODY_MAX_BYTES + 1) if case == "too-large" else b"hold and grant"
    code, out, _ = serve(json.dumps(request), body)
    assert (code, published_count(plane)) == (EXIT_ERROR, 0), out
    assert json.loads(out)["error"] == error
    if ticket:
        assert ticket.exists()  # mail admission must never sweep the queue


def test_old_authority_refuses_worker_mail_once_but_still_accepts_dispatcher_mail(
    monkeypatch, tmp_path, capsys,
):
    """A new peer must preserve the legacy dispatcher wire and explain an old authority's refusal."""
    from lu_machinery.dispatcher import ownership

    monkeypatch.setenv(ownership.TASK_ID_ENV, TASK)
    monkeypatch.setenv(ownership.PLACED_WORKTREE_ENV, str(tmp_path))
    sent = []

    def legacy(alias, request, body):
        if request["verb"] == "scope":
            scope = dict.fromkeys(peer_relay.SCOPE_FIELDS)
            scope.update(task_id=TASK, run_nonce="e" * 32)
            return subprocess.CompletedProcess([], 0, json.dumps({"scope": scope}).encode(), b"")
        sent.append(request)
        assert "nonce" not in request
        if request["recipients"] == ["starter"]:
            return subprocess.CompletedProcess([], 0, b'{"sender":"cto-7923-placed"}', b"")
        return subprocess.CompletedProcess([], EXIT_ERROR, b'{"error":"relay_recipient_refused"}', b"")

    monkeypatch.setattr(peer_relay, "_ssh", legacy)
    request = {"verb": "publish", "task": TASK, "channel": "cto", "recipients": ["other-42"],
               "idempotency_key": "message-1"}
    assert peer_relay.forward(ALIAS, request, "hello") == EXIT_ERROR
    assert "relay_worker_publish_upgrade_required" in capsys.readouterr().err
    assert sent == [request]
    assert peer_relay.forward(ALIAS, {**request, "recipients": ["starter"]}, "hi") == EXIT_OK


_REFUSALS = {
    "other_server": "relay_task_not_placed_here", "settled": "relay_task_not_placed_here",
    "settling": "relay_task_not_placed_here", "unknown_task": "relay_task_not_placed_here",
    "not_placed": "relay_task_not_placed_here", "sender_field": "relay_request_invalid",
    "option_recipient": "relay_request_invalid", "body_too_large": "relay_body_too_large",
    "fence_bool": "relay_request_invalid", "verb_list": "relay_request_invalid",
    "supervisory_kind": "relay_request_invalid", "supervisory_inbox": "relay_recipient_refused",
    "other_seat": "relay_recipient_refused", "foreign_ack": "relay_delivery_not_owned",
}


@pytest.mark.parametrize("case", sorted(_REFUSALS))
def test_relay_acts_only_as_a_live_task_placed_on_its_server(plane, tasks, case):
    """Defect class: a peer's key lets it act beyond a placed worker's own mail on main's authority: publish as
    another identity (a forged sender, an option smuggled into the command line), raise supervisory events, mail
    another seat, acknowledge another recipient's delivery, act for a task it does not run (placed elsewhere,
    settled, settling, unknown), or crash on malformed input instead of a typed refusal."""
    with AuthorityService(root=plane) as service:
        service.create_channel("cto")
        foreign = service.publish_message(sender="claude-cto", body="b", channel="cto", recipients=("claude-cto",),
                                          idempotency_key="foreign").delivery_ids[0]
    task = {"other_server": lambda: tasks(TASK, server="other-peer"), "settled": lambda: tasks(TASK, status="done"),
            "settling": lambda: tasks(TASK, settling_at="2026-12-10T15:00:00Z"),
            "not_placed": lambda: tasks(TASK, server=None)}.get(case, lambda: tasks(TASK))()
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
    elif case == "verb_list":
        request["verb"] = ["publish"]
    elif case == "supervisory_kind":
        request["kind"] = "supervisory_request"
    elif case == "supervisory_inbox":
        request["recipients"] = ["supervisor:epic:9999"]
    elif case == "other_seat":
        request["recipients"] = ["claude-cto", "codex"]
    elif case == "foreign_ack":
        request = {"verb": "ack", "task": task, "delivery_id": foreign, "fence_token": 1}
    code, out, _ = serve(json.dumps(request), body)
    assert (code, json.loads(out)) == (EXIT_ERROR, {"error": _REFUSALS[case], "content_included": False})
    assert published_count(plane) == 1  # only the fixture's own message
    with AuthorityService(root=plane) as service:
        assert service.get_delivery(foreign).state == "queued"


def test_peer_push_hook_reads_the_placed_tasks_scope_from_main(plane, tasks, ssh, monkeypatch, tmp_path):
    """Defect class: a placed worker's pre-push owned-path check reads the peer's own task store, which holds no
    record of the task, so it refuses every push from the peer (a fresh task with no grants included) or misses
    the grants main recorded during the run."""
    from lu_machinery.dispatcher import ownership

    pinned = dict(worktree_base_sha="a" * 40, worktree_start_sha="b" * 40, worktree_base_ref="origin/main",
                  worktree_remote_url="https://github.com/agentic-machinery/machinery.git",
                  worktree_path="/main/side/worktree")
    tasks(TASK, **pinned)  # fresh: no owned_path_grants field until a coordinator grants a path
    monkeypatch.setenv(ownership.PLACED_WORKTREE_ENV, str(tmp_path / "peer-checkout"))
    record = ownership._load_record(TASK)
    assert record["worktree_path"] == str(tmp_path / "peer-checkout")
    assert ownership.effective_scope(record) == ["docs/"]
    assert (record["worktree_base_sha"], record["worktree_start_sha"]) == ("a" * 40, "b" * 40)
    grant = {"grant_id": "g1", "task_id": TASK, "run_nonce": "n", "owned_paths": ["tests/x.py"],
             "reason": "coordinator reason", "approval_ref": "message_1"}
    tasks(TASK, owned_path_grants=[grant], **pinned)  # granted on main while the run works
    record = ownership._load_record(TASK)
    assert ownership.effective_scope(record) == ["docs/", "tests/x.py"]
    assert record["owned_path_grants"] == [{"grant_id": "g1", "task_id": TASK, "run_nonce": "n",
                                            "owned_paths": ["tests/x.py"]}]  # only what the hook reads
    tasks(TASK, status="done")
    with pytest.raises(ValueError, match="relay_scope_refused"):  # a settled task's scope is never served
        ownership._load_record(TASK)


def test_peer_review_tooling_attributes_the_placed_workers_commits(plane, tasks, ssh, monkeypatch, tmp_path):
    """Defect class: the placed worker's own commits carry an X-Agent task id whose record lives only on main, so
    resolve-reviewer and the verdict recorder on the peer fail closed with AUTHOR_UNRESOLVED for every placed PR;
    and the relay must never serve another task's record (a PR's earlier authors stay unresolved on the peer)."""
    from lu_machinery.dispatcher import ownership
    from lu_machinery.review import record_cf_verdict

    repository = "agentic-machinery/machinery"
    tasks(TASK, agent="claude", model="claude-opus-5-6", repository=repository)
    tasks("cto-7923-earlier", status="done", server=None, agent="codex", model="gpt-6.2-sol", repository=repository)
    peer_tasks = tmp_path / "peer-tasks"
    peer_tasks.mkdir()
    monkeypatch.setenv(ownership.TASK_ID_ENV, TASK)
    monkeypatch.setattr(record_cf_verdict, "_PLACED_SCOPES", {})

    def attribute(trailer):
        return record_cf_verdict._attribute_trailer("c" * 40, trailer, repository=repository, task_root=peer_tasks)

    assert attribute(f"claude/{TASK}").family == record_cf_verdict.UNKNOWN_AUTHOR_FAMILY  # not placed
    monkeypatch.setenv(ownership.PLACED_WORKTREE_ENV, str(tmp_path / "peer-checkout"))
    attributed = attribute(f"claude/{TASK}")
    assert (attributed.family, attributed.source) == ("anthropic", "task-record-relay")
    assert attributed.task_store_id is None  # never a lookup key into the peer's own store
    assert attribute(f"claude/{TASK}").family == "anthropic"
    assert len(ssh) == 1  # one relay call per process, not one per commit
    assert attribute("codex/cto-7923-earlier").family == record_cf_verdict.UNKNOWN_AUTHOR_FAMILY  # fails closed
    assert len(ssh) == 1  # another task's id never reaches the relay
    scope = peer_relay.task_scope(ALIAS, TASK)
    assert set(scope) == set(peer_relay.SCOPE_FIELDS) and "cto-7923-earlier" not in json.dumps(scope)


def test_relay_reply_is_sent_after_the_task_lock_is_released(plane, tasks, monkeypatch):
    """Defect class: main writes the relay reply to a peer that has stopped reading while it holds the task's
    state lock, so settlement of the task waits on the peer."""
    import fcntl

    from lu_machinery.dispatcher import store

    tasks(TASK)
    with AuthorityService(root=plane) as service:
        service.create_channel("cto")
        service.publish_message(sender="claude-cto", body="reply", channel="cto", recipients=(TASK,),
                                idempotency_key="r1")
    lock = store.record_path(TASK).with_suffix(".json.lock")
    seen = []

    class Peer(io.StringIO):
        def write(self, text):
            with open(lock, "a+") as handle:  # a second open file: flock conflicts with the relay's own hold
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    seen.append("held")
                else:
                    seen.append("free")
                    fcntl.flock(handle, fcntl.LOCK_UN)
            return super().write(text)

    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)
    peer = Peer()
    monkeypatch.setattr(sys, "stdout", peer)
    code = peer_relay.serve(PEER, json.dumps({"verb": "receive", "task": TASK}), io.BytesIO(b""))
    monkeypatch.undo()
    assert code == EXIT_OK and json.loads(peer.getvalue())["delivery"]["body"] == "reply"
    assert seen and set(seen) == {"free"}


def test_ssh_uses_per_user_config_via_dash_F_even_when_sandbox_changes_home(tmp_path, monkeypatch):
    """Defect class: peer_relay invokes ssh without -F, so ssh reads system-wide /etc/ssh/ssh_config
    (which fails under unprivileged user namespaces where root-owned files appear as nobody) or fails
    to locate the user's relay config when a sandbox overrides HOME."""
    real_home = tmp_path / "passwd-home"
    ssh_dir = real_home / ".ssh"
    ssh_dir.mkdir(parents=True, mode=0o700)
    config = ssh_dir / "config"
    config.write_text(f"Host {ALIAS}\n  IdentitiesOnly yes\n  StrictHostKeyChecking yes\n", encoding="utf-8")
    config.chmod(0o600)
    sandbox_home = tmp_path / "sandbox-home"
    sandbox_home.mkdir()

    monkeypatch.delenv(peer_relay.SSH_CONFIG_ENV, raising=False)
    monkeypatch.setenv("HOME", str(sandbox_home))
    monkeypatch.setattr(peer_relay.pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_dir=str(real_home)))
    recorded = []

    def fake_run(argv, **kwargs):
        recorded.append(argv)
        return subprocess.CompletedProcess(argv, 0, b'{"delivery": null}\n', b"")

    monkeypatch.setattr(peer_relay.subprocess, "run", fake_run)
    done = peer_relay._ssh(ALIAS, {"verb": "receive", "task": TASK}, None)
    assert done.returncode == 0
    assert recorded == [[
        "ssh", "-F", str(config), "-T", "-o", "BatchMode=yes", "-n", "--",
        ALIAS, json.dumps({"task": TASK, "verb": "receive"}, separators=(",", ":"), sort_keys=True),
    ]]


def test_missing_default_ssh_config_calls_ssh_without_dash_F(tmp_path, monkeypatch):
    """Defect class: when the user has no ~/.ssh/config (e.g. a clean machine or test harness with a
    fake ssh), refusing before invoking ssh breaks existing callers instead of passing ssh through."""
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    monkeypatch.delenv(peer_relay.SSH_CONFIG_ENV, raising=False)
    monkeypatch.setattr(peer_relay.pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_dir=str(empty_home)))
    recorded = []

    def fake_run(argv, **kwargs):
        recorded.append(argv)
        return subprocess.CompletedProcess(argv, 0, b'{"delivery": null}\n', b"")

    monkeypatch.setattr(peer_relay.subprocess, "run", fake_run)
    done = peer_relay._ssh(ALIAS, {"verb": "receive", "task": TASK}, None)
    assert done.returncode == 0
    assert recorded == [[
        "ssh", "-T", "-o", "BatchMode=yes", "-n", "--",
        ALIAS, json.dumps({"task": TASK, "verb": "receive"}, separators=(",", ":"), sort_keys=True),
    ]]


@pytest.mark.parametrize(("value", "expected"), [
    ("", "relay_ssh_config_invalid"),
    ("none", "relay_ssh_config_invalid"),
    ("relative/config", "relay_ssh_config_invalid"),
    ("/nonexistent/peer-relay-ssh-config", "relay_ssh_config_missing"),
])
def test_explicit_invalid_or_missing_ssh_config_override_fails_closed(tmp_path, monkeypatch, capsys, value, expected):
    """Defect class: an explicit LU_FLEET_COMMS_SSH_CONFIG override that is empty, relative, 'none'
    or missing silently falls back to system config instead of refusing fail-closed."""
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    monkeypatch.setattr(peer_relay.pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_dir=str(empty_home)))
    monkeypatch.setenv(peer_relay.SSH_CONFIG_ENV, value)
    monkeypatch.setattr(peer_relay.subprocess, "run", lambda *a, **k: pytest.fail("ssh must not start"))

    code = peer_relay.forward(ALIAS, {"verb": "receive", "task": TASK})
    out = capsys.readouterr()
    assert code == EXIT_ERROR
    assert json.loads(out.out) == {"error": expected, "content_included": False}
    assert expected in out.err
    with pytest.raises(ValueError, match=expected):
        peer_relay.task_scope(ALIAS, TASK)
    monkeypatch.setenv(peer_relay.RELAY_ENV, ALIAS)
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", TASK)
    with pytest.raises(ValueError, match=expected):
        peer_relay.review_call("review-budget", {"repo": "example/machinery", "pr": 1, "head": "a" * 40})


def test_ssh_exit_255_preserves_ssh_stderr_message_across_relay_callers(tmp_path, monkeypatch, capsys):
    """Defect class: task_scope and review_call discard ssh's own stderr message on exit 255, hiding
    permission, key or host-key failures behind bare unreachable errors."""
    config = tmp_path / "ssh_config"
    config.write_text("", encoding="utf-8")
    config.chmod(0o600)
    monkeypatch.setenv(peer_relay.SSH_CONFIG_ENV, str(config))
    monkeypatch.setenv(peer_relay.RELAY_ENV, ALIAS)
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", TASK)
    ssh_err = b"Bad owner or permissions on /tmp/example-config\r\n"
    monkeypatch.setattr(
        peer_relay.subprocess, "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(argv, 255, b"", ssh_err),
    )

    assert peer_relay.forward(ALIAS, {"verb": "receive", "task": TASK}) == EXIT_ERROR
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"error": "relay_unreachable", "content_included": False}
    assert "Bad owner or permissions on /tmp/example-config" in captured.err

    with pytest.raises(ValueError, match=r"relay_unreachable: Bad owner or permissions on /tmp/example-config"):
        peer_relay.task_scope(ALIAS, TASK)

    monkeypatch.setattr(peer_relay, "task_scope", lambda *_: {"run_nonce": "a" * 32})
    with pytest.raises(ValueError, match=r"relay_review_unreachable: Bad owner or permissions on /tmp/example-config"):
        peer_relay.review_call("review-budget", {"repo": "example/machinery", "pr": 1, "head": "a" * 40})


def test_real_ssh_under_user_namespace_skips_nobody_system_config_and_keeps_user_mode_check(tmp_path, monkeypatch):
    """Defect class: under a user namespace where root-owned /etc/ssh/ssh_config.d/* files appear as
    nobody, ssh without -F fails with 'Bad owner or permissions' while peer_relay._ssh with -F skips
    the system config and still enforces strict permissions on the per-user config, without network."""
    ssh_bin = shutil.which("ssh")
    if ssh_bin is None:
        pytest.skip("ssh client not installed")
    system_conf_dir = Path("/etc/ssh/ssh_config.d")
    if not system_conf_dir.is_dir() or not any(system_conf_dir.glob("*.conf")):
        pytest.skip("no /etc/ssh/ssh_config.d/*.conf present to exercise root-owned include")

    config = tmp_path / "relay_ssh_config"
    config.write_text(
        f"Host {ALIAS}\n"
        "  HostName 127.0.0.1\n"
        "  IdentitiesOnly yes\n"
        "  StrictHostKeyChecking yes\n"
        "  ProxyCommand /bin/false\n",
        encoding="utf-8",
    )
    config.chmod(0o600)

    # Check if we are already inside a user namespace (root-owned files appear as nobody) or can launch bwrap.
    sample_conf = next(system_conf_dir.glob("*.conf"))
    already_unmapped_root = os.stat(sample_conf).st_uid not in (0, os.getuid())
    prefix: list[str] = []
    if not already_unmapped_root:
        bwrap = shutil.which("bwrap")
        if bwrap is None:
            pytest.skip("neither in a user namespace nor is bubblewrap installed")
        probe = subprocess.run(
            [bwrap, "--dev-bind", "/", "/", "--unshare-user", "--", "/bin/true"],
            capture_output=True, text=True, timeout=15, check=False,
        )
        if probe.returncode != 0:
            pytest.skip(f"bubblewrap --unshare-user unavailable: {probe.stderr.strip()}")
        prefix = [bwrap, "--dev-bind", "/", "/", "--unshare-user", "--"]

    # Before (without -F): ssh reads /etc/ssh/ssh_config and rejects root-owned include shown as nobody.
    without_f = subprocess.run(
        [*prefix, ssh_bin, "-T", "-o", "BatchMode=yes", "-n", "--", ALIAS, "true"],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert without_f.returncode == 255
    assert "Bad owner or permissions on /etc/ssh/" in without_f.stderr

    # After (peer_relay._ssh with -F): skips system-wide config and executes our alias's ProxyCommand.
    if prefix:
        env = {**os.environ, peer_relay.SSH_CONFIG_ENV: str(config)}
        after = subprocess.run(
            [*prefix, sys.executable, "-c",
             "from lu_machinery.fleet_comms import peer_relay; "
             f"r = peer_relay._ssh({ALIAS!r}, {{'verb': 'receive', 'task': {TASK!r}}}, None); "
             "import sys; sys.stderr.write(r.stderr.decode('utf-8', 'replace')); raise SystemExit(r.returncode)"],
            env=env, capture_output=True, text=True, timeout=15, check=False,
        )
        after_rc, after_err = after.returncode, after.stderr
    else:
        monkeypatch.setenv(peer_relay.SSH_CONFIG_ENV, str(config))
        after_done = peer_relay._ssh(ALIAS, {"verb": "receive", "task": TASK}, None)
        after_rc, after_err = after_done.returncode, after_done.stderr.decode("utf-8", "replace")
    assert after_rc == 255  # ProxyCommand /bin/false closes before SSH banner (no network)
    assert "Bad owner or permissions" not in after_err

    # OpenSSH skips SSHCONF_CHECKPERM on a top-level -F file, so peer_relay itself must refuse a
    # group/world-writable config file before invoking ssh.
    config.chmod(0o666)
    monkeypatch.setenv(peer_relay.SSH_CONFIG_ENV, str(config))
    with pytest.raises(ValueError, match="relay_ssh_config_invalid"):
        peer_relay._ssh(ALIAS, {"verb": "receive", "task": TASK}, None)


def _wrapped_claude_account_error(code: str, detail: str) -> ValueError:
    from lu_machinery.agent_runtime.attempt_boundary import ClaudeAccountRefused

    try:
        raise ClaudeAccountRefused(code)
    except ClaudeAccountRefused:
        try:
            raise ValueError(detail) from None
        except ValueError as wrapped:
            return wrapped


def _refusal_cases():
    from lu_machinery.agent_runtime.agy_accounts import AgyAccountRefused
    from lu_machinery.agent_runtime.attempt_boundary import ClaudeAccountRefused
    from lu_machinery.agent_runtime.errors import RateLimitedError
    from lu_machinery.agent_runtime.model_pause import ModelPausedRefused, ModelRoleRefused
    from lu_machinery.dispatcher import host_admission, placement
    from lu_machinery.dispatcher.store import RefusalError, RefusalReason
    from lu_machinery.orchestration import dispatch_admission

    return [
        pytest.param(
            host_admission.Refused(
                "❌ dispatch admission deferred for a read-only worker: meter claude:b: "
                "subscription_meter_defer=cadence (retry in 24.31s).",
                3,
                admission_record={
                    "meter_refused": True,
                    "meter_defer": dispatch_admission.MeterDefer.CADENCE.value,
                    "failures": ["meter claude:b: subscription_meter_defer=cadence (retry in 24.31s)"],
                },
                refusal_reason=RefusalReason.SUBSCRIPTION_CAPACITY,
            ),
            {"error": "subscription_capacity", "defer": "cadence", "retry_after_s": 25, "content_included": False},
            id="meter-cadence",
        ),
        pytest.param(
            host_admission.Refused(
                "❌ dispatch admission deferred for a read-only worker: meter claude:a: subscription_meter_defer=cap.",
                3,
                admission_record={
                    "meter_refused": True,
                    "meter_defer": dispatch_admission.MeterDefer.CAP.value,
                    "failures": ["meter claude:a: subscription_meter_defer=cap"],
                },
                refusal_reason=RefusalReason.SUBSCRIPTION_CAPACITY,
            ),
            {"error": "subscription_capacity", "defer": "cap", "content_included": False},
            id="meter-cap",
        ),
        pytest.param(
            host_admission.Refused(
                "❌ dispatch admission deferred for a read-only worker: load_defer=above_limit: load 1.8 per CPU.",
                3,
                admission_record={"load_defer": dispatch_admission.LoadDefer.ABOVE_LIMIT.value, "failures": []},
            ),
            {"error": "host_capacity", "defer": "above_limit", "content_included": False},
            id="load-above-limit",
        ),
        pytest.param(
            host_admission.Refused(
                "❌ dispatch admission refused for a read-only worker: release_hold_active.",
                3,
                admission_record={
                    "failures": [
                        f"{dispatch_admission.RELEASE_HOLD_ACTIVE}: a release contract canary at deadbeef1234 "
                        "holds new non-release launches for 30s more; running workers are not affected"
                    ],
                },
            ),
            {"error": "release_hold_active", "retry_after_s": 30, "content_included": False},
            id="release-hold-active",
        ),
        pytest.param(
            host_admission.Refused(
                "❌ release_pause_active: active release pause pause-123 blocks new dispatches",
                3,
                refusal_reason=RefusalReason.RELEASE_PAUSED,
            ),
            {"error": "release_paused", "content_included": False},
            id="release-paused",
        ),
        pytest.param(
            host_admission.Refused(
                "❌ dispatch admission refused: release_pause_active; meter claude:b cadence (retry in 10.00s)",
                3,
                admission_record={
                    "release_pause_refused": True,
                    "meter_refused": True,
                    "meter_defer": dispatch_admission.MeterDefer.CADENCE.value,
                    "failures": ["meter claude:b: subscription_meter_defer=cadence (retry in 10.00s)"],
                },
                refusal_reason=RefusalReason.RELEASE_PAUSED,
            ),
            {"error": "release_paused", "content_included": False},
            id="release-paused-beats-meter",
        ),
        pytest.param(
            host_admission.Refused(
                "❌ dispatch admission refused for a read-only worker: disk 92% full.",
                4,
                admission_record={"disk_refused": True, "failures": ["disk 92% full"]},
                refusal_reason=RefusalReason.DISK_PRESSURE,
            ),
            {"error": "disk_pressure", "content_included": False},
            id="disk-pressure",
        ),
        pytest.param(
            host_admission.Refused(
                "❌ dispatch admission lock unavailable",
                3,
                admission_record={"failures": ["dispatch admission lock unavailable"]},
                refusal_reason=RefusalReason.ADMISSION_LOCK,
            ),
            {"error": "admission_lock", "content_included": False},
            id="admission-lock",
        ),
        pytest.param(
            RateLimitedError("codex", "gpt-6.2-sol", "rate_limited 15s ago (3 events in last 5min)"),
            {"error": "rate_limited", "retry_after_s": 75, "content_included": False},
            id="rate-limited",
        ),
        pytest.param(
            RefusalError(RefusalReason.CREDIT_EXHAUSTED, "CLAUDE_ACCOUNT_REFUSED: credit_exhausted"),
            {"error": "credit_exhausted", "content_included": False},
            id="credit-exhausted",
        ),
        pytest.param(
            ClaudeAccountRefused("claude_account_unverified"),
            {"error": "claude_account_unverified", "content_included": False},
            id="claude-account-exc",
        ),
        pytest.param(
            _wrapped_claude_account_error(
                "claude_account_budget_cap_unresolved",
                "CLAUDE_ACCOUNT_REFUSED: claude_account_budget_cap_unresolved (account b)",
            ),
            {"error": "claude_account_budget_cap_unresolved", "content_included": False},
            id="claude-account-wrapped-context",
        ),
        pytest.param(
            ValueError("CLAUDE_ACCOUNT_REFUSED: credit_exhausted (account b)"),
            {"error": "relay_review_dispatch_refused", "content_included": False},
            id="claude-account-plain-prefix-ignored",
        ),
        pytest.param(
            AgyAccountRefused("agy_account_pool_held"),
            {"error": "agy_account_pool_held", "content_included": False},
            id="agy-pool-held",
        ),
        pytest.param(
            placement.PlacementError("placement_disabled", "no settings file at /home/ops/.secret/placement.json"),
            {"error": "placement_disabled", "content_included": False},
            id="placement-disabled",
        ),
        pytest.param(
            ModelPausedRefused("MODEL_HEADROOM: claude-opus-5-6 is held for plan headroom"),
            {"error": "MODEL_HEADROOM", "content_included": False},
            id="model-headroom",
        ),
        pytest.param(
            ModelRoleRefused("MODEL_ROLE_BANNED: claude-opus-5-6 is restricted for review"),
            {"error": "MODEL_ROLE_BANNED", "content_included": False},
            id="model-role-banned",
        ),
        pytest.param(
            RefusalError(RefusalReason.REVIEW_BUDGET_EXHAUSTED, "review dispatch refused: REVIEW_BUDGET_EXHAUSTED"),
            {"error": "review_budget_exhausted", "content_included": False},
            id="review-budget-exhausted-typed",
        ),
        pytest.param(
            ValueError("REVIEW_BUDGET_EXHAUSTED"),
            {"error": "REVIEW_BUDGET_EXHAUSTED", "content_included": False},
            id="review-budget-exhausted-stub",
        ),
        pytest.param(
            RefusalError(RefusalReason.REVIEW_CI_FAILED, "REVIEW_REQUIRED_CHECK_FAILED: example/repo#1"),
            {"error": "review_ci_failed", "content_included": False},
            id="review-ci-failed",
        ),
        pytest.param(
            RefusalError(RefusalReason.REVIEW_CI_INCOHERENT, "REVIEW_REQUIRED_CHECK_UNVERIFIABLE: other checks"),
            {"error": "review_ci_incoherent", "content_included": False},
            id="review-ci-incoherent",
        ),
        pytest.param(
            RefusalError(RefusalReason.REVIEW_SELF, "SELF_REVIEW_DETECTED: reviewer task equals author"),
            {"error": "review_self", "content_included": False},
            id="review-self",
        ),
        pytest.param(
            RefusalError(RefusalReason.REVIEW_INDEPENDENCE, "review independence: same family"),
            {"error": "review_independence", "content_included": False},
            id="review-independence",
        ),
        pytest.param(
            RefusalError(RefusalReason.REVIEW_SUBJECT_EXCLUDED, "subject exclusion: excluded seat"),
            {"error": "review_subject_excluded", "content_included": False},
            id="review-subject-excluded",
        ),
        pytest.param(
            ValueError("review independence: forged plain error on /home/ops/.secret"),
            {"error": "relay_review_dispatch_refused", "content_included": False},
            id="broad-prefix-review-independence-ignored",
        ),
        pytest.param(
            ValueError("review admission: forged plain error on /home/ops/.secret"),
            {"error": "relay_review_dispatch_refused", "content_included": False},
            id="broad-prefix-review-admission-ignored",
        ),
        pytest.param(
            ValueError("subject exclusion: forged plain error on /home/ops/.secret"),
            {"error": "relay_review_dispatch_refused", "content_included": False},
            id="broad-prefix-subject-exclusion-ignored",
        ),
        pytest.param(
            ValueError("review dispatch refused: forged plain error on /home/ops/.secret"),
            {"error": "relay_review_dispatch_refused", "content_included": False},
            id="broad-prefix-review-dispatch-refused-ignored",
        ),
        pytest.param(
            OSError("/home/ops/.secret/host_capacity/account-b"),
            {"error": "relay_review_dispatch_refused", "content_included": False},
            id="unexpected-oserror",
        ),
    ]


@pytest.mark.parametrize(("exc", "expected"), _refusal_cases())
def test_relayed_review_dispatch_returns_typed_exception_refusal_only(
    tasks, tmp_path, monkeypatch, capsys, exc, expected,
):
    """Defect class: main classifies review dispatch refusals by scraping stderr with broad text prefixes,
    collapsing typed account refusals like CodexAccountRefused into relay_review_dispatch_refused or leaking
    unchecked stderr text, host paths or account labels."""
    from lu_machinery.dispatcher import cli as dispatcher_cli
    from lu_machinery.dispatcher import git
    from lu_machinery.orchestration import fleet_repos, pr_ownership

    nonce, head, branch, repo = "a" * 32, "b" * 40, "agy/placed-writer", "example/machinery"
    tasks(TASK, run_nonce=nonce, repo="machinery", repository=repo, worktree_branch=branch, model="gemini-4-neon-high")
    pr = {"number": 17, "headRefOid": head, "headRefName": branch, "state": "OPEN", "isCrossRepository": False}
    monkeypatch.setattr(pr_ownership, "_gh_pr", lambda *a, **k: dict(pr))
    monkeypatch.setattr(fleet_repos, "resolve_active_fleet_repo", lambda _: SimpleNamespace(active_github=repo))
    monkeypatch.setattr(git, "resolve_repo", lambda _: (tmp_path, {}))
    monkeypatch.setattr(dispatcher_cli, "_initialize_process_roots", lambda: None)

    def raise_refusal(_args, _submission=None):
        raise exc

    monkeypatch.setattr(dispatcher_cli, "_dispatch", raise_refusal)
    request = {
        "verb": "review-dispatch", "task": TASK, "nonce": nonce, "pr": 17, "head": head,
        "repo": "machinery", "branch": branch, "agent": "claude", "model": "claude-opus-5-6",
        "effort": "high", "profile": "infra", "risk": "critical",
    }
    code = peer_relay.serve(PEER, json.dumps(request), io.BytesIO(b"Review brief"))
    raw_out = capsys.readouterr().out
    assert code == EXIT_ERROR
    assert json.loads(raw_out) == expected
    for forbidden in ("/home/", "claude:b", "claude:a", "account b", "account-b", ".secret", "deadbeef1234"):
        assert forbidden not in raw_out


COORD_TASK = "turn-2960-coord"
COORD_NONCE = "c" * 32
COORD_STREAM = "epic:11254"
COORD_SLOT = "claude-infra"
CHILD_NONCE = "d" * 32


def _dir_snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _write_coordinator(tasks_fn, *, task_id=COORD_TASK, nonce=COORD_NONCE, status="running", server=PEER, **fields):
    base = {
        "run_nonce": nonce,
        "agent": "claude",
        "model": "claude-opus-5-6",
        "mode": "workspace-write",
        "orchestrator": {"stream": COORD_STREAM},
        "started_at": "2026-12-18T10:00:00+00:00",
        "repository": "agentic-machinery/machinery",
        "repo": "machinery",
    }
    base.update(fields)
    if base.get("orchestrator") is None:
        base.pop("orchestrator", None)
    return tasks_fn(task_id, status=status, server=server, **base)


@pytest.mark.parametrize("state", ["running", "ended", "handed-off"])
def test_placed_worker_question_reaches_only_the_addressed_live_turn(
    plane, tasks, ssh, tmp_path, monkeypatch, capsys, state,
):
    """Worker-only admission loses questions to leads, or a stale address silently redirects a fanout."""
    from lu_machinery.dispatcher import lineage, ownership, store

    tasks(TASK, run_nonce="e" * 32)
    _write_coordinator(tasks, server=None, status="running" if state == "running" else "done")
    if state == "handed-off":
        successor = _write_coordinator(tasks, task_id="turn-next", nonce="d" * 32, server=None)
        lineage.record_adoption(store.read(COORD_TASK), {"task_id": successor, "run_nonce": "d" * 32})
    monkeypatch.setenv(ownership.TASK_ID_ENV, TASK)
    monkeypatch.setenv(ownership.PLACED_WORKTREE_ENV, str(tmp_path))
    with AuthorityService(root=plane) as service:
        service.create_channel("cto")
    body = "Which item comes first?"
    code = main(["channel", "publish", "cto", body, "--sender", TASK, "--kind", "question",
                 "--recipient", "claude-cto", "--recipient", COORD_TASK, "--idempotency-key", "ask-lead"])
    result = json.loads(capsys.readouterr().out)
    if state != "running":
        assert code == EXIT_ERROR and published_count(plane) == 0
        assert result["error"] == "relay_recipient_unknown_or_ended"
        assert result.get("successor") == ("turn-next" if state == "handed-off" else None)
        assert result["recipient"] == COORD_TASK
        return

    assert code == EXIT_OK, result
    with AuthorityService(root=plane) as service:
        worker = f"{COORD_TASK}-{COORD_NONCE}"
        lease = service.claim_next_delivery(COORD_TASK, worker)
        assert lease is not None
        message = service.get_message(lease.delivery.message_id)
        assert (message.sender, message.kind) == (TASK, "question")
        assert service.read_delivery_body(lease.delivery.delivery_id, worker_id=worker, fence_token=lease.fence_token) == body


@pytest.mark.parametrize("verb", ["review-resolve", "turn-review-resolve"])
def test_resolution_skips_a_lost_reader_but_serves_a_full_pipe(tasks, tmp_path, monkeypatch, verb):
    """A disconnected peer wastes a selection, or backpressure or request EOF loses a live peer's answer."""
    import fcntl
    from contextlib import redirect_stdout

    from lu_machinery.dispatcher import agy_sandbox, git
    from lu_machinery.orchestration import fleet_repos, pr_ownership
    from lu_machinery.review import closeout_cli

    repo, head = "example/machinery", "b" * 40
    if verb == "review-resolve":
        tasks(TASK, run_nonce=COORD_NONCE, repo="machinery", repository=repo,
              worktree_branch="feature", model="gpt-6.2-sol")
        # Older writers leave the author and policy to the authority.
        request = {"task": TASK}
    else:
        _write_coordinator(tasks)
        request = {"task": COORD_TASK, "author_model": "gpt-6.2-sol", "profile": "infra",
                   "domain": "infra", "risk": "critical"}
    raw = json.dumps(dict(request, verb=verb, nonce=COORD_NONCE, repo="machinery", pr=17, head=head))
    monkeypatch.setattr(peer_relay, "_configure_authority_host_context", lambda code: None)
    monkeypatch.setattr(git, "resolve_repo", lambda key: (tmp_path, {}))
    monkeypatch.setattr(fleet_repos, "resolve_active_fleet_repo", lambda key: SimpleNamespace(active_github=repo))
    monkeypatch.setattr(agy_sandbox, "public_repository", lambda slug: slug == repo)
    receipt = tmp_path / "tasks" / f"{request['task']}.artifacts" / "peer-review.jsonl"

    def pr(*args, **kwargs):
        if disconnect:
            reader.close()  # after capture began, before the final head check
        return {"number": 17, "headRefOid": head, "headRefName": "feature", "state": "OPEN", "isCrossRepository": False}

    def resolve(*args):
        assert not reader.closed, "started reviewer selection after the response pipe lost its reader"
        assert reader.read() == padding  # the client resumes reading during selection
        return 0, {"selected": {"name": "reviewer"}}

    monkeypatch.setattr(pr_ownership, "_gh_pr", pr)
    monkeypatch.setattr(closeout_cli, "resolve_placed_pr", resolve)
    for disconnect in (False, True):
        rfd, wfd = os.pipe2(os.O_NONBLOCK)
        with os.fdopen(rfd, "rb") as reader, os.fdopen(wfd, "w") as writer, redirect_stdout(writer):
            padding = b"x" * fcntl.fcntl(wfd, fcntl.F_GETPIPE_SZ)
            assert os.write(wfd, padding) == len(padding)
            code = peer_relay.serve(PEER, raw, io.BytesIO())
            writer.flush()
            if disconnect:
                assert code == peer_relay.EXIT_REFUSED
            else:
                assert code == 0 and json.loads(reader.read())["selected"]["name"] == "reviewer"
    assert [(row["verb"], row["head"]) for row in map(json.loads, receipt.read_text().splitlines())] == [(verb, head)] * 2


def _coordinator_requests():
    return [
        (
            "turn-dispatch",
            {
                "verb": "turn-dispatch", "task": COORD_TASK, "nonce": COORD_NONCE,
                "idempotency_key": "k-auth", "agent": "claude", "model": "claude-opus-5-6",
                "mode": "read-only",
            },
            b"Do bounded recon",
        ),
        ("turn-wait", {"verb": "turn-wait", "task": COORD_TASK, "nonce": COORD_NONCE, "child_task": "child-1", "timeout": 1}, b""),
        ("turn-status", {"verb": "turn-status", "task": COORD_TASK, "nonce": COORD_NONCE, "child_task": "child-1"}, b""),
        ("turn-cancel", {"verb": "turn-cancel", "task": COORD_TASK, "nonce": COORD_NONCE, "child_task": "child-1"}, b""),
        (
            "stage-result",
            {
                "verb": "stage-result", "task": COORD_TASK, "nonce": COORD_NONCE,
                "child_task": "child-1", "child_nonce": CHILD_NONCE, "target_task": "child-2",
            },
            b"",
        ),
        ("turn-context", {"verb": "turn-context", "task": COORD_TASK, "nonce": COORD_NONCE, "context_tokens": 120_000}, b""),
        (
            "handoff-receipt",
            {
                "verb": "handoff-receipt", "task": COORD_TASK, "nonce": COORD_NONCE,
                "stream": COORD_STREAM, "handoff_ref": "C-4711", "outcome": "handoff",
            },
            b"",
        ),
        ("driver-state-show", {"verb": "driver-state-show", "task": COORD_TASK, "nonce": COORD_NONCE, "item_id": "C-0001"}, b""),
        ("driver-state-note", {"verb": "driver-state-note", "task": COORD_TASK, "nonce": COORD_NONCE, "item_id": "C-0001"}, b"note"),
        ("seat-receive", {"verb": "seat-receive", "task": COORD_TASK, "nonce": COORD_NONCE}, b""),
        (
            "seat-ack",
            {
                "verb": "seat-ack", "task": COORD_TASK, "nonce": COORD_NONCE,
                "delivery_id": "authority-delivery_" + "0" * 32, "fence_token": 1,
            },
            b"",
        ),
    ]


@pytest.mark.parametrize("case", [
    "wrong_nonce", "wrong_server", "not_placed", "non_coordinator",
    "malformed_orchestrator", "settling", "terminal_done", "terminal_failed",
])
@pytest.mark.parametrize(("verb", "req_template", "body"), _coordinator_requests(), ids=lambda x: x if isinstance(x, str) else "")
def test_coordinator_relay_refuses_unauthorized_callers_with_zero_writes(
    plane, tasks, tmp_path, case, verb, req_template, body,
):
    """Defect class: a peer caller with wrong run nonce, wrong server, non-coordinator task, or
    settling/terminal coordinator task reaches a coordinator relay verb or leaves lock/state writes."""
    if case == "wrong_nonce":
        _write_coordinator(tasks)
    elif case == "wrong_server":
        _write_coordinator(tasks, server="other-peer")
    elif case == "not_placed":
        _write_coordinator(tasks, server=None)
    elif case == "non_coordinator":
        _write_coordinator(tasks, orchestrator=None)
    elif case == "malformed_orchestrator":
        _write_coordinator(tasks, orchestrator={"stream": "not-a-stream"})
    elif case == "settling":
        _write_coordinator(tasks, settling_at="2026-12-18T12:00:00+00:00")
    elif case == "terminal_done":
        _write_coordinator(tasks, status="done")
    elif case == "terminal_failed":
        _write_coordinator(tasks, status="failed")

    req = dict(req_template)
    if case == "wrong_nonce":
        req["nonce"] = "f" * 32

    tasks_root = tmp_path / "tasks"
    before = _dir_snapshot(tasks_root)
    code, out, _ = serve(json.dumps(req), body)
    assert code == EXIT_ERROR
    payload = json.loads(out)
    assert payload["content_included"] is False
    expected_code = {
        "wrong_nonce": "relay_coordinator_nonce_mismatch",
        "non_coordinator": "relay_coordinator_not_authorized",
        "malformed_orchestrator": "relay_coordinator_not_authorized",
    }.get(case, "relay_task_not_placed_here")
    assert payload["error"] == expected_code
    assert _dir_snapshot(tasks_root) == before


@pytest.mark.parametrize("ownership_case", [
    "other_parent_task", "other_parent_nonce", "missing_parent_nonce", "unknown_child",
])
@pytest.mark.parametrize("verb", ["turn-wait", "turn-status", "turn-cancel", "stage-result"])
def test_coordinator_relay_refuses_cross_turn_child_access_with_zero_writes(
    tasks, tmp_path, ownership_case, verb,
):
    """Defect class: a coordinator inspects, waits on, cancels, or stages a child belonging to another
    turn or an earlier run nonce, or creates lock/state artifacts during refusal."""
    _write_coordinator(tasks)
    tasks(
        "own-target",
        status="running",
        server=None,
        run_nonce="e" * 32,
        parent_task_id=COORD_TASK,
        parent_run_nonce=COORD_NONCE,
    )
    if ownership_case != "unknown_child":
        parent_fields: dict[str, object] = {}
        if ownership_case == "other_parent_task":
            parent_fields = {"parent_task_id": "turn-other", "parent_run_nonce": COORD_NONCE}
        elif ownership_case == "other_parent_nonce":
            parent_fields = {"parent_task_id": COORD_TASK, "parent_run_nonce": "9" * 32}
        elif ownership_case == "missing_parent_nonce":
            parent_fields = {"parent_task_id": COORD_TASK}
        tasks("foreign-child", status="running", server=None, run_nonce=CHILD_NONCE, **parent_fields)

    req: dict[str, object] = {
        "verb": verb,
        "task": COORD_TASK,
        "nonce": COORD_NONCE,
        "child_task": "foreign-child",
    }
    if verb == "stage-result":
        req["child_nonce"] = CHILD_NONCE
        req["target_task"] = "own-target"
    elif verb == "turn-wait":
        req["timeout"] = 1

    tasks_root = tmp_path / "tasks"
    before = _dir_snapshot(tasks_root)
    code, out, _ = serve(json.dumps(req))
    assert (code, json.loads(out)) == (EXIT_ERROR, {"error": "relay_child_not_owned", "content_included": False})
    assert _dir_snapshot(tasks_root) == before

    # Also verify stage-result refuses a foreign target even when the source child is owned.
    if verb == "stage-result" and ownership_case == "other_parent_task":
        tasks(
            "own-source",
            status="done",
            server=None,
            run_nonce="b" * 32,
            parent_task_id=COORD_TASK,
            parent_run_nonce=COORD_NONCE,
        )
        before_target = _dir_snapshot(tasks_root)
        code2, out2, _ = serve(json.dumps({
            "verb": "stage-result", "task": COORD_TASK, "nonce": COORD_NONCE,
            "child_task": "own-source", "child_nonce": "b" * 32, "target_task": "foreign-child",
        }))
        assert (code2, json.loads(out2)) == (EXIT_ERROR, {"error": "relay_child_not_owned", "content_included": False})
        assert _dir_snapshot(tasks_root) == before_target


def test_coordinator_turn_dispatch_idempotent_across_ssh_drops_and_lock_free(tasks, tmp_path, monkeypatch):
    """Defect class: retrying turn-dispatch after a dropped SSH connection launches a duplicate child,
    holds the parent task-state lock across the child dispatch call, or fails replay at the child cap."""
    import fcntl

    from lu_machinery.dispatcher import cli as dispatcher_cli
    from lu_machinery.dispatcher import store
    from lu_machinery.orchestration import dispatch_admission

    _write_coordinator(tasks)
    monkeypatch.setattr(
        dispatch_admission, "load_thresholds",
        lambda: SimpleNamespace(max_children_per_turn=7),
    )
    parent_lock = store.record_path(COORD_TASK).with_suffix(".json.lock")
    lock_states: list[str] = []
    launches: list[tuple[str, str]] = []
    drop_after_create = {"enabled": False}

    def fake_dispatch_main(argv, *, initialize_process=False, refusal_out=None):
        assert initialize_process is True
        # Parent task-state lock MUST be free across the child dispatch call.
        with open(parent_lock, "a+") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                lock_states.append("held")
            else:
                lock_states.append("free")
                fcntl.flock(handle, fcntl.LOCK_UN)
        child_id = next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--task-id="))
        child_nonce = f"{len(launches) + 1:032x}"
        launches.append((child_id, child_nonce))
        # Simulate main creating the child task record on disk.
        tasks(
            child_id,
            status="running",
            server=None,
            run_nonce=child_nonce,
            parent_task_id=COORD_TASK,
            parent_run_nonce=COORD_NONCE,
        )
        if drop_after_create["enabled"]:
            # Simulate an abrupt drop after the child record landed on disk, before reply/commit.
            return 1
        print(child_id)
        print(child_nonce)
        return 0

    monkeypatch.setattr(dispatcher_cli, "main", fake_dispatch_main)

    req1 = {
        "verb": "turn-dispatch", "task": COORD_TASK, "nonce": COORD_NONCE,
        "idempotency_key": "k-drop-after-commit", "agent": "claude",
        "model": "claude-opus-5-6", "mode": "read-only",
    }
    # First call succeeds (peer misses reply due to SSH drop).
    code1, out1, _ = serve(json.dumps(req1), b"Research task 1")
    first = json.loads(out1)
    assert code1 == EXIT_OK and first["replayed"] is False
    assert lock_states == ["free"]
    assert len(launches) == 1

    # Retry with the same idempotency key returns the exact same child handle with zero new launch.
    code2, out2, _ = serve(json.dumps(req1), b"Research task 1")
    second = json.loads(out2)
    assert code2 == EXIT_OK
    assert (second["task_id"], second["run_nonce"], second["replayed"]) == (first["task_id"], first["run_nonce"], True)
    assert len(launches) == 1

    # Retry with the same key but different prompt refuses cleanly without launching.
    code_conflict, out_conflict, _ = serve(json.dumps(req1), b"Different prompt")
    assert (code_conflict, json.loads(out_conflict)) == (
        EXIT_ERROR, {"error": "relay_idempotency_conflict", "content_included": False},
    )
    assert len(launches) == 1

    # Scenario B: drop right after child record lands on disk (pending entry left on disk),
    # then peer retries with same key -> reconciles on-disk child with only 1 child created.
    req2 = {**req1, "idempotency_key": "k-drop-mid-launch"}
    drop_after_create["enabled"] = True
    code3, out3, _ = serve(json.dumps(req2), b"Research task 2")
    third = json.loads(out3)
    assert code3 == EXIT_OK and third["task_id"] == launches[1][0] and third["run_nonce"] == launches[1][1]
    assert len(launches) == 2

    # Retry again returns the same handle as replayed=True.
    code4, out4, _ = serve(json.dumps(req2), b"Research task 2")
    fourth = json.loads(out4)
    assert code4 == EXIT_OK and fourth["replayed"] is True
    assert (fourth["task_id"], fourth["run_nonce"]) == (third["task_id"], third["run_nonce"])
    assert len(launches) == 2

    # Even when at the configured child cap (7/7), replaying an existing key still succeeds.
    for idx in range(5):
        tasks(
            f"live-sibling-{idx}", status="running", server=None,
            run_nonce=f"{idx + 10:032x}", parent_task_id=COORD_TASK, parent_run_nonce=COORD_NONCE,
        )
    code5, out5, _ = serve(json.dumps(req1), b"Research task 1")
    fifth = json.loads(out5)
    assert code5 == EXIT_OK and fifth["replayed"] is True and fifth["task_id"] == first["task_id"]
    assert len(launches) == 2


@pytest.mark.parametrize(("mutation", "expected_error"), [
    ({"force_admission": "override"}, "relay_request_invalid"),
    ({"mode": "orchestrator"}, "relay_dispatch_mode_forbidden"),
    ({"mode": "coordinator"}, "relay_dispatch_mode_forbidden"),
    ({"mode": "danger"}, "relay_dispatch_mode_forbidden"),
    ({"stream": "epic:999"}, "relay_request_invalid"),
    ({"cwd": "/home/ops/machinery"}, "relay_request_invalid"),
    ({"worktree": "/tmp/evil-wt"}, "relay_request_invalid"),
    ({"prompt_file": "/etc/passwd"}, "relay_request_invalid"),
    ({"input": ["/etc/passwd"]}, "relay_request_invalid"),
    ({"env": {"DISPATCH_MAX_CHILDREN_PER_TURN": "99"}}, "relay_request_invalid"),
    ({"initiator": "claude-cto"}, "relay_request_invalid"),
    ({"owned_path": ["/etc/passwd"]}, "relay_dispatch_path_forbidden"),
    ({"owned_path": ["../secret.py"]}, "relay_dispatch_path_forbidden"),
    ({"task_card": "/etc/passwd"}, "relay_dispatch_path_forbidden"),
    ({"repo": "/tmp/evil-repo"}, "relay_dispatch_path_forbidden"),
    ({"base": "--force-admission"}, "relay_dispatch_path_forbidden"),
    ({"pace_override": " "}, "relay_request_invalid"),
])
def test_coordinator_turn_dispatch_forbids_unsafe_args(tasks, tmp_path, mutation, expected_error):
    """Defect class: relayed turn-dispatch admits admission bypasses, nested orchestrators, raw host
    paths, or environment overrides."""
    _write_coordinator(tasks)
    req = {
        "verb": "turn-dispatch", "task": COORD_TASK, "nonce": COORD_NONCE,
        "idempotency_key": "k-unsafe", "agent": "claude",
        "model": "claude-opus-5-6", "mode": "read-only",
        **mutation,
    }
    tasks_root = tmp_path / "tasks"
    before = _dir_snapshot(tasks_root)
    code, out, _ = serve(json.dumps(req), b"prompt")
    assert (code, json.loads(out)) == (EXIT_ERROR, {"error": expected_error, "content_included": False})
    assert _dir_snapshot(tasks_root) == before


def test_coordinator_turn_dispatch_enforces_configured_max_children_per_turn(tasks, tmp_path, monkeypatch):
    """Defect class: turn-dispatch hardcodes child cap 4 instead of reading
    load_thresholds().max_children_per_turn (7 per C-12049), or allows dispatches past the cap."""
    from lu_machinery.dispatcher import cli as dispatcher_cli
    from lu_machinery.orchestration import dispatch_admission

    _write_coordinator(tasks)
    cap_box = {"cap": 7}
    monkeypatch.setattr(
        dispatch_admission, "load_thresholds",
        lambda: SimpleNamespace(max_children_per_turn=cap_box["cap"]),
    )
    launched = 0

    def fake_dispatch_main(argv, *, initialize_process=False, refusal_out=None):
        nonlocal launched
        launched += 1
        child_id = next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--task-id="))
        child_nonce = f"{launched:032x}"
        tasks(
            child_id, status="running", server=None, run_nonce=child_nonce,
            parent_task_id=COORD_TASK, parent_run_nonce=COORD_NONCE,
        )
        print(child_id)
        print(child_nonce)
        return 0

    monkeypatch.setattr(dispatcher_cli, "main", fake_dispatch_main)

    # Seed 4 live children (old hardcoded limit); children 5, 6, 7 MUST still succeed under cap=7.
    for idx in range(4):
        tasks(
            f"seeded-{idx}", status="running", server=None, run_nonce=f"{idx + 100:032x}",
            parent_task_id=COORD_TASK, parent_run_nonce=COORD_NONCE,
        )
    for idx in range(5, 8):
        req = {
            "verb": "turn-dispatch", "task": COORD_TASK, "nonce": COORD_NONCE,
            "idempotency_key": f"k-child-{idx}", "agent": "claude",
            "model": "claude-opus-5-6", "mode": "read-only",
        }
        code, out, _ = serve(json.dumps(req), f"brief {idx}".encode())
        assert code == EXIT_OK, out
    assert launched == 3  # children 5, 6, 7 launched cleanly

    # 8th child exceeds load_thresholds().max_children_per_turn == 7 and is refused cleanly.
    tasks_root = tmp_path / "tasks"
    before = _dir_snapshot(tasks_root)
    req8 = {
        "verb": "turn-dispatch", "task": COORD_TASK, "nonce": COORD_NONCE,
        "idempotency_key": "k-child-8", "agent": "claude",
        "model": "claude-opus-5-6", "mode": "read-only",
    }
    code8, out8, _ = serve(json.dumps(req8), b"brief 8")
    assert (code8, json.loads(out8)) == (EXIT_ERROR, {"error": "turn_child_cap", "content_included": False})
    assert launched == 3
    assert _dir_snapshot(tasks_root) == before


def test_a_relayed_child_ahead_of_the_line_gets_its_wait_and_can_be_overridden(tasks, tmp_path, monkeypatch):
    """Defect class: a turn on another server cannot learn when its child may start, or cannot pass on the order to start it now."""
    from lu_machinery.dispatcher import cli as dispatcher_cli
    from lu_machinery.dispatcher import host_admission
    from lu_machinery.dispatcher.store import RefusalReason

    _write_coordinator(tasks)
    given = []

    def fake_dispatch_main(argv, *, initialize_process=False, refusal_out=None):
        args = dispatcher_cli.build_parser().parse_args(argv)
        given.append(getattr(args, "pace_override", None))
        if given[-1] is None:
            opens = datetime.now(UTC) + timedelta(hours=3)
            refusal_out.append(dispatcher_cli._classify_dispatch_exception(host_admission.Refused(
                "refused", 3, refusal_reason=RefusalReason.SUBSCRIPTION_CAPACITY,
                admission_record={"meter_defer": "ahead_of_line", "meter_line": {"starts_at": opens.isoformat()}})))
            return 3
        tasks(args.task_id, status="running", server=None, run_nonce="1" * 32,
              parent_task_id=COORD_TASK, parent_run_nonce=COORD_NONCE)
        print(args.task_id, "1" * 32, sep="\n")
        return 0

    monkeypatch.setattr(dispatcher_cli, "main", fake_dispatch_main)
    sent = []

    def forward(verb, fields, body, **_kwargs):
        sent.append(json.dumps({"verb": verb, "task": COORD_TASK, "nonce": COORD_NONCE, **fields}))
        return EXIT_OK

    monkeypatch.setattr(peer_relay, "coordinator_forward", forward)
    command = ["coordinator-relay", "turn-dispatch", "--idempotency-key", "job", "--agent", "codex",
               "--model", "gpt-6.2-sol", "--mode", "read-only", "--prompt", "fixture"]
    assert main(command) == main([*command, "--pace-override", "operator order"]) == EXIT_OK

    code, out, _ = serve(sent[0], b"fixture")
    refused = json.loads(out)
    assert (code, refused["error"], refused["defer"]) == (EXIT_ERROR, "subscription_capacity", "ahead_of_line")
    assert refused["retry_after_s"] == pytest.approx(3 * 3600, abs=60)
    code, out, _ = serve(sent[1], b"fixture")
    assert (code, json.loads(out)["run_nonce"]) == (EXIT_OK, "1" * 32)
    assert given == [None, "operator order"]


@pytest.mark.usefixtures("plane")
def test_direct_turn_dispatch_cannot_drop_the_shadow_label_or_override_the_pin(monkeypatch):
    calls = []

    def forward(verb, fields, body, **kwargs):
        calls.append((verb, fields))
        return EXIT_OK

    monkeypatch.setattr(peer_relay, "coordinator_forward", forward)
    assert main(["coordinator-relay", "turn-dispatch", "--idempotency-key", "job",
                 "--agent", "codex", "--model", "gpt-6.2-sol", "--mode", "read-only",
                 "--prompt", "fixture", "--job-kind", "advice"]) == EXIT_OK
    assert calls == [("turn-dispatch", {"agent": "codex", "model": "gpt-6.2-sol", "mode": "read-only",
                                        "idempotency_key": "job", "job_kind": "advice"})]


def test_coordinator_turn_wait_rejects_timeouts_above_15_seconds(tasks, ssh, tmp_path, monkeypatch, capsys):
    """Defect class: turn-wait accepts timeouts above 15 seconds, risking SSH timeouts or parent lock holds."""
    from lu_machinery.dispatcher import worker

    _write_coordinator(tasks)
    tasks(
        "own-child", status="running", server=None, run_nonce=CHILD_NONCE,
        parent_task_id=COORD_TASK, parent_run_nonce=COORD_NONCE,
        worktree_path="/main/secret/worktree",
    )
    tasks_root = tmp_path / "tasks"
    before = _dir_snapshot(tasks_root)
    for bad_timeout, expected in (
        (15.1, "relay_wait_timeout_exceeded"),
        (16, "relay_wait_timeout_exceeded"),
        (300, "relay_wait_timeout_exceeded"),
        (-1, "relay_request_invalid"),
        (True, "relay_request_invalid"),
    ):
        code, out, _ = serve(json.dumps({
            "verb": "turn-wait", "task": COORD_TASK, "nonce": COORD_NONCE,
            "child_task": "own-child", "child_nonce": CHILD_NONCE, "timeout": bad_timeout,
        }))
        assert (code, json.loads(out)) == (EXIT_ERROR, {"error": expected, "content_included": False})
    assert _dir_snapshot(tasks_root) == before

    # CLI also rejects --timeout > 15 before touching SSH.
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", COORD_TASK)
    monkeypatch.setenv("LU_INBOX_WORKER", f"{COORD_TASK}-{COORD_NONCE}")
    with pytest.raises(SystemExit) as exc:
        main(["coordinator-relay", "turn-wait", "own-child", "--run-nonce", CHILD_NONCE, "--timeout", "16"])
    assert exc.value.code == 2
    assert ssh == []

    # Timeout == 0 is a bounded immediate probe (never worker.wait(..., timeout=0) unlimited wait).
    monkeypatch.setattr(worker, "_observe", lambda rec: dict(rec))
    monkeypatch.setattr(worker, "wait", lambda *a, **k: pytest.fail("timeout=0 active probe must not call worker.wait"))
    rc0 = main(["coordinator-relay", "turn-wait", "own-child", "--run-nonce", CHILD_NONCE, "--timeout", "0"])
    assert rc0 == 124
    probe_reply = json.loads(capsys.readouterr().out)
    assert (probe_reply["task_id"], probe_reply["status"]) == ("own-child", "running")
    assert "worktree_path" not in probe_reply

    # Timeout == 15 is accepted and returns a path-free summary.
    monkeypatch.setattr(
        worker, "wait",
        lambda tid, nonce, timeout=0, poll_interval=1, reply=False: (
            {
                "task_id": tid, "run_nonce": nonce, "status": "running",
                "worktree_path": "/main/secret/worktree", "prompt_file": "/main/secret/prompt",
            },
            124,
        ),
    )
    rc = main(["coordinator-relay", "turn-wait", "own-child", "--run-nonce", CHILD_NONCE, "--timeout", "15"])
    assert rc == 124
    reply = json.loads(capsys.readouterr().out)
    assert (reply["task_id"], reply["status"]) == ("own-child", "running")
    assert "worktree_path" not in reply and "prompt_file" not in reply


def test_coordinator_turn_context_and_handoff_receipt_flow(tasks, ssh, tmp_path, monkeypatch, capsys):
    """Defect class: peer-reported context tokens (including explicit unknown) fail to drive main's
    coordinator_handoff decision or handoff-receipt persistence."""
    from lu_machinery.dispatcher import environment, store
    from lu_machinery.orchestration import coordinator_handoff

    _write_coordinator(tasks)
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", COORD_TASK)
    monkeypatch.setenv("LU_INBOX_WORKER", f"{COORD_TASK}-{COORD_NONCE}")

    # 1. Explicit unknown -> continue, no handoff request artifact.
    assert main([
        "coordinator-relay", "turn-context", "--unknown", "--reason", "transcript_unavailable",
    ]) == EXIT_OK
    unknown_out = json.loads(capsys.readouterr().out)
    assert (unknown_out["action"], unknown_out["context"], unknown_out["reason"]) == (
        "continue", "unknown", "transcript_unavailable",
    )
    assert not coordinator_handoff.request_path(COORD_TASK, COORD_NONCE).exists()

    # 2. Below boundary (native_claude token safety net is 600K) -> continue, no handoff request artifact.
    assert main(["coordinator-relay", "turn-context", "--tokens", "599999"]) == EXIT_OK
    below_out = json.loads(capsys.readouterr().out)
    assert (below_out["action"], below_out["context"], below_out["context_tokens"]) == (
        "continue", "below_boundary", 599_999,
    )
    assert not coordinator_handoff.request_path(COORD_TASK, COORD_NONCE).exists()

    # 3. Crossing -> publishes one handoff request on main; repeat returns duplicate=True.
    assert main(["coordinator-relay", "turn-context", "--tokens", "600000"]) == EXIT_OK
    crossed_out = json.loads(capsys.readouterr().out)
    assert (crossed_out["action"], crossed_out["duplicate"], crossed_out["request"]["context_tokens"]) == (
        "handoff", False, 600_000,
    )
    assert main(["coordinator-relay", "turn-context", "--tokens", "625000"]) == EXIT_OK
    repeat_out = json.loads(capsys.readouterr().out)
    assert (repeat_out["action"], repeat_out["duplicate"], repeat_out["request"]) == (
        "handoff", True, crossed_out["request"],
    )

    # 4. Handoff receipt verifies the driver-state note and persists on main's task record.
    fake_cli = tmp_path / "lu-driver-state"
    fake_cli.write_text(
        "#!/bin/sh\n"
        'printf \'{"id":"C-4711","alias":null,"kind":"handoff_note","status":"open",'
        '"lane":"infra","created_utc":"2026-12-18T11:00:00Z"}\\n\'\n',
        encoding="utf-8",
    )
    fake_cli.chmod(0o700)
    monkeypatch.setenv(store.DRIVER_STATE_CLI_ENV, str(fake_cli))
    monkeypatch.setattr(environment, "stream_lane", lambda _stream: "infra")

    assert main([
        "coordinator-relay", "handoff-receipt", "--stream", COORD_STREAM,
        "--handoff-ref", "C-4711", "--outcome", "handoff",
    ]) == EXIT_OK
    receipt = json.loads(capsys.readouterr().out)
    assert (receipt["task_id"], receipt["run_nonce"], receipt["handoff_ref"], receipt["outcome"]) == (
        COORD_TASK, COORD_NONCE, "C-4711", "handoff",
    )
    stored = store.read(COORD_TASK, COORD_NONCE)
    assert stored is not None and stored[store.HANDOFF_RECEIPT_KEY] == receipt

    # A peer's regular dispatcher must retry the exact receipt on main, never write it in the peer store.
    from lu_machinery.dispatcher import cli, ownership

    with monkeypatch.context() as placed:
        placed.setenv(ownership.PLACED_WORKTREE_ENV, "/peer/checkout")
        args = ["handoff-receipt", COORD_TASK, "--stream", COORD_STREAM, "--handoff-ref", "C-4711",
                "--outcome", "handoff", "--run-nonce"]
        assert cli.main([*args, CHILD_NONCE]) == 2
        assert "relay_coordinator_identity_mismatch" in capsys.readouterr().err
        assert cli.main([*args, COORD_NONCE]) == EXIT_OK
        assert json.loads(capsys.readouterr().out) == receipt
        assert json.loads(ssh[-1][-1])["verb"] == "handoff-receipt"

    # Conflicting receipt is refused cleanly; subsequent turn-context sees handoff_receipt_recorded.
    assert main([
        "coordinator-relay", "handoff-receipt", "--stream", COORD_STREAM,
        "--handoff-ref", "C-9999", "--outcome", "done",
    ]) == EXIT_ERROR
    assert json.loads(capsys.readouterr().out)["error"] == "handoff_receipt_conflict"
    assert main(["coordinator-relay", "turn-context", "--tokens", "250000"]) == EXIT_OK
    after_receipt = json.loads(capsys.readouterr().out)
    assert (after_receipt["action"], after_receipt["reason"]) == ("none", "handoff_receipt_recorded")


def test_coordinator_status_cancel_stage_result_and_driver_state_cli(tasks, ssh, tmp_path, monkeypatch, capsys):
    """Defect class: coordinator status/cancel/stage-result leak host paths, fail on own children,
    or driver-state note/show permits host-path or flag injection."""
    import hashlib

    from lu_machinery.dispatcher import store, worker

    _write_coordinator(tasks)
    result_bytes = b"sealed child report\n"
    result_sha = hashlib.sha256(result_bytes).hexdigest()
    tasks_root = tmp_path / "tasks"
    result_file = tasks_root / "own-done.result"
    result_file.write_bytes(result_bytes)
    tasks(
        "own-done",
        status="done",
        server=None,
        run_nonce=CHILD_NONCE,
        parent_task_id=COORD_TASK,
        parent_run_nonce=COORD_NONCE,
        finished_at="2026-12-18T11:30:00+00:00",
        result_sha256=result_sha,
        result_file=str(result_file),
        repository="agentic-machinery/machinery",
        repo="machinery",
        worktree_path="/main/secret/worktree",
    )
    tasks(
        "own-live",
        status="running",
        server=None,
        run_nonce="e" * 32,
        agent="claude",
        mode="workspace-write",
        parent_task_id=COORD_TASK,
        parent_run_nonce=COORD_NONCE,
        repository="agentic-machinery/machinery",
        repo="machinery",
    )
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", COORD_TASK)
    monkeypatch.setenv("LU_INBOX_WORKER", f"{COORD_TASK}-{COORD_NONCE}")

    # turn-status
    monkeypatch.setattr(worker, "_observe", lambda rec: dict(rec))
    assert main(["coordinator-relay", "turn-status", "own-done", "--run-nonce", CHILD_NONCE]) == EXIT_OK
    status_out = json.loads(capsys.readouterr().out)
    assert (status_out["task_id"], status_out["status"], status_out["result_sha256"]) == ("own-done", "done", result_sha)
    assert "worktree_path" not in status_out and "result_file" not in status_out

    # stage-result (own finished child -> own running local child; path-free receipt)
    assert main([
        "coordinator-relay", "stage-result", "own-done", "--run-nonce", CHILD_NONCE, "--to", "own-live",
    ]) == EXIT_OK
    stage_out = json.loads(capsys.readouterr().out)
    assert (stage_out["status"], stage_out["source_task_id"], stage_out["target_task_id"], stage_out["sha256"]) == (
        "staged", "own-done", "own-live", result_sha,
    )
    assert "path" not in stage_out
    staged = tasks_root / "own-live.inputs" / f"own-done.{CHILD_NONCE}.result"
    assert staged.read_bytes() == result_bytes and (staged.stat().st_mode & 0o777) == 0o400

    # turn-cancel (own running child)
    cancelled_calls = []
    monkeypatch.setattr(
        worker, "cancel",
        lambda tid, nonce=None: (cancelled_calls.append((tid, nonce)) or {"task_id": tid, "run_nonce": nonce, "status": "cancelled"}),
    )
    assert main(["coordinator-relay", "turn-cancel", "own-live", "--run-nonce", "e" * 32]) == EXIT_OK
    cancel_out = json.loads(capsys.readouterr().out)
    assert cancel_out["status"] == "cancelled"
    assert cancelled_calls == [("own-live", "e" * 32)]

    # Placement does not turn a peer's private task directory into a second child authority.
    from lu_machinery.dispatcher import cli, ownership

    with monkeypatch.context() as placed:
        placed.setenv(ownership.PLACED_WORKTREE_ENV, "/peer/checkout")
        assert cli.main(["status", "own-done", "--run-nonce", CHILD_NONCE]) == EXIT_OK
        assert json.loads(capsys.readouterr().out) == status_out
        assert cli.main(["stage-result", "own-done", "--run-nonce", CHILD_NONCE, "--to", "own-live"]) == EXIT_OK
        assert json.loads(capsys.readouterr().out)["status"] == "unchanged"
        assert cli.main(["cancel", "own-live", "--run-nonce", CHILD_NONCE]) == EXIT_ERROR
        assert json.loads(capsys.readouterr().out)["error"] == "relay_child_not_owned"
        assert cancelled_calls == [("own-live", "e" * 32)]

    # driver-state show & note bounded to main's CLI with actor binding; path/flag injection refused.
    invocations_log = tmp_path / "ds-argv.log"
    fake_cli = tmp_path / "lu-driver-state"
    fake_cli.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {str(invocations_log)!r}\n"
        'if [ "$1" = "show" ]; then printf \'{"id":"C-0001","status":"open"}\\n\'; else printf \'C-0001\\n\'; fi\n',
        encoding="utf-8",
    )
    fake_cli.chmod(0o700)
    monkeypatch.setenv(store.DRIVER_STATE_CLI_ENV, str(fake_cli))

    assert main(["coordinator-relay", "driver-state", "show", "C-0001"]) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["id"] == "C-0001"
    assert main(["coordinator-relay", "driver-state", "note", "C-0001", "Progress checkpoint"]) == EXIT_OK
    assert capsys.readouterr().out.strip() == "C-0001"
    logged = invocations_log.read_text(encoding="utf-8").splitlines()
    assert logged == [
        f"show --actor={COORD_TASK}-{COORD_NONCE} -- C-0001",
        f"note --actor={COORD_TASK}-{COORD_NONCE} -- C-0001 Progress checkpoint",
    ]
    for bad_id in ("../etc/passwd", "/etc/passwd", "--tasks-dir=/tmp"):
        code_bad, out_bad, _ = serve(json.dumps({
            "verb": "driver-state-show", "task": COORD_TASK, "nonce": COORD_NONCE, "item_id": bad_id,
        }))
        assert (code_bad, json.loads(out_bad)) == (EXIT_ERROR, {"error": "relay_request_invalid", "content_included": False})
    assert len(invocations_log.read_text(encoding="utf-8").splitlines()) == 2


def test_coordinator_seat_inbox_receive_and_ack_bound_to_own_identity(plane, tasks, ssh, monkeypatch, capsys):
    """Defect class: a placed coordinator cannot drain/ack its own seat inbox, or can drain/ack
    another seat's deliveries (such as claude-cto)."""
    from lu_machinery.dispatcher import environment

    _write_coordinator(tasks)
    monkeypatch.setattr(
        environment, "orchestrator_identity",
        lambda stream, *, agent, model=None, already_admitted=False: environment.OrchestratorIdentity(
            stream=stream, lane="infra", session_epic="infra", slot=COORD_SLOT,
        ),
    )
    with AuthorityService(root=plane) as service:
        service.create_channel("epics")
        service.create_channel("cto")
        own_msg = service.publish_message(
            sender="claude-cto", body="wake: check PR", channel="epics",
            recipients=(COORD_SLOT,), idempotency_key="seat-wake-1",
        )
        foreign_msg = service.publish_message(
            sender="codex", body="cto only", channel="cto",
            recipients=("claude-cto",), idempotency_key="foreign-cto-1",
        )

    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", COORD_TASK)
    monkeypatch.setenv("LU_INBOX_WORKER", f"{COORD_TASK}-{COORD_NONCE}")
    worker_id = f"{COORD_TASK}-{COORD_NONCE}"

    # Receive and ack own seat mail via standard `deliveries receive`/`ack` CLI forwarding.
    assert main(["deliveries", "receive", "--recipient", COORD_SLOT, "--worker-id", worker_id]) == EXIT_OK
    delivery = json.loads(capsys.readouterr().out)["delivery"]
    assert (delivery["body"], delivery["recipient"], delivery["lease_owner"], delivery["message_id"]) == (
        "wake: check PR", COORD_SLOT, worker_id, own_msg.message_id,
    )
    assert main([
        "deliveries", "ack", delivery["delivery_id"],
        "--worker-id", worker_id, "--fence-token", str(delivery["fence_token"]),
    ]) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["state"] == "acknowledged"

    # Cross-seat receive and foreign delivery ack are refused with zero state changes.
    assert main(["deliveries", "receive", "--recipient", "claude-cto", "--worker-id", worker_id]) == EXIT_ERROR
    assert json.loads(capsys.readouterr().out) == {"error": "relay_recipient_refused", "content_included": False}
    assert main([
        "deliveries", "ack", foreign_msg.delivery_ids[0], "--worker-id", worker_id, "--fence-token", "1",
    ]) == EXIT_ERROR
    assert json.loads(capsys.readouterr().out) == {"error": "relay_delivery_not_owned", "content_included": False}
    with AuthorityService(root=plane) as service:
        assert service.get_delivery(foreign_msg.delivery_ids[0]).state == "queued"

    # Also works via explicit coordinator-relay seat-receive (empty inbox returns delivery=None).
    assert main(["coordinator-relay", "seat-receive"]) == EXIT_OK
    assert json.loads(capsys.readouterr().out) == {"content_included": False, "delivery": None}


def test_coordinator_turn_dispatch_does_not_promote_admission_hold_or_setup_refusal(tasks, tmp_path, monkeypatch):
    """Defect class (F1): turn-dispatch promotes a temporary pid-less admission hold or a never-started
    setup refusal record into a durable dispatched child handle, returning exit 0 for a child that
    never started and wedging the idempotency key."""
    from lu_machinery.dispatcher import cli as dispatcher_cli
    from lu_machinery.dispatcher import store
    from lu_machinery.orchestration import dispatch_admission

    _write_coordinator(tasks)
    monkeypatch.setattr(
        dispatch_admission, "load_thresholds",
        lambda: SimpleNamespace(max_children_per_turn=7),
    )
    tasks_root = tmp_path / "tasks"
    req_hold = {
        "verb": "turn-dispatch", "task": COORD_TASK, "nonce": COORD_NONCE,
        "idempotency_key": "k-hold-race", "agent": "claude",
        "model": "claude-opus-5-6", "mode": "read-only",
    }
    retry_results: list[tuple[int, dict]] = []
    phase = {"mode": "hold_then_discard"}

    def fake_dispatch_main(argv, *, initialize_process=False, refusal_out=None):
        child_id = next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--task-id="))
        child_path = tasks_root / f"{child_id}.json"
        if phase["mode"] == "hold_then_discard":
            hold_nonce = "a" * 32
            hold = {
                "schema_version": 2, "task_id": child_id, "run_nonce": hold_nonce,
                "status": "spawning", "pid": None,
                "parent_task_id": COORD_TASK, "parent_run_nonce": COORD_NONCE,
                "admission_hold": {"run_nonce": hold_nonce, "admitted_at": "2026-12-18T12:00:00+00:00"},
            }
            child_path.write_text(json.dumps(hold), encoding="utf-8")
            # Overlapping retry while the admission hold is live MUST stay in_progress, never dispatched.
            r_code, r_out, _ = serve(json.dumps(req_hold), b"brief")
            retry_results.append((r_code, json.loads(r_out)))
            # Setup fails and _discard_unused_hold removes the hold record.
            child_path.unlink()
            if refusal_out is not None:
                refusal_out.append(dispatcher_cli.DispatchRefusal("worker_launch_refused"))
            return 1
        if phase["mode"] == "never_started_refusal":
            refusal_nonce = "b" * 32
            refusal_record = {
                "schema_version": 2, "task_id": child_id, "requested_task_id": child_id,
                "run_nonce": refusal_nonce, "status": "failed", "pid": None,
                "never_started_reason": "setup_refusal",
                "parent_task_id": COORD_TASK, "parent_run_nonce": COORD_NONCE,
            }
            child_path.write_text(json.dumps(refusal_record), encoding="utf-8")
            if refusal_out is not None:
                refusal_out.append(dispatcher_cli.DispatchRefusal("worker_launch_refused"))
            return 2
        real_nonce = "e" * 32
        tasks(
            child_id, status="running", server=None, run_nonce=real_nonce,
            parent_task_id=COORD_TASK, parent_run_nonce=COORD_NONCE,
        )
        print(child_id)
        print(real_nonce)
        return 0

    monkeypatch.setattr(dispatcher_cli, "main", fake_dispatch_main)

    # Case A: overlapping retry during hold -> in_progress; original fails -> typed refusal; key stays free.
    code_a, out_a, _ = serve(json.dumps(req_hold), b"brief")
    assert retry_results == [
        (EXIT_ERROR, {"error": "relay_dispatch_in_progress", "retry_after_s": 2, "content_included": False}),
    ]
    assert (code_a, json.loads(out_a)) == (EXIT_ERROR, {"error": "worker_launch_refused", "content_included": False})
    # A clean retry with the same key now launches and succeeds.
    phase["mode"] = "succeed"
    code_ok, out_ok, _ = serve(json.dumps(req_hold), b"brief")
    assert code_ok == EXIT_OK and json.loads(out_ok)["run_nonce"] == "e" * 32

    # Case B: setup refusal leaves terminal failed never_started_reason record -> never promoted to dispatched.
    phase["mode"] = "never_started_refusal"
    req_ref = {**req_hold, "idempotency_key": "k-never-started"}
    code_b, out_b, _ = serve(json.dumps(req_ref), b"brief")
    assert (code_b, json.loads(out_b)) == (EXIT_ERROR, {"error": "worker_launch_refused", "content_included": False})
    ledger_path = tasks_root / f"{COORD_TASK}.artifacts" / f"coordinator-dispatches-{COORD_NONCE}.json"
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert "k-never-started" not in ledger["entries"]
    assert store.count_pending_relayed_dispatches(COORD_TASK, COORD_NONCE) == 0


def test_coordinator_child_summary_strips_host_paths_from_error_and_reason_fields(tasks, monkeypatch):
    """Defect class (F2): turn-status, turn-wait, and turn-cancel leak main's absolute host paths
    through free-text child error or disposition reason fields."""
    from lu_machinery.dispatcher import worker

    _write_coordinator(tasks)
    leaky_record = {
        "schema_version": 2,
        "task_id": "leaky-child",
        "run_nonce": CHILD_NONCE,
        "status": "failed",
        "parent_task_id": COORD_TASK,
        "parent_run_nonce": COORD_NONCE,
        "worktree_path": "/main/private/wt",
        "error": "setup_refusal: Command '['git', '-C', '/main/private/wt', 'rev-parse', '--verify', 'nope']' failed",
        "never_started_reason": "setup_refusal",
        "refusal_reason": "host_capacity: /main/private/detail",
        "worktree_disposition": "retained",
        "worktree_disposition_reason": "dirty: /main/private/wt has untracked files",
        "closeout_missing_reason": "/main/private/closeout.log unreadable",
        "result_unavailable": "result_unreadable: /main/private/result",
    }
    tasks(
        "leaky-child", status="failed", server=None, run_nonce=CHILD_NONCE,
        parent_task_id=COORD_TASK, parent_run_nonce=COORD_NONCE,
        worktree_path="/main/private/wt",
        error=leaky_record["error"],
        never_started_reason=leaky_record["never_started_reason"],
        refusal_reason=leaky_record["refusal_reason"],
        worktree_disposition="retained",
        worktree_disposition_reason=leaky_record["worktree_disposition_reason"],
        closeout_missing_reason=leaky_record["closeout_missing_reason"],
        result_unavailable=leaky_record["result_unavailable"],
    )
    monkeypatch.setattr(worker, "_observe", lambda _rec: dict(leaky_record))
    monkeypatch.setattr(worker, "wait", lambda *_a, **_k: (dict(leaky_record), 1))
    monkeypatch.setattr(worker, "cancel", lambda *_a, **_k: dict(leaky_record))

    for req, expected_code in (
        ({"verb": "turn-status", "task": COORD_TASK, "nonce": COORD_NONCE, "child_task": "leaky-child"}, EXIT_OK),
        ({"verb": "turn-wait", "task": COORD_TASK, "nonce": COORD_NONCE, "child_task": "leaky-child", "timeout": 1}, 1),
        ({"verb": "turn-cancel", "task": COORD_TASK, "nonce": COORD_NONCE, "child_task": "leaky-child"}, EXIT_OK),
    ):
        code, raw_out, _ = serve(json.dumps(req))
        assert code == expected_code
        assert "/main/private" not in raw_out and "rev-parse" not in raw_out and "untracked" not in raw_out
        payload = json.loads(raw_out)
        assert payload["error"] == "setup_refusal"
        assert payload["never_started_reason"] == "setup_refusal"
        assert payload["refusal_reason"] == "host_capacity"
        assert payload["worktree_disposition_reason"] == "dirty"
        assert payload["closeout_missing_reason"] is None
        assert payload["result_unavailable"] == "result_unreadable"
        assert "worktree_path" not in payload


def test_coordinator_turn_dispatch_splits_review_cap_from_write_cap(tasks, tmp_path, monkeypatch):
    """Defect class (#2983): placed coordinator turn-dispatch blocks read-only reviews at the write-worker cap,
    allows write-worker or recon smuggling into review slots, or misses turn_review_child_cap enforcement."""
    import hashlib

    from lu_machinery.dispatcher import cli as dispatcher_cli
    from lu_machinery.dispatcher import store
    from lu_machinery.orchestration import dispatch_admission

    _write_coordinator(tasks)
    monkeypatch.setattr(
        dispatch_admission,
        "load_thresholds",
        lambda: SimpleNamespace(max_children_per_turn=4, max_review_children_per_turn=3),
    )

    launched: list[tuple[str, str]] = []

    def fake_dispatch_main(argv, *, initialize_process=False, refusal_out=None):
        assert initialize_process is True
        if "--dry-run" in argv:
            print(json.dumps({"start_sha": "a" * 40}))
            return 0
        child_id = next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--task-id="))
        child_nonce = f"{len(launched) + 1:032x}"
        launched.append((child_id, child_nonce))
        mode = next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--mode="))
        extra: dict[str, object] = {"mode": mode}
        if "--require-review-verdict" in argv:
            extra["require_review_verdict"] = True
        for arg in argv:
            if arg.startswith("--review-profile="):
                extra["review_profile"] = arg.split("=", 1)[1]
            elif arg.startswith("--pr="):
                extra["pr"] = int(arg.split("=", 1)[1])
        tasks(
            child_id, status="running", server=None, run_nonce=child_nonce,
            parent_task_id=COORD_TASK, parent_run_nonce=COORD_NONCE, **extra,
        )
        print(child_id)
        print(child_nonce)
        return 0

    monkeypatch.setattr(dispatcher_cli, "main", fake_dispatch_main)

    # Seed max_children_per_turn (4) live workspace-write workers.
    for idx in range(4):
        tasks(
            f"write-child-{idx}", status="running", server=None, mode="workspace-write",
            run_nonce=f"{idx + 200:032x}", parent_task_id=COORD_TASK, parent_run_nonce=COORD_NONCE,
        )

    # Plain read-only recon, advisory, and write-worker smuggling all refuse with turn_child_cap (dry-run & live).
    for key_suffix, fields in (
        ("recon", {"mode": "read-only"}),
        ("advisory", {"mode": "read-only", "pr": 42, "advisory_role": "design"}),
        ("smuggle", {"mode": "workspace-write", "pr": 42, "review_profile": "code", "require_review_verdict": True}),
    ):
        for dry_run in (True, False):
            req = {
                "verb": "turn-dispatch", "task": COORD_TASK, "nonce": COORD_NONCE,
                "idempotency_key": f"k-{key_suffix}-{dry_run}", "agent": "claude",
                "model": "claude-opus-5-6", "dry_run": dry_run, **fields,
            }
            code, out, _ = serve(json.dumps(req), b"brief")
            assert (code, json.loads(out)) == (EXIT_ERROR, {"error": "turn_child_cap", "content_included": False})
    assert launched == []

    # Verified read-only review dry-run succeeds while all 4 write-worker slots are busy.
    review_base = {
        "verb": "turn-dispatch", "task": COORD_TASK, "nonce": COORD_NONCE,
        "agent": "claude", "model": "claude-opus-5-6", "mode": "read-only",
        "pr": 42, "review_profile": "code", "require_review_verdict": True,
    }
    code_dry, out_dry, _ = serve(
        json.dumps({**review_base, "idempotency_key": "k-rev-dry", "dry_run": True}), b"Review PR #42",
    )
    assert code_dry == EXIT_OK
    assert json.loads(out_dry) == {"admitted": True, "dry_run": True, "idempotency_key": "k-rev-dry"}

    # Live read-only reviews 1..3 succeed; 4th review (dry-run and live) refuses with turn_review_child_cap.
    for idx in range(1, 4):
        code, out, _ = serve(
            json.dumps({**review_base, "idempotency_key": f"k-rev-{idx}"}), f"Review #{idx}".encode(),
        )
        assert code == EXIT_OK, out
    assert len(launched) == 3

    for dry_run in (True, False):
        code_over, out_over, _ = serve(
            json.dumps({**review_base, "idempotency_key": f"k-rev-4-{dry_run}", "dry_run": dry_run}),
            b"Review #4",
        )
        assert (code_over, json.loads(out_over)) == (
            EXIT_ERROR, {"error": "turn_review_child_cap", "content_included": False},
        )
    assert len(launched) == 3

    # A shadow label on replay cannot spend a second slot or invalidate the original request.
    replay = {**review_base, "idempotency_key": "k-rev-1", "job_kind": "code_review"}
    code_rep, out_rep, _ = serve(json.dumps(replay), b"Review #1")
    rep = json.loads(out_rep)
    assert code_rep == EXIT_OK and rep["replayed"] is True and rep["task_id"] == launched[0][0]

    # Pending relayed review reservations count only in the review bucket, not the general bucket.
    fp_pending = hashlib.sha256(b"pending-review").hexdigest()
    res_pending = store.reserve_relayed_dispatch(
        COORD_TASK, COORD_NONCE, "k-pending-rev", fp_pending, cap=4, live_child_count=3, review_slot=True,
    )
    assert res_pending["outcome"] == "reserved"
    with store.track_relayed_dispatch(COORD_TASK, COORD_NONCE, "k-pending-rev"):
        assert store.count_pending_relayed_dispatches(COORD_TASK, COORD_NONCE, review_slot=True) == 1
        assert store.count_pending_relayed_dispatches(COORD_TASK, COORD_NONCE, review_slot=False) == 0
        assert store.count_pending_relayed_dispatches(COORD_TASK, COORD_NONCE) == 1
    assert store.abort_relayed_dispatch(COORD_TASK, COORD_NONCE, "k-pending-rev", res_pending["task_id"]) is None


@pytest.mark.parametrize("review", [False, True])
def test_placed_b_turn_cli_dispatch_and_wait_use_main_child_ledger(tasks, ssh, monkeypatch, capsys, review):
    """A placed coordinator must not launch on the peer or use the author's own-PR relay."""
    from lu_machinery.dispatcher import cli, ownership, worker

    _write_coordinator(tasks, agent="agy", agy_account="b", model="gemini-4-neon-high")
    monkeypatch.setenv(ownership.TASK_ID_ENV, COORD_TASK)
    monkeypatch.setenv(ownership.PLACED_WORKTREE_ENV, "/peer/checkout")
    monkeypatch.setenv("LU_AGY_REVIEW_BROKER", "/slots-only.sock")
    monkeypatch.setenv("LU_INBOX_WORKER", f"{COORD_TASK}-{COORD_NONCE}")
    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)

    def launch(args, _submission=None):
        assert ownership.PLACED_WORKTREE_ENV not in os.environ
        assert args.repo == "public" and args.prompt == "fixture"
        assert args.job_kind == ("code_review" if review else "hard_code")
        assert args.mode == ("read-only" if review else "workspace-write")
        assert bool(args.require_review_verdict) == review
        tasks(args.task_id, server=None, run_nonce=CHILD_NONCE, parent_task_id=COORD_TASK, parent_run_nonce=COORD_NONCE)
        print(args.task_id, CHILD_NONCE, sep="\n")
        return 0

    monkeypatch.setattr(cli, "_dispatch", launch)
    args = ["dispatch", "--agent", "codex", "--model", "gpt-6.2-sol", "--repo", "public",
            "--prompt", "fixture", "--task-id", "child-b", "--worktree",
            "--job-kind", "code_review" if review else "hard_code"]
    args += (["--mode", "read-only", "--require-review-verdict", "--pr", "17", "--branch", "feature",
              "--pinned-head", "c" * 40, "--review-profile", "infra", "--risk", "critical"]
             if review else ["--mode", "workspace-write", "--owned-path", "example.py"])
    assert cli.main(args) == 0
    assert capsys.readouterr().out.splitlines() == ["child-b", CHILD_NONCE]

    def wait(tid, nonce, timeout, poll_interval, reply):
        assert tid == "child-b" and nonce == CHILD_NONCE and 0 < timeout <= 15 and reply == review
        return {"task_id": tid, "status": "done", "worktree_path": "/private"}, 0

    monkeypatch.setattr(worker, "wait", wait)
    assert cli.main(["wait", "child-b", "--run-nonce", CHILD_NONCE, *(["--reply"] if review else [])]) == 0
    assert json.loads(capsys.readouterr().out) == {"task_id": "child-b", "status": "done"}
    assert [json.loads(cmd[-1])["verb"] for cmd in ssh] == ["turn-dispatch", "turn-wait"]


def test_turn_cannot_obtain_writer_scope_or_expose_its_nonce(tasks, ssh, monkeypatch):
    """An empty scope would grant unrestricted pushes and disclose the coordinator nonce."""
    from lu_machinery.dispatcher import ownership

    _write_coordinator(tasks, owned_paths=[])
    monkeypatch.setenv(ownership.PLACED_WORKTREE_ENV, "/peer/checkout")
    with pytest.raises(ValueError, match="relay_scope_refused"):
        ownership._load_record(COORD_TASK)


def test_a_started_reviews_nonce_reaches_the_worker_before_ssh_ends(tmp_path):
    """Defect class (#3320): the peer holds back what main already sent until ssh exits, so a worker whose shell ends
    during the launch never sees its review's nonce."""
    fake = tmp_path / "ssh"
    fake.write_text(f"#!/bin/sh\ncat >/dev/null\nprintf 'review-child\\n{'e' * 32}\\n'\nexec sleep 60\n")
    fake.chmod(0o700)
    request = {"verb": "review-dispatch", "task": TASK}
    shell = subprocess.Popen(
        [sys.executable, "-c", f"from lu_machinery.fleet_comms import peer_relay; peer_relay._ssh('main', {request!r}, 'brief')"],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}, stdout=subprocess.PIPE, text=True,
        start_new_session=True)
    try:
        assert shell.stdout is not None
        assert [shell.stdout.readline().strip() for _ in range(2)] == ["review-child", "e" * 32]
        assert shell.poll() is None  # the launch is still going on
    finally:
        os.killpg(shell.pid, signal.SIGKILL)
        shell.communicate(timeout=30)


def test_placed_worker_cannot_order_review_before_receiving_main_stop(plane, tasks, ssh, monkeypatch, capsys, tmp_path):
    """The peer's empty inbox cannot overrule an unread stop at the authority."""
    from lu_machinery.dispatcher import cli as dispatcher
    from lu_machinery.dispatcher import ownership

    tasks(TASK)
    with AuthorityService(root=plane) as service:
        service.publish_message(sender="claude-cto", body="Read this order", recipients=(TASK,), kind="stop")
    monkeypatch.setenv(ownership.TASK_ID_ENV, TASK)
    monkeypatch.setenv(ownership.PLACED_WORKTREE_ENV, str(tmp_path / "checkout"))
    monkeypatch.setattr(dispatcher, "_relay_review_dispatch", lambda *a, **kw: 0)
    args = ["dispatch", "--agent", "codex", "--model", "gpt-6.2-sol", "--pr", "42", "--require-review-verdict"]
    assert dispatcher.main(args) == 2
    assert f"deliveries receive --recipient {TASK}" in capsys.readouterr().err
    assert [json.loads(cmd[-1])["verb"] for cmd in ssh] == ["scope"]
    assert main(["deliveries", "receive", "--recipient", TASK, "--worker-id", TASK]) == EXIT_OK
    result = json.loads(capsys.readouterr().out)
    letter = result["delivery"]
    assert letter["kind"] == "stop" and result["waiting"] == 0
    assert main(["deliveries", "ack", letter["delivery_id"], "--worker-id", TASK,
                 "--fence-token", str(letter["fence_token"])]) == EXIT_OK
    assert dispatcher.main(args) == 0


@pytest.mark.parametrize("broker", [False, True])
def test_a_page_a_worker_names_itself_is_refused_where_it_cannot_be_sent(plane, tasks, ssh, capsys, monkeypatch, broker):
    """Defect class: a placed or read-only worker's --page is dropped without a word, so its message lands elsewhere."""
    tasks(TASK)
    if broker:
        monkeypatch.setenv("LU_WRITE_BOUNDARY_BROKER", "inside")
    assert main(["channel", "publish", "cto", "text", "--sender", TASK, "--recipient", "claude-cto",
                 "--idempotency-key", "k", "--page", "bio/oleksa-dovbush"]) == EXIT_ERROR
    refused = capsys.readouterr()
    assert ssh == [] and refused.out == "" and f"a {'read-only worker may send' if broker else 'placed worker'}" in refused.err


def test_placed_class_reaches_the_same_ledger_and_keeps_local_label_refusals(tasks, tmp_path, monkeypatch, capsys):
    """A placed author loses the defect class or can relabel a finding disallowed by the recorder."""
    from lu_machinery.api import model_stats_rows as rows
    from lu_machinery.dispatcher import git, ownership
    from lu_machinery.orchestration import fleet_repos, pr_ownership
    from lu_machinery.review import record_cf_verdict as recorder
    from tests.review.test_review_to_lint_class import _write_review_task

    repository, head, nonce = "example/machinery", "b" * 40, "a" * 32
    tasks(TASK, run_nonce=nonce, repo="machinery", repository=repository, worktree_branch="feature/test")
    root = tmp_path / "tasks"
    _write_review_task(root, "review", head=head, repository=repository)
    child = root / "review.json"
    child.write_text(json.dumps({
        **json.loads(child.read_text()), "run_nonce": "e" * 32, "pr": 17, "require_review_verdict": True,
        "parent_task_id": TASK, "parent_run_nonce": nonce,
    }))
    rows.record_publications(tmp_path, [rows.publication(
        task_id="review", repository=repository, pr=17, head=head, verdict="CHANGES_REQUESTED",
        published_at=datetime.now(UTC).isoformat(),
    )])
    monkeypatch.setattr(git, "resolve_repo", lambda key: (tmp_path, repository))
    monkeypatch.setattr(fleet_repos, "resolve_active_fleet_repo", lambda key: SimpleNamespace(active_github=repository))
    monkeypatch.setattr(pr_ownership, "_gh_pr", lambda *a, **kw: {
        "number": 17, "headRefOid": head, "headRefName": "feature/test", "state": "OPEN", "isCrossRepository": False,
    })
    monkeypatch.setenv(ownership.PLACED_WORKTREE_ENV, str(root))
    monkeypatch.setenv(ownership.TASK_ID_ENV, TASK)
    monkeypatch.setenv(peer_relay.RELAY_ENV, ALIAS)
    monkeypatch.setattr(peer_relay, "task_scope", lambda *args: {"run_nonce": nonce})

    def remote(alias, fields, body):
        with monkeypatch.context() as server:
            server.delenv(ownership.PLACED_WORKTREE_ENV)
            server.delenv(peer_relay.RELAY_ENV)
            code, out, err = serve(json.dumps(fields), body.encode())
        return subprocess.CompletedProcess([], code, out.encode(), err.encode())

    monkeypatch.setattr(peer_relay, "_ssh", remote)
    base = ["--task-id", "review", "--pr", "17", "--finding-class", "stale_state-2"]

    def invoke(args):
        code = recorder.finding_outcome_main([*base, *args])
        return code, capsys.readouterr().out

    for args in (["--label", "fixed"], ["--finding", "F1", "--label", "wrong"]):
        placed = invoke(args)
        with monkeypatch.context() as local:
            local.delenv(ownership.PLACED_WORKTREE_ENV)
            assert placed == invoke(args) and placed[0] == 1
    code, out = invoke(["--finding", "F1", "--label", "fixed"])
    assert code == 0, out
    assert json.loads(out)["finding_class"] == "stale_state-2"
    [label] = (tmp_path / rows.ROWS_DIR / rows.OUTCOMES_FILE).read_text().splitlines()
    assert (json.loads(label)["finding_class"], json.loads(label)["recorded_by"]) == ("stale_state-2", TASK)
    base[-1] = "another-kind"
    assert invoke(["--finding", "F1", "--label", "fixed"])[0] == 1


def test_old_authority_refuses_class_without_retrying_an_untyped_label(monkeypatch, capsys, tmp_path):
    """Retrying without the class would permanently bind the finding to an untyped first label."""
    from lu_machinery.dispatcher import ownership
    from lu_machinery.review import record_cf_verdict as recorder

    calls = []

    def old_server(alias, request, body):
        calls.append(request)
        # A closed request schema refuses any unfamiliar field.
        if "finding_class" in request:
            return subprocess.CompletedProcess([], 3, b'{"error":"relay_request_invalid","content_included":false}', b"")
        pytest.fail("the old authority received a write without its class")

    monkeypatch.setenv(ownership.PLACED_WORKTREE_ENV, str(tmp_path))
    monkeypatch.setenv(ownership.TASK_ID_ENV, TASK)
    monkeypatch.setenv(peer_relay.RELAY_ENV, ALIAS)
    monkeypatch.setattr(peer_relay, "task_scope", lambda *args: {"run_nonce": "a" * 32})
    monkeypatch.setattr(peer_relay, "_ssh", old_server)
    assert recorder.finding_outcome_main([
        "--task-id", "review", "--pr", "17", "--finding", "F1", "--label", "fixed", "--finding-class", "stale_state",
    ]) == 3
    assert len(calls) == 1 and calls[0]["finding_class"] == "stale_state"
    refused = capsys.readouterr()
    assert json.loads(refused.out)["error"] == "relay_request_invalid"
    assert "--finding-class" in refused.err


def test_relayed_turn_dispatch_queues_cadence_joins_repeat_and_supports_controls(tasks, tmp_path, monkeypatch):
    """Defect class (#3325 AC-01/AC-02/AC-03): placed turn-dispatch bypasses the host queue on cadence,
    records repeated failures, drops --no-queue, or cannot status/wait/cancel/cap-count queued turn children."""
    import io

    from lu_machinery.dispatcher import admission, cli, host_admission, queue, store
    from lu_machinery.dispatcher.types import StartRefusal
    from lu_machinery.orchestration import dead_worker_state, dispatch_admission, dispatch_isolation

    _write_coordinator(tasks)
    tasks_root = tmp_path / "tasks"
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks_root))
    monkeypatch.delenv(queue.TICKET_ENV, raising=False)
    monkeypatch.setattr(queue, "enabled", lambda: True)
    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)
    monkeypatch.setattr(dead_worker_state, "INITIAL_PID_NAMESPACE", dead_worker_state._pid_namespace())
    monkeypatch.setattr(
        dispatch_admission, "load_thresholds",
        lambda: SimpleNamespace(max_children_per_turn=2, max_review_children_per_turn=2),
    )

    class _Pipe(io.BytesIO):
        def close(self) -> None:
            self.sent = self.getvalue()
            super().close()

    spawned: list[SimpleNamespace] = []

    def fake_spawn(_cmd, **_kwargs):
        proc = SimpleNamespace(pid=os.getpid(), stdin=_Pipe())
        spawned.append(proc)
        return proc, None

    monkeypatch.setattr(dispatch_isolation, "spawn_detached_worker", fake_spawn)

    # Intercept cli._dispatch right after cli.main creates `submission`, proving cli.py passes a real Submission.
    seen_submissions: list[queue.Submission | None] = []
    next_refusal: dict[str, host_admission.Refused] = {}

    def fake_dispatch(args, submission=None, **_kwargs):
        seen_submissions.append(submission)
        assert submission is not None, "relayed turn-dispatch must receive a queue.Submission"
        brief = (args.prompt or "").encode()
        submission.bind(args, args.agent, args.repo or "machinery", args.task_id, brief)
        submission.ordered_by({"parent_stream": "infra", "parent_run_nonce": COORD_NONCE})
        with admission.record_refusal(
            args, args.agent, StartRefusal.CAPACITY,
            submission=submission, refusal_reason=store.RefusalReason.SUBSCRIPTION_CAPACITY,
        ):
            raise next_refusal["exc"]

    monkeypatch.setattr(cli, "_dispatch", fake_dispatch)

    cadence_exc = host_admission.Refused(
        "❌ dispatch admission deferred: limit hit: subscription (cadence)", 3,
        refusal_reason=store.RefusalReason.SUBSCRIPTION_CAPACITY,
        admission_record={
            "admitted": False, "limits_hit": ["subscription"],
            "meter": "agy:b", "meter_defer": "cadence", "meter_effective_cap": 3,
        },
    )
    next_refusal["exc"] = cadence_exc

    base_req = {
        "verb": "turn-dispatch", "task": COORD_TASK, "nonce": COORD_NONCE,
        "agent": "agy", "model": "gemini-4-neon-high", "mode": "read-only", "repo": "machinery",
    }

    # 1. First relayed turn-dispatch hitting cadence queues once and leaves ZERO failed records.
    code1, out1, _ = serve(json.dumps({**base_req, "idempotency_key": "k-cadence-1"}), b"Inspect queue bug")
    assert code1 == EXIT_OK, out1
    r1 = json.loads(out1)
    assert r1["replayed"] is False and peer_relay._NONCE.fullmatch(r1["run_nonce"])
    assert len(queue.tickets()) == 1
    assert len(spawned) == 1
    assert not any(
        p.name != f"{COORD_TASK}.json" for p in tasks_root.glob("*.json")
    ), "queued start must not leave a failed task record"

    # 2. Repeating with a DIFFERENT idempotency key for the same job joins the single queued entry.
    code2, out2, _ = serve(json.dumps({**base_req, "idempotency_key": "k-cadence-2"}), b"Inspect queue bug")
    assert code2 == EXIT_OK, out2
    r2 = json.loads(out2)
    assert (r2["task_id"], r2["run_nonce"], r2["replayed"], r2["joined"]) == (
        r1["task_id"], r1["run_nonce"], True, True,
    )
    assert len(queue.tickets()) == 1 and len(spawned) == 1

    # 3. turn-status and turn-wait(timeout=0) follow the queued child cleanly.
    st_code, st_out, _ = serve(json.dumps({
        "verb": "turn-status", "task": COORD_TASK, "nonce": COORD_NONCE,
        "child_task": r1["task_id"], "child_nonce": r1["run_nonce"],
    }))
    assert st_code == EXIT_OK
    st = json.loads(st_out)
    assert (st["status"], st["task_id"], st["run_nonce"], st["position"], st["limits"]) == (
        "queued", r1["task_id"], r1["run_nonce"], 1, ["subscription_pace"],
    )
    wt_code, wt_out, _ = serve(json.dumps({
        "verb": "turn-wait", "task": COORD_TASK, "nonce": COORD_NONCE,
        "child_task": r1["task_id"], "child_nonce": r1["run_nonce"], "timeout": 0,
    }))
    assert wt_code == 124 and json.loads(wt_out)["status"] == "queued"

    # 4. Queued children count toward max_children_per_turn (cap=2): a 2nd distinct child queues, a 3rd hits cap.
    code3, out3, _ = serve(json.dumps({**base_req, "idempotency_key": "k-cadence-3"}), b"Second distinct job")
    assert code3 == EXIT_OK, out3
    assert len(queue.tickets()) == 2
    code_cap, out_cap, _ = serve(json.dumps({**base_req, "idempotency_key": "k-cadence-4"}), b"Third distinct job")
    assert (code_cap, json.loads(out_cap)) == (EXIT_ERROR, {"error": "turn_child_cap", "content_included": False})

    # 5. turn-cancel cancels the queued child cleanly and frees a cap slot.
    cn_code, cn_out, _ = serve(json.dumps({
        "verb": "turn-cancel", "task": COORD_TASK, "nonce": COORD_NONCE,
        "child_task": r1["task_id"], "child_nonce": r1["run_nonce"],
    }))
    assert cn_code == EXIT_OK
    assert json.loads(cn_out)["status"] in {"queued", "cancelled"}

    # 6. Explicit no_queue=True on cadence refuses at once and tags the record as admission_class="deferred".
    code_nq, _out_nq, _ = serve(
        json.dumps({**base_req, "idempotency_key": "k-no-queue", "no_queue": True}),
        b"Urgent no-queue job",
    )
    assert code_nq == EXIT_ERROR
    nq_records = [
        json.loads(p.read_text()) for p in tasks_root.glob("*.json")
        if p.name != f"{COORD_TASK}.json" and json.loads(p.read_text()).get("never_started_reason") == "admission_capacity"
    ]
    assert len(nq_records) == 1
    assert nq_records[0]["admission_class"] == dispatch_admission.ADMISSION_CLASS_DEFERRED
    assert dispatch_admission.is_admission_deferred(nq_records[0]) is True

    # 7. Hard control (conserve) still refuses immediately without queueing and without admission_class="deferred".
    next_refusal["exc"] = host_admission.Refused(
        "❌ dispatch admission deferred: limit hit: subscription (conserve)", 3,
        refusal_reason=store.RefusalReason.SUBSCRIPTION_CAPACITY,
        admission_record={"admitted": False, "limits_hit": ["subscription"], "meter": "agy:b", "meter_defer": "conserve"},
    )
    code_hard, _, _ = serve(json.dumps({**base_req, "idempotency_key": "k-hard-conserve"}), b"Conserve check")
    assert code_hard == EXIT_ERROR
    hard_records = [
        json.loads(p.read_text()) for p in tasks_root.glob("*.json")
        if p.name != f"{COORD_TASK}.json"
        and json.loads(p.read_text()).get("never_started_reason") == "admission_capacity"
        and json.loads(p.read_text()).get("admission_class") is None
    ]
    assert len(hard_records) == 1
    assert dispatch_admission.is_admission_deferred(hard_records[0]) is False


def test_local_agy_broker_helper_dispatch_queues_cadence_and_supports_no_queue(tasks, tmp_path, monkeypatch, capsys):
    """Defect class (#3325 AC-01/AC-02/AC-03): local AGY broker helper-dispatch drops writer_run and no_queue,
    preventing queueing on cadence and preventing queued helpers from being followed or counted."""
    import io

    from lu_machinery.dispatcher import admission, cli, git, host_admission, queue, store
    from lu_machinery.dispatcher.types import StartRefusal
    from lu_machinery.orchestration import dead_worker_state, dispatch_admission, dispatch_isolation
    from lu_machinery.telemetry import emit

    tasks_root = tmp_path / "tasks"
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks_root))
    monkeypatch.delenv(queue.TICKET_ENV, raising=False)
    monkeypatch.setattr(queue, "enabled", lambda: True)
    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)
    monkeypatch.setattr(dead_worker_state, "INITIAL_PID_NAMESPACE", dead_worker_state._pid_namespace())

    prompt_text = "Follow-up cap: 2.\nDo the work."
    parent_nonce = "b" * 32
    prompt_path = tasks_root / "agy-writer.prompt"
    prompt_path.write_text(prompt_text, encoding="utf-8")
    tasks(
        "agy-writer",
        status="running",
        server=None,
        agent="agy",
        mode="workspace-write",
        run_nonce=parent_nonce,
        repo="machinery",
        repository="agentic-machinery/machinery",
        worktree_branch="agy/writer",
        prompt_sha256=store.digest(prompt_text.encode()),
        trace_id="1" * 32,
        span_id="2" * 16,
    )
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "agy-writer")
    monkeypatch.setenv(emit.TRACEPARENT_ENV, f"00-{'1' * 32}-{'2' * 16}-01")
    monkeypatch.setattr(git, "resolve_repo", lambda _repo: (tmp_path, "agentic-machinery/machinery"))

    class _Pipe(io.BytesIO):
        def close(self) -> None:
            self.sent = self.getvalue()
            super().close()

    monkeypatch.setattr(
        dispatch_isolation, "spawn_detached_worker",
        lambda _cmd, **_kw: (SimpleNamespace(pid=os.getpid(), stdin=_Pipe()), None),
    )

    cadence_exc = host_admission.Refused(
        "❌ dispatch admission deferred: limit hit: subscription (cadence)", 3,
        refusal_reason=store.RefusalReason.SUBSCRIPTION_CAPACITY,
        admission_record={
            "admitted": False, "limits_hit": ["subscription"],
            "meter": "agy:b", "meter_defer": "cadence", "meter_effective_cap": 3,
        },
    )

    def fake_dispatch(args, submission=None, **_kwargs):
        assert submission is not None and submission.writer_run == parent_nonce
        submission.bind(args, args.agent, args.repo or "machinery", args.task_id, (args.prompt or "").encode())
        with admission.record_refusal(
            args, args.agent, StartRefusal.CAPACITY,
            submission=submission, refusal_reason=store.RefusalReason.SUBSCRIPTION_CAPACITY,
        ):
            raise cadence_exc

    monkeypatch.setattr(cli, "_dispatch", fake_dispatch)

    def call_local_broker(verb: str, payload: dict) -> tuple[int, str]:
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(payload).encode())))
        code = peer_relay.local_review_main(["agy-writer", parent_nonce, verb])
        return code, capsys.readouterr().out

    # 1. Local AGY helper-dispatch queues on cadence with writer_run bound, no failed record created.
    code, out = call_local_broker("helper-dispatch", {
        "fields": {"agent": "agy", "model": "gemini-4-neon-high", "mode": "read-only"},
        "body": "Read the file",
    })
    assert code == EXIT_OK, out
    queued = json.loads(out)
    assert len(queue.tickets()) == 1
    assert queue.tickets()[0]["writer_run"] == parent_nonce
    assert peer_relay._owns_helper_ticket(store.read("agy-writer"), queue.tickets()[0]) is True

    # 2. Local AGY writer can poll the queued helper via review-wait (timeout=0 -> 124 queued).
    w_code, w_out = call_local_broker("review-wait", {
        "review_task": queued["task_id"], "review_nonce": queued["run_nonce"], "timeout": 0,
    })
    assert w_code == 124 and json.loads(w_out)["status"] == "queued"

    # 3. Passing no_queue=True over the local AGY broker refuses immediately and records deferred class.
    nq_code, nq_out = call_local_broker("helper-dispatch", {
        "fields": {"agent": "agy", "model": "gemini-4-neon-high", "mode": "read-only", "no_queue": True},
        "body": "Another helper with no_queue",
    })
    assert nq_code == EXIT_ERROR, nq_out
    deferred = [
        json.loads(p.read_text()) for p in tasks_root.glob("*.json")
        if p.name != "agy-writer.json" and json.loads(p.read_text()).get("never_started_reason") == "admission_capacity"
    ]
    assert len(deferred) == 1 and dispatch_admission.is_admission_deferred(deferred[0]) is True


def test_relayed_turn_reads_status_and_wait_after_queued_child_ends_unstarted(tasks, tmp_path, monkeypatch):
    """Defect class (#3325 / PR #3940 F3): once a queued turn child settles unstarted (e.g. lost waiter),
    turn-status and turn-wait refuse the owning turn with relay_child_not_owned instead of reporting the failure."""
    import io

    from lu_machinery.dispatcher import admission, cli, host_admission, queue, store
    from lu_machinery.dispatcher.types import StartRefusal
    from lu_machinery.orchestration import dead_worker_state, dispatch_admission, dispatch_isolation

    _write_coordinator(tasks)
    tasks_root = tmp_path / "tasks"
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks_root))
    monkeypatch.delenv(queue.TICKET_ENV, raising=False)
    monkeypatch.setattr(queue, "enabled", lambda: True)
    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)
    monkeypatch.setattr(dead_worker_state, "INITIAL_PID_NAMESPACE", dead_worker_state._pid_namespace())
    monkeypatch.setattr(
        dispatch_admission, "load_thresholds",
        lambda: SimpleNamespace(max_children_per_turn=4, max_review_children_per_turn=2),
    )

    class _Pipe(io.BytesIO):
        def close(self) -> None:
            super().close()

    monkeypatch.setattr(
        dispatch_isolation, "spawn_detached_worker",
        lambda _cmd, **_kw: (SimpleNamespace(pid=os.getpid(), stdin=_Pipe()), None),
    )
    cadence_exc = host_admission.Refused(
        "❌ dispatch admission deferred: limit hit: subscription (cadence)", 3,
        refusal_reason=store.RefusalReason.SUBSCRIPTION_CAPACITY,
        admission_record={
            "admitted": False, "limits_hit": ["subscription"],
            "meter": "agy:b", "meter_defer": "cadence", "meter_effective_cap": 3,
        },
    )

    def fake_dispatch(args, submission=None, **_kwargs):
        assert submission is not None
        submission.bind(args, args.agent, args.repo or "machinery", args.task_id, (args.prompt or "").encode())
        submission.ordered_by({"parent_stream": "infra", "parent_run_nonce": COORD_NONCE})
        with admission.record_refusal(
            args, args.agent, StartRefusal.CAPACITY,
            submission=submission, refusal_reason=store.RefusalReason.SUBSCRIPTION_CAPACITY,
        ):
            raise cadence_exc

    monkeypatch.setattr(cli, "_dispatch", fake_dispatch)

    code, out, _ = serve(json.dumps({
        "verb": "turn-dispatch", "task": COORD_TASK, "nonce": COORD_NONCE,
        "idempotency_key": "k-lost-waiter", "agent": "agy",
        "model": "gemini-4-neon-high", "mode": "read-only", "repo": "machinery",
    }), b"Check lost waiter")
    assert code == EXIT_OK, out
    child = json.loads(out)

    # Simulate the waiter dying so queue._sweep settles it into an unstarted failed record.
    [ticket] = queue.tickets()
    queue._save({**ticket, "process_start": "dead-waiter"})
    assert queue._sweep() == []
    assert queue.tickets() == []

    # Owning turn still gets the terminal unstarted status and error code from turn-status and turn-wait.
    st_code, st_out, _ = serve(json.dumps({
        "verb": "turn-status", "task": COORD_TASK, "nonce": COORD_NONCE,
        "child_task": child["task_id"], "child_nonce": child["run_nonce"],
    }))
    assert st_code == EXIT_OK, st_out
    st = json.loads(st_out)
    assert (st["status"], st["error"], st["never_started_reason"]) == ("failed", "admission_capacity", "admission_capacity")

    wt_code, wt_out, _ = serve(json.dumps({
        "verb": "turn-wait", "task": COORD_TASK, "nonce": COORD_NONCE,
        "child_task": child["task_id"], "child_nonce": child["run_nonce"], "timeout": 0,
    }))
    assert wt_code == 1, wt_out
    assert json.loads(wt_out)["status"] == "failed"

    # A different coordinator turn must still be refused as relay_child_not_owned.
    foreign_nonce = "9" * 32
    _write_coordinator(tasks, task_id="turn-foreign", nonce=foreign_nonce)
    f_code, f_out, _ = serve(json.dumps({
        "verb": "turn-status", "task": "turn-foreign", "nonce": foreign_nonce,
        "child_task": child["task_id"], "child_nonce": child["run_nonce"],
    }))
    assert (f_code, json.loads(f_out)) == (EXIT_ERROR, {"error": "relay_child_not_owned", "content_included": False})


@pytest.fixture
def placed_mail(plane, tasks, ssh, monkeypatch, tmp_path):
    """Two task stores and the CLI on both ends. Drive the real wait loop between receives."""
    from contextlib import redirect_stdout

    from lu_machinery.dispatcher.placement_base import run_hash
    from lu_machinery.orchestration import pr_wait

    nonce = "b" * 32
    tasks(TASK, run_nonce=nonce)
    with AuthorityService(root=plane) as service:
        service.create_channel("cto")
    host_tasks = os.environ["LU_TASKS_DIR"]
    host_run = subprocess.run
    view = tmp_path / ".task"
    view.mkdir(mode=0o700)
    record = {"schema_version": 2, "task_id": TASK, "run_nonce": nonce, "mode": "workspace-write"}
    directories = []
    path = view / "task.json"
    path.write_text(json.dumps(record))
    monkeypatch.setenv("LU_TASKS_DIR", str(view))
    monkeypatch.setenv("LU_PLACED_WORKTREE", str(tmp_path))
    monkeypatch.setenv("LU_PLACED_LAUNCH", f"{TASK}:{run_hash(TASK, nonce)}:1")
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", TASK)
    monkeypatch.delenv("LU_INBOX_WORKER", raising=False)
    lost = []
    dropped = []

    def run(argv, **kwargs):
        if argv[:1] == ["ssh"]:
            directories.append(kwargs.get("cwd"))
            with monkeypatch.context() as host:
                host.setenv("LU_TASKS_DIR", host_tasks)
                host.delenv("LU_PLACED_LAUNCH")
                host.delenv("LU_PLACED_WORKTREE", raising=False)
                reply = host_run(argv, **kwargs)
            if lost and json.loads(argv[-1])["verb"] == "receive":
                lost.pop()
                dropped.append(json.loads(reply.stdout)["delivery"])
                return subprocess.CompletedProcess(argv, 255, b"", b"")
            return reply
        if argv[1:4] == ["-I", "-m", "lu_machinery.fleet_comms"]:
            with redirect_stdout(io.StringIO()) as out:
                code = main(argv[4:])
            return subprocess.CompletedProcess(argv, code, out.getvalue(), "")
        return host_run(argv, **kwargs)

    def publish():
        with monkeypatch.context() as host, AuthorityService(root=plane) as service:
            host.setenv("LU_TASKS_DIR", host_tasks)
            service.publish_message(sender="claude-cto", body="answer", channel="cto", recipients=(TASK,),
                                    idempotency_key="reply")

    def wait(event):
        events = iter([event])
        return pr_wait.run_pr_wait(task_id=TASK, sleep_fn=lambda _: next(events)())

    monkeypatch.setattr(subprocess, "run", run)
    return SimpleNamespace(host_tasks=host_tasks, wait=wait, publish=publish, lost=lost, dropped=dropped,
                           path=path, record=record, calls=ssh, directories=directories)


def test_mail_arriving_between_polls_uses_one_bounded_ssh_connection(placed_mail):
    mail = placed_mail
    result, code = mail.wait(mail.publish)
    assert code == 0 and result["mail"]["body"] == "answer"
    assert [json.loads(cmd[-1])["verb"] for cmd in mail.calls] == ["receive", "receive"]
    paths = set()
    for cmd in mail.calls:
        assert "ControlMaster=auto" in cmd
        assert any(arg.startswith("ControlPersist=") and int(arg.split("=")[1]) > 0 for arg in cmd)
        paths.add(cmd[cmd.index("-S") + 1])
    assert len(paths) == 1 and Path(paths.pop()).parent == Path(".")
    assert mail.directories == [mail.path.parent] * 2


def test_broken_connection_after_claim_resumes_one_fence_without_replaying(placed_mail, capsys):
    mail = placed_mail

    def disconnect():
        mail.publish()
        mail.lost.append(True)

    result, code = mail.wait(disconnect)
    assert code != 0 and result["event"] == "unknown"
    assert len(mail.calls) == 2  # no transparent retry on an ambiguous exit
    result, code = mail.wait(None)
    delivery = result["mail"]
    assert code == 0 and delivery["body"] == "answer"
    assert len(mail.dropped) == 1
    for key in ("delivery_id", "fence_token", "attempt_count"):
        assert delivery[key] == mail.dropped[0][key]
    assert main(["deliveries", "ack", delivery["delivery_id"], "--worker-id", TASK,
                 "--fence-token", str(delivery["fence_token"])]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "acknowledged"
    assert main(["deliveries", "receive", "--recipient", TASK, "--worker-id", TASK]) == 0
    assert json.loads(capsys.readouterr().out)["delivery"] is None


@pytest.mark.parametrize("ended", ["done", "replaced"])
def test_open_connection_cannot_receive_after_task_ends(placed_mail, tasks, ended):
    mail = placed_mail

    def end():
        mail.publish()
        if ended == "done":
            tasks(TASK, status="done", run_nonce=mail.record["run_nonce"])
        else:
            tasks(TASK, run_nonce="c" * 32)

    result, code = mail.wait(end)
    assert code != 0 and result["event"] == "unknown" and "mail" not in result
    assert [json.loads(cmd[-1])["verb"] for cmd in mail.calls] == ["receive", "receive"]


def test_old_peer_and_authority_keep_original_requests(placed_mail, monkeypatch):
    mail = placed_mail
    expected = {"verb": "receive", "task": TASK, "nonce": mail.record["run_nonce"]}
    result, code = mail.wait(mail.publish)
    assert code == 0 and [json.loads(cmd[-1]) for cmd in mail.calls] == [expected, expected]
    # An older peer still sends scope first and may omit the nonce for an ordinary writer.
    monkeypatch.setenv("LU_TASKS_DIR", mail.host_tasks)
    for verb in ("scope", "receive"):
        rc, out, _ = serve(json.dumps({"verb": verb, "task": TASK}))
        assert rc == 0
    assert json.loads(out)["delivery"]["delivery_id"] == result["mail"]["delivery_id"]


def test_launch_changes_never_reuse_another_config_or_untrusted_directory(placed_mail):
    mail = placed_mail
    request = {"task": TASK, "verb": "scope"}
    peer_relay._ssh(ALIAS, request, None)
    first = mail.calls[-1]
    assert "-S" in first
    with Path(os.environ[peer_relay.SSH_CONFIG_ENV]).open("a") as stream:
        stream.write("\n# updated\n")
    peer_relay._ssh(ALIAS, request, None)
    second = mail.calls[-1]
    assert first[first.index("-S") + 1] != second[second.index("-S") + 1]
    mail.path.parent.chmod(0o755)
    peer_relay._ssh(ALIAS, request, None)
    assert "-S" not in mail.calls[-1]
    mail.path.parent.chmod(0o700)
    mail.path.write_text("invalid")
    peer_relay.forward(ALIAS, {"verb": "receive", "task": TASK})
    assert [json.loads(cmd[-1])["verb"] for cmd in mail.calls[-2:]] == ["scope", "receive"]


def test_read_only_broker_uses_its_own_launch_never_the_host_task_store(placed_mail, monkeypatch):
    mail = placed_mail
    monkeypatch.delenv("LU_PLACED_WORKTREE")
    monkeypatch.setenv("LU_TASKS_DIR", mail.host_tasks)
    monkeypatch.setenv("LU_RUNTIME_TMP_BASE_ROOT", str(mail.path.parent))
    mail.path.write_text(json.dumps({**mail.record, "mode": "read-only"}))
    assert peer_relay.forward(ALIAS, {"verb": "receive", "task": TASK}) == 0
    assert mail.directories == [mail.path.parent]
    assert "-S" in mail.calls[0]


def test_review_wait_sends_bound_nonce_but_grants_always_use_fresh_scope(placed_mail, tasks):
    mail = placed_mail
    code, _ = peer_relay.review_call("review-wait", {"review_task": "unknown"}, wait_seconds=1)
    assert code == EXIT_ERROR
    assert [json.loads(cmd[-1])["verb"] for cmd in mail.calls] == ["review-wait"]
    assert json.loads(mail.calls[0][-1])["nonce"] == mail.record["run_nonce"]
    tasks(TASK, run_nonce=mail.record["run_nonce"], owned_paths=["new-grant"])
    assert peer_relay.task_scope(ALIAS, TASK)["owned_paths"] == ["new-grant"]
    assert json.loads(mail.calls[-1][-1])["verb"] == "scope"


def test_review_wait_reports_a_typed_refusal_even_when_rate_limited(capsys):
    """The relay hid a refused start behind its stored control status and lost the reason."""
    from lu_machinery.fleet_comms import peer_relay

    record = {"task_id": "review", "run_nonce": "a" * 32, "status": "rate_limited",
              "never_started_reason": "headroom", "error": "private text"}
    assert peer_relay._review_reply(record) == 1
    reply = json.loads(capsys.readouterr().out)
    assert reply["status"] == record["status"]
    assert reply["display_status"] == "never_started"
    assert reply["refusal_reason"] == "headroom"
    assert "private text" not in str(reply)


def test_helper_status_preserves_refusal_display_for_placed_writer(tasks, capsys):
    """The helper projection stripped the reason before single and batch status could classify it."""
    repo = "agentic-machinery/machinery"
    tasks(TASK, repository=repo, run_nonce="a" * 32)
    tasks("helper", status="failed", mode="read-only", repository=repo, run_nonce="b" * 32,
          parent_task_id=TASK, parent_run_nonce="a" * 32, never_started_reason="worker_placement")
    request = {"task": TASK, "nonce": "a" * 32, "verb": "helper-status",
               "review_task": "helper", "review_nonce": "b" * 32}
    assert peer_relay._helper_control(PEER, request) == 0
    reply = json.loads(capsys.readouterr().out)
    assert reply["status"] == "failed"
    assert reply["display_status"] == "never_started"
    assert reply["never_started_reason"] == "worker_placement"

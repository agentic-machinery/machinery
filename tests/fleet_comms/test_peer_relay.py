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
def ssh(monkeypatch):
    """The peer's ssh to main's forced command; records every argv it was given."""
    calls = []
    real = subprocess.run  # the module is shared: main's own git calls keep the real one

    def run(argv, **kwargs):
        if argv[:1] != ["ssh"]:
            return real(argv, **kwargs)
        input = kwargs["input"]
        calls.append(argv)
        assert argv[:4] == ["ssh", "-T", "-o", "BatchMode=yes"] and argv[-3:-1] == ["--", ALIAS]
        code, out, err = serve(argv[-1], input or b"")
        monkeypatch.setenv(peer_relay.RELAY_ENV, ALIAS)  # main's half drops it from this shared process
        return subprocess.CompletedProcess(argv, code, out.encode(), err.encode())

    monkeypatch.setattr(peer_relay.subprocess, "run", run)
    monkeypatch.setenv(peer_relay.RELAY_ENV, ALIAS)
    monkeypatch.delenv("LU_WRITE_BOUNDARY_BROKER", raising=False)  # a placed write worker runs outside a boundary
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
    """Defect class: commits on a placed worker's branch carry X-Agent task ids whose records live only on main
    (its own, and those of earlier authors of a PR it continues), so resolve-reviewer and the verdict recorder on
    the peer fail closed with AUTHOR_UNRESOLVED for every placed PR."""
    from lu_machinery.dispatcher import ownership
    from lu_machinery.review import record_cf_verdict

    repository = "agentic-machinery/machinery"
    tree = tmp_path / "main-worktree"  # main's worktree of the task, at the PR head it was dispatched on
    run = ["git", "-C", str(tree), "-c", "user.name=T", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(tree)], check=True)
    subprocess.run([*run, "commit", "-q", "--allow-empty", "-m", "base"], check=True)
    base = subprocess.run([*run, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    subprocess.run([*run, "commit", "-q", "--allow-empty", "-m", "earlier\n\nX-Agent: codex/cto-7923-prior"],
                   check=True)
    start = subprocess.run([*run, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    remote = tmp_path / "remote.git"  # the public remote: its main is the PR's base
    subprocess.run(["git", "init", "-q", "--bare", "--initial-branch=main", str(remote)], check=True)
    subprocess.run(["git", "-C", str(remote), "fetch", "-q", str(tree), f"{base}:refs/heads/main"], check=True)
    tasks("cto-7923-prior", status="done", server=None, agent="codex", model="gpt-6.2-sol", repository=repository)
    tasks("cto-7923-unrelated", status="done", server=None, agent="codex", model="gpt-6.2-sol", repository=repository)
    # As a --branch dispatch writes it: base and start are both the PR head it started from.
    tasks(TASK, agent="claude", model="claude-opus-5-5", repository=repository, worktree_path=str(tree),
          worktree_base_sha=start, worktree_start_sha=start, worktree_base_ref="origin/main",
          worktree_remote_url=str(remote), publish_branch="pr-head")
    peer_tasks = tmp_path / "peer-tasks"
    peer_tasks.mkdir()
    monkeypatch.setenv(ownership.TASK_ID_ENV, TASK)
    monkeypatch.setattr(record_cf_verdict, "_PLACED_SCOPES", {})

    def attribute(trailer):
        return record_cf_verdict._attribute_trailer("c" * 40, trailer, repository=repository, task_root=peer_tasks)

    assert attribute(f"claude/{TASK}").family == record_cf_verdict.UNKNOWN_AUTHOR_FAMILY  # not placed
    monkeypatch.setenv(ownership.PLACED_WORKTREE_ENV, str(tmp_path / "peer-checkout"))
    for trailer, family in ((f"claude/{TASK}", "anthropic"), ("codex/cto-7923-prior", "openai")):
        attributed = attribute(trailer)
        assert (attributed.family, attributed.source) == (family, "task-record-relay")
        assert attributed.task_store_id is None  # never a lookup key into the peer's own store
    # A task no commit of the dispatched range names is not served, though main holds its record.
    assert attribute("codex/cto-7923-unrelated").family == record_cf_verdict.UNKNOWN_AUTHOR_FAMILY
    assert len(ssh) == 1  # one relay call per process, not one per commit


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

    peer = Peer()
    monkeypatch.setattr(sys, "stdout", peer)
    code = peer_relay.serve(PEER, json.dumps({"verb": "receive", "task": TASK}), io.BytesIO(b""))
    monkeypatch.undo()
    assert code == EXIT_OK and json.loads(peer.getvalue())["delivery"]["body"] == "reply"
    assert seen and set(seen) == {"free"}

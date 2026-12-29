"""Placed workers use their ordinary provider process, even when T3 loses a launch reply."""

import json
import os
import socket
import subprocess
import sys
from contextlib import ExitStack
from dataclasses import replace

import pytest

from lu_machinery.dispatcher import checks, placement, t3_backend, worker
from lu_machinery.dispatcher.types import Invocation, TaskSpec


@pytest.fixture
def order(tmp_path):
    worktree = tmp_path / "checkout"
    worktree.mkdir()
    return TaskSpec("check", "codex", "test-model", "high", "workspace-write", worktree,
                    tmp_path / "prompt", tmp_path / "final", codex_account="sub")


class Server:
    def __init__(self):
        self.started = []
        self.interrupted = []
        self.thread = "mcp:launch:" + "a" * 64
        self.run = "first"
        self.missing = False

    def call(self, operation, **args):
        if operation == "interrupt":
            self.interrupted.append(args)
            return {}
        if operation == "launch":
            self.started.append(args)
            raise ConnectionResetError
        assert operation == "list"
        if self.missing:
            return {"total": 0, "threads": []}
        launch, = self.started
        assert args == {"projectId": launch["projectId"], "clientRequestId": launch["clientRequestId"]}
        selection = launch["modelSelection"]
        row = dict(threadId=self.thread, latestRunId=self.run, projectId=args["projectId"],
                   creationSource="mcp", providerInstanceId=selection["instanceId"], model=selection["model"])
        return {"total": 1, "threads": [row]}


def test_lost_reply_binds_original_run_once(tmp_path, order):
    server = Server()
    path = tmp_path / "intent"
    assert t3_backend.launch(server, path, "project", "key", order) == (server.thread, server.run)
    assert t3_backend.launch(server, path, "project", "key", order) == (server.thread, server.run)
    assert len(server.started) == 1
    server.run = "later"
    with pytest.raises(placement.PlacementError):
        t3_backend.launch(server, path, "project", "key", order)


def test_missing_launch_stays_held(tmp_path, order):
    server = Server()
    server.missing = True
    for _ in range(2):
        with pytest.raises(placement.PlacementError):
            t3_backend.launch(server, tmp_path / "intent", "project", "key", order)
    assert len(server.started) == 1


def test_wrong_login_and_model_refuse_before_launch(order, monkeypatch):
    from lu_machinery.agent_runtime import codex_accounts

    monkeypatch.setattr(codex_accounts, "codex_account_of_environment", lambda env: "other")
    invocation = Invocation(["codex", "exec", "-m", order.model], b"", {}, None)
    with pytest.raises(placement.PlacementError):
        t3_backend.verify(order, invocation, {})
    monkeypatch.setattr(codex_accounts, "codex_account_of_environment", lambda env: order.codex_account)
    monkeypatch.setattr(codex_accounts, "require_usable_codex_login", lambda *args: None)
    with pytest.raises(placement.PlacementError):
        t3_backend.verify(replace(order, model="other"), invocation, {})


def test_unverified_claude_login_refused(order):
    order = replace(order, agent="claude", codex_account=None, claude_account="b")
    invocation = Invocation(["claude", "--model", order.model], b"", {}, None)
    for receipt in ({"verified": False, "label": "b"}, {"verified": True, "label": "a"}):
        with pytest.raises(placement.PlacementError):
            t3_backend.verify(order, invocation, {"claude_account_auth": receipt})


def test_lost_reply_with_foreign_thread_cannot_start(order, tmp_path):
    server = Server()
    server.thread = "foreign"
    with pytest.raises(placement.PlacementError):
        t3_backend.launch(server, tmp_path / "intent", "project", "key", order)


def test_stop_disconnects_running_prompt_and_interrupts_exact_run(tmp_path, monkeypatch):
    server = Server()
    key = "a" * 32
    monkeypatch.setenv("T3CODE_THREAD_ID", server.thread)
    stdout = tmp_path / "stdout"
    stdout.write_text(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Ready"}}) + "\n")
    with ExitStack() as stack, socket.socket(socket.AF_UNIX) as listener:
        listener.bind(t3_backend._socket_path(tmp_path, key, stack))
        listener.listen()
        listener.settimeout(5)
        with subprocess.Popen([sys.executable, "-m", "lu_machinery.dispatcher.t3_backend", str(tmp_path)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as acp:
            def send(method, params, number=None):
                message = {"jsonrpc": "2.0", "method": method, "params": params}
                if number is not None:
                    message["id"] = number
                acp.stdin.write(json.dumps(message).encode() + b"\n")
                acp.stdin.flush()

            send("session/prompt", {"sessionId": "session", "prompt": [{"type": "text", "text": "Dispatch " + key}]}, 1)
            with listener.accept()[0] as link, stdout.open("rb") as stream:
                assert link.recv(256).decode() == server.thread
                live = t3_backend.Conversation(server, server.thread, server.run, link, stream)
                live.checkpoint()
                assert json.loads(acp.stdout.readline())["params"]["update"]["content"]["text"] == "Ready"
                send("session/cancel", {"sessionId": "session"})
                assert json.loads(acp.stdout.readline())["result"]["stopReason"] == "cancelled"
                with pytest.raises(placement.PlacementError, match="t3_stopped"):
                    live.checkpoint()
                live.interrupt()
                assert server.interrupted == [{"threadId": server.thread, "runId": server.run}]


def test_preflight_down_allows_direct_only_before_intent(tmp_path, order, monkeypatch):
    root = tmp_path / "t3"
    root.mkdir()
    record = {"run_nonce": "a" * 32}
    run = placement.run_hash(order.task_id, record["run_nonce"])
    (root / f"{run}.json").write_text(json.dumps(dict(port=1, token=str(root / "token"), project="project")))
    monkeypatch.setattr(t3_backend, "verify", lambda *_: None)
    monkeypatch.setattr(t3_backend.Local, "call", lambda *_a, **_kw: (_ for _ in ()).throw(ConnectionRefusedError()))
    with ExitStack() as stack:
        args = (stack, tmp_path, order, record, None, tmp_path / "stdout")
        assert t3_backend.open_run(*args) is None
        (root / f"{run}.intent").write_text("{}")
        with pytest.raises(placement.PlacementError):
            t3_backend.open_run(*args)


def test_second_launch_directory_cannot_reopen_a_bound_run(tmp_path, order, monkeypatch):
    root = tmp_path / "t3"
    root.mkdir()
    record = {"run_nonce": "a" * 32}
    run = placement.run_hash(order.task_id, record["run_nonce"])
    (root / f"{run}.json").write_text(json.dumps(dict(port=1, token=str(root / "token"), project="project")))
    server = Server()
    monkeypatch.setattr(t3_backend, "verify", lambda *_: None)
    monkeypatch.setattr(t3_backend.Local, "call", lambda self, *args, **kwargs: server.call(*args, **kwargs))
    key = t3_backend.digest(run, "project")[:32]
    t3_backend.launch(server, root / f"{run}.intent", "project", key, order)
    with ExitStack() as stack, pytest.raises(placement.PlacementError):
        t3_backend.open_run(stack, tmp_path, order, record, None, tmp_path / "new" / "stdout")
    assert len(server.started) == 1


def test_default_placed_launch_uses_original_provider(tmp_path, monkeypatch, order):
    order.prompt_file.write_bytes(b"Read the input")
    record = dict(run_nonce="a" * 32, hard_timeout=120, silence_timeout=60, initial_response_timeout=10)
    monkeypatch.setattr(placement.write_boundary, "github_networks", lambda: ("192.0.2.0/24",))
    blobs = placement.launch_blobs(order, record)
    out = tmp_path / "out"
    out.mkdir()
    monkeypatch.setattr(worker.os, "umask", lambda _: 0o077)
    monkeypatch.setattr(checks, "check_model_admission", lambda *_: None)
    monkeypatch.setattr(worker, "_placed_write_start", lambda *_a, **_kw: "a" * 40)
    monkeypatch.setattr(worker, "_finish_placed_write", lambda *_: None)
    monkeypatch.setattr(worker, "_push_gate_refusal", lambda _: None)
    monkeypatch.setattr(worker, "_placed_write_invocation", lambda invocation, _: invocation)
    monkeypatch.setattr(worker.scratch, "start", lambda *_: None)
    monkeypatch.setattr(worker, "ensure_scratch_root", lambda: tmp_path)
    monkeypatch.setattr(worker, "_build_invocation", lambda *_a, **_kw: Invocation(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"],
        b"actual provider input", dict(os.environ), None))
    monkeypatch.setattr(t3_backend.Local, "call", lambda *_a, **_kw: pytest.fail("contacted T3"))
    assert worker.run_placed_provider(task_id=order.task_id, run_nonce=record["run_nonce"], launch_number=1,
                                      worktree=order.worktree, run_dir=out, peer_state=tmp_path, blobs=blobs) == 0
    assert (out / "stdout").read_bytes() == b"actual provider input"
    assert not (out / ".task" / "t3.json").exists()

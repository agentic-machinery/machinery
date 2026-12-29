"""Opt-in T3 Code v0.1.18 bridge for one placed Claude or Codex launch.

The provider process stays in the placement unit. ACP can admit it once, see
its messages and stop it. The peer never accepts commands or credentials from T3.
"""

from __future__ import annotations

import json
import os
import re
import select
import signal
import socket
import sys
import uuid
from contextlib import ExitStack, suppress
from pathlib import Path

from lu_machinery.common import json_depth
from lu_machinery.dispatcher import placement_base as placement
from lu_machinery.dispatcher.types import Invocation, TaskSpec
from lu_machinery.fleet_comms.t3_worker_feed import _UNAVAILABLE, Local, digest
from lu_machinery.secret_redactor import redact_text

_INSTANCE = "acpRegistry_dispatch"
_TIMEOUT = 10  # not-a-parameter: bound the local handshake and socket writes
_MAX_LINE = 1 << 20  # not-a-parameter: cap a single private stream event


def verify(spec: TaskSpec, invocation: Invocation, record: dict) -> None:
    """Check the admitted, unwrapped invocation before the reader boundary rewrites argv."""
    argv = invocation.argv
    if spec.agent == "codex":
        from lu_machinery.agent_runtime import codex_accounts

        if not spec.codex_account or codex_accounts.codex_account_of_environment(invocation.env) != spec.codex_account:
            raise placement.PlacementError("t3_account_mismatch")
        codex_accounts.require_usable_codex_login(spec.codex_account, invocation.env)
        flag = "-m"
    elif spec.agent == "claude":
        # Only the labelled route has a verified receipt and the final exec guard.
        receipt = record.get("claude_account_auth", {})
        if (not spec.claude_account or receipt.get("label") != spec.claude_account
                or receipt.get("verified") is not True):
            raise placement.PlacementError("t3_account_unverified")
        flag = "--model"
    else:
        raise placement.PlacementError("t3_provider_unsupported")
    if argv.count(flag) != 1 or argv[argv.index(flag) + 1:][:1] != [spec.model]:
        raise placement.PlacementError("t3_model_mismatch")


def launch(client: Local, path: Path, project: str, key: str, spec: TaskSpec) -> tuple[str, str]:
    """The exclusive write admits one POST. Recovery only reads in the same MCP session."""
    target = dict(projectId=project, clientRequestId=key)
    selection = dict(instanceId=_INSTANCE, model=spec.model)
    intent = {**target, "modelSelection": selection}
    receipt = None
    try:
        placement._write_json(path, intent, root=path.parent, exclusive=True)
    except FileExistsError:
        if placement._read_json(path) != intent:
            raise placement.PlacementError("t3_intent_mismatch") from None
    else:
        title = f"{spec.agent} · {spec.mode} · {key[:6]}"
        # Never copy the dispatch envelope, credentials or private inputs to T3.
        with suppress(_UNAVAILABLE):
            receipt = client.call("launch", **intent, title=title, message=f"Dispatch {key}")
    try:
        page = client.call("list", **target)
        row, = page["threads"]
        thread, run = row["threadId"], row["latestRunId"]
        if (page["total"] != 1 or row["projectId"] != project or row["creationSource"] != "mcp"
                or row["providerInstanceId"] != _INSTANCE or row["model"] != spec.model
                or not re.fullmatch(r"mcp:launch:[a-f0-9]{64}", thread) or not isinstance(run, str) or not run):
            raise ValueError
        if receipt is not None and (receipt["projectId"] != project or receipt["modelSelection"] != selection
                                    or receipt["threadId"] != thread or receipt["runId"] != run):
            raise ValueError
    except _UNAVAILABLE:
        raise placement.PlacementError("t3_launch_unconfirmed") from None
    binding = path.with_suffix(".bound")
    ids = dict(threadId=thread, runId=run)
    try:
        placement._write_json(binding, ids, root=path.parent, exclusive=True)
    except FileExistsError:
        if placement._read_json(binding) != ids:
            raise placement.PlacementError("t3_binding_changed") from None
    return thread, run


def _wire(data: dict) -> bytes:
    return json.dumps(data).encode() + b"\n"


def _terminate(signum, frame) -> None:
    # Unwind the worker's existing child cleanup and exact-run interrupt on a unit stop.
    raise SystemExit(128 + signum)


def _socket_path(root: Path, key: str, stack: ExitStack) -> str:
    # The placement state directory can exceed the Linux sockaddr_un limit.
    directory = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    stack.callback(os.close, directory)
    return f"/proc/self/fd/{directory}/{key}"


def _messages(event: dict):
    if event.get("type") == "assistant":
        for block in event["message"]["content"]:
            if block["type"] == "text":
                yield block["text"]
            elif block["type"] == "tool_use":
                yield f"\nTool: {block['name']}\n"
    elif event.get("type") == "item.completed":
        item = event["item"]
        if item["type"] == "agent_message":
            yield item["text"]
        elif item["type"] in ("command_execution", "mcp_tool_call", "file_change"):
            yield f"\n{item['type']}\n"


class Conversation:
    def __init__(self, client: Local, thread: str, run: str, connection: socket.socket, stream):
        self.client = client
        self.thread = thread
        self.run = run
        self.connection = connection
        self.stream = stream
        self.finished = False

    def checkpoint(self) -> None:
        if select.select([self.connection], [], [], 0)[0]:
            raise placement.PlacementError("t3_stopped")
        while line := self.stream.readline(_MAX_LINE):
            if not line.endswith(b"\n"):
                if len(line) == _MAX_LINE:
                    raise placement.PlacementError("t3_event_too_large")
                self.stream.seek(-len(line), os.SEEK_CUR)
                return
            for text in _messages(json_depth.loads(line, max_depth=64)):
                self.connection.sendall(_wire({"text": redact_text(text)}))

    def finish(self, status: int) -> None:
        self.checkpoint()
        self.connection.sendall(_wire({"stopReason": "end_turn" if status == 0 else "cancelled"}))
        self.finished = True

    def interrupt(self) -> None:
        if not self.finished:
            with suppress(_UNAVAILABLE):
                self.client.call("interrupt", threadId=self.thread, runId=self.run)


def open_run(stack: ExitStack, peer: Path, spec: TaskSpec, record: dict,
             invocation: Invocation, stdout: Path) -> Conversation | None:
    """A trusted, per-order file opts in. A failed preflight alone may select direct."""
    run = placement.run_hash(spec.task_id, record["run_nonce"])
    root = peer / "t3"
    # Placement retries use different output directories. Keep the decision above all of them.
    intent = root / f"{run}.intent"
    try:
        settings = placement._read_json(root / f"{run}.json")
    except FileNotFoundError:
        if intent.exists():
            raise placement.PlacementError("t3_settings_lost") from None
        return None
    verify(spec, invocation, record)
    client = Local(settings["port"], Path(settings["token"]), settings["project"], _TIMEOUT)
    key = digest(run, str(settings["project"]))[:32]
    if intent.exists():
        # A previous supervisor may have admitted the provider before losing its reply.
        launch(client, intent, client.project, key, spec)
        raise placement.PlacementError("t3_already_reserved")
    direct = root / f"{run}.direct"
    if direct.exists():
        return None
    try:
        client.call("list", projectId=client.project, limit=1)
    except (ConnectionError, TimeoutError):
        placement._write_json(direct, {"backend": "direct"}, root=root, exclusive=True)
        return None
    listener = stack.enter_context(socket.socket(socket.AF_UNIX))
    listener.settimeout(_TIMEOUT)
    address = root / key
    listener.bind(_socket_path(root, key, stack))
    stack.callback(address.unlink, missing_ok=True)
    listener.listen(1)
    thread, number = launch(client, intent, client.project, key, spec)
    connection = stack.enter_context(listener.accept()[0])
    connection.settimeout(_TIMEOUT)
    if connection.recv(256) != thread.encode():
        raise placement.PlacementError("t3_wrong_thread")
    placement._write_json(root / f"{run}.started", {"threadId": thread, "runId": number}, root=root, exclusive=True)
    live = Conversation(client, thread, number, connection, stack.enter_context(stdout.open("rb")))
    stack.callback(signal.signal, signal.SIGTERM, signal.signal(signal.SIGTERM, _terminate))
    stack.callback(live.interrupt)
    live.checkpoint()
    return live


def _emit(**fields) -> None:
    sys.stdout.buffer.write(_wire({"jsonrpc": "2.0", **fields}))
    sys.stdout.buffer.flush()


def _prompt(root: Path, request: dict) -> None:
    params = request["params"]
    session = params["sessionId"]
    text = "\n".join(part["text"] for part in params["prompt"] if part["type"] == "text")
    key, = re.findall(r"\bDispatch ([a-f0-9]{32})\b", text)
    with ExitStack() as stack, socket.socket(socket.AF_UNIX) as link:
        link.connect(_socket_path(root, key, stack))
        link.sendall(os.environ["T3CODE_THREAD_ID"].encode())
        with link.makefile("rb", buffering=0) as stream:
            while True:
                ready, _, _ = select.select([sys.stdin.buffer, link], [], [])
                if sys.stdin.buffer in ready:
                    line = sys.stdin.buffer.readline()
                    if not line or json_depth.loads(line, max_depth=64)["method"] == "session/cancel":
                        break
                if link in ready:
                    line = stream.readline(_MAX_LINE)
                    if not line:
                        break
                    reply = json_depth.loads(line, max_depth=64)
                    if "stopReason" in reply:
                        _emit(id=request["id"], result=reply)
                        return
                    update = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply["text"]}}
                    _emit(method="session/update", params={"sessionId": session, "update": update})
    _emit(id=request["id"], result={"stopReason": "cancelled"})


def acp(root: Path) -> None:
    """One prompt per process. A follow-up cannot launch another provider."""
    for line in sys.stdin.buffer:
        request = json_depth.loads(line, max_depth=64)
        if "id" not in request:
            continue
        method = request["method"]
        if method == "initialize":
            result = {"protocolVersion": 1, "agentCapabilities": {}}
        elif method == "session/new":
            result = {"sessionId": uuid.uuid4().hex}
        elif method == "session/prompt":
            try:
                _prompt(root, request)
            except _UNAVAILABLE:
                _emit(id=request["id"], error={"code": -32603, "message": "Dispatch unavailable"})
            return
        else:
            _emit(id=request["id"], error={"code": -32601, "message": "Unsupported method"})
            continue
        _emit(id=request["id"], result=result)


if __name__ == "__main__":
    acp(Path(sys.argv[1]))

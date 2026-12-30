"""Show a placed Claude or Codex run as a conversation in T3 Code v0.1.18, and take its Stop.

The dispatcher starts, watches and settles the provider exactly as without T3 Code. T3 Code starts
this module once more as an ACP program. That connector reads the run's own files, so losing T3
Code, or an answer from it, cannot start, delay, end or double a worker. Only a Stop that T3 Code
has recorded travels back, as one file that the run's supervisor looks for. A worker's words are shown
only for a run with a public data class in a project that the settings name. Every other run shows its state alone.

The connector holds the memory of one process for each worker.
"""

from __future__ import annotations

import base64
import contextlib
import fnmatch
import hashlib
import json
import os
import re
import select
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lu_machinery.common import json_depth
from lu_machinery.dispatcher import placement_base as placement
from lu_machinery.secret_redactor import redact_text

if TYPE_CHECKING:
    from lu_machinery.dispatcher.types import Invocation, TaskSpec

INSTANCE = "acpRegistry_dispatch"
_MODEL_FLAG = {"claude": "--model", "codex": "-m"}
_KEY = r"([0-9a-f]{24})-([1-9][0-9]{0,3})"  # a run's hash and its launch number
_DEPTH = 64  # not-a-parameter: parser bound for nested provider and ACP events
_CALL_S = 10  # not-a-parameter: bound one local request to T3 Code
_RETRY_S = 10  # not-a-parameter: pause before a lost launch is asked for again
_POLL_S = 1.0  # not-a-parameter: how often the connector looks for new output
_STOP_ANSWER_S = 7.0  # not-a-parameter: T3 Code v0.1.18 gives an ACP agent 10 seconds to confirm a Stop
_ITEMS = 100  # not-a-parameter: the largest page that T3 Code v0.1.18 returns
_PAGES = 50  # not-a-parameter: ends a search for a Stop if T3 Code never says that a page is the last
_LINE_BYTES = 1 << 20  # not-a-parameter: longest provider event that is shown
_SAID = 4096  # not-a-parameter: how much of the earlier words is searched together with the next ones for a secret
_PIECES = 100  # not-a-parameter: and into how many pieces a secret may be cut
_PROMPT = 400  # not-a-parameter: enough of a message's text to know it again in the prompt
_NOTE = "This conversation shows a running worker. Messages do not reach it. Stop ends it.\n\n"
_SILENT = "This conversation shows only the state of a running worker. Messages do not reach it. Stop ends it.\n\n"
_UNSUPPORTED = {"code": -32601, "message": "Unsupported method"}
_ENDED = "This worker has ended. The dispatcher has its result."
_NOBODY = "No running worker belongs to this conversation. The dispatcher has the results."
_WITHHELD = "(Not shown: together with the words before it this could be a secret.)\n\n"


class Stopped(Exception):
    """The run was stopped in the app."""


# --- The run's supervisor ---


def _settings(root: Path) -> dict[str, Any] | None:
    try:
        settings = placement._read_json(root / "settings.json")
        port, tasks = settings["port"], settings["tasks"]
        if type(port) is not int or not isinstance(tasks, list) or not all(isinstance(t, str) for t in tasks):
            raise ValueError
        words = settings.get("words", [])
        if not isinstance(words, list) or not all(isinstance(origin, str) for origin in words):
            raise ValueError
        return dict(port=port, tasks=tasks, token=Path(settings["token"]), project=str(settings["project"]), words=words)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, LookupError, TypeError, RecursionError):
        # A view that is wrongly set up must never keep an order from starting.
        print("t3: unreadable settings, no conversation", file=sys.stderr)
        return None


def _same_model(agent: str, ordered: str, started: str) -> bool:
    """An advised Claude run starts with the catalog name of its ordered alias, so compare the catalog names."""
    if started == ordered:
        return True
    if agent != "claude":
        return False
    from lu_machinery.dispatcher.providers.claude import model_id

    # What follows the name, as in ``haiku[1m]``, sets the context size and has to stay.
    return model_id(ordered) is not None and (model_id(ordered), ordered.partition("[")[1:]) == (
        model_id(started), started.partition("[")[1:])


def _default_claude_login(env: Mapping[str, str]) -> bool:
    """Whether Claude would use the host's own login. The dispatcher does not probe it, so it leaves no receipt."""
    from lu_machinery.agent_runtime import attempt_boundary, codex_accounts

    home = Path.home()
    if any(env.get(name) for name in attempt_boundary._CLAUDE_AMBIENT_AUTH_ENV):
        return False  # each of these wins over a login
    login = home / ".claude"
    own = [login / ".credentials.json"]
    with contextlib.suppress(ValueError):  # without a recorded owner there is no shared view of the login
        owner = attempt_boundary._claude_config_account_uuid(home / ".claude.json")
        own.append(login / codex_accounts._access_name(owner or "") / ".credentials.json")
    used = Path(env.get("CLAUDE_CONFIG_DIR") or Path(env.get("HOME") or home) / ".claude") / ".credentials.json"
    return used.resolve() in [path.resolve() for path in own]


def verify(spec: TaskSpec, invocation: Invocation, record: dict[str, Any]) -> None:
    """Refuse a start whose sign-in or model is not the ordered one. Takes the launch before a sandbox wraps it."""
    argv, flag = invocation.argv, _MODEL_FLAG[spec.agent]
    if argv.count(flag) != 1 or not _same_model(spec.agent, spec.model, "".join(argv[argv.index(flag) + 1:][:1])):
        raise placement.PlacementError("t3_model_mismatch")
    if spec.agent == "codex":
        from lu_machinery.agent_runtime import codex_accounts

        ordered = spec.codex_account or codex_accounts.DEFAULT_CODEX_ACCOUNT
        if codex_accounts.codex_account_of_environment(invocation.env) != ordered:
            raise placement.PlacementError("t3_account_mismatch")
        return
    from lu_machinery.agent_runtime.attempt_boundary import DEFAULT_CLAUDE_ACCOUNT

    if spec.claude_account in (None, DEFAULT_CLAUDE_ACCOUNT):
        proved = _default_claude_login(invocation.env)
    else:
        receipt = record.get("claude_account_auth") or {}
        proved = receipt.get("label") == spec.claude_account and receipt.get("verified") is True
    if not proved:
        raise placement.PlacementError("t3_account_mismatch")


def _words_allowed(run: Path, spec: TaskSpec, settings: dict[str, Any]) -> bool:
    """Whether the worker's words may stand in the app. Everything that is not known to be allowed is refused.

    The run has to state a public data class, and its project, by the origin that the dispatcher recorded, has to be in
    the settings' list. A run with a staged input or a session of an earlier run shows its state only.
    """
    try:
        origin = placement._read_json(run / "run.json")["origin_url"]
        staged = placement._read_json(run / "inputs" / "data" / "spec").get("staged_inputs")
    except (OSError, ValueError, LookupError, RecursionError):
        return False
    return (origin in settings["words"] and not staged and "continuation" not in spec.options
            and str(spec.options.get("data_class")).startswith("public-"))


def _thread_of(token: str, key: str) -> str:
    """The ID that T3 Code v0.1.18 gives the conversation of this client and key: ``launchCommandId`` in its source.

    Known before T3 Code is asked, so no answer of T3 Code can put the worker into another conversation.
    """
    claims = token.strip().partition(".")[0]
    session = json_depth.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)), max_depth=_DEPTH)["sid"]
    if not isinstance(session, str) or not session:
        raise ValueError("no session")
    named = json.dumps([f"client:{session}", key], separators=(",", ":"))
    return f"mcp:launch:{hashlib.sha256(named.encode()).hexdigest()}"


class Conversation:
    """The supervisor's side: ask for the conversation beside the running provider, and look for a Stop."""

    def __init__(self, root: Path, key: str, thread: str, spec: TaskSpec, settings: dict[str, Any]) -> None:
        self.stop_file, self.thread = root / f"{key}.stop", thread
        self.ended = threading.Event()
        self.arguments = dict(
            projectId=settings["project"], clientRequestId=key, title=f"{spec.agent} · {spec.mode} · {key[:6]}",
            modelSelection=dict(instanceId=INSTANCE, model=spec.model), message=f"Dispatch {key}",
            workspaceStrategy=dict(type="root"),  # else T3 Code v0.1.18 makes a worktree for each conversation
        )
        self.settings = settings
        threading.Thread(target=self._launch, name="t3-conversation", daemon=True).start()

    def _launch(self) -> None:
        # Imported here: the connector shares this module and must stay small.
        from lu_machinery.fleet_comms.t3_worker_feed import _UNAVAILABLE, Local

        client = Local(self.settings["port"], self.settings["token"], self.settings["project"], _CALL_S)
        target = {name: self.arguments[name] for name in ("projectId", "clientRequestId")}
        while not self.ended.is_set():
            with contextlib.suppress(*_UNAVAILABLE):
                # T3 Code derives the conversation from this client and the key, so asking again finds the first one.
                client.call("launch", **self.arguments)
                # An answer alone does not prove it. Read back that this key has one conversation, and that it is ours.
                item, = [row for old in (False, True) for row in client.call("list", **target, archived=old)["threads"]]
                if (item["threadId"], item["providerInstanceId"], item["projectId"]) == (
                        self.thread, INSTANCE, target["projectId"]):
                    return
            self.ended.wait(_RETRY_S)

    def checkpoint(self) -> None:
        if self.stop_file.exists():
            raise Stopped

    def close(self) -> None:
        self.ended.set()


def open_run(peer: Path, spec: TaskSpec, record: dict[str, Any], number: int,
             invocation: Invocation) -> Conversation | None:
    """A conversation for this launch if the settings name its order. Without the settings nothing changes."""
    root = peer / "t3"
    settings = _settings(root)
    if (settings is None or spec.agent not in _MODEL_FLAG
            or not any(fnmatch.fnmatchcase(spec.task_id, pattern) for pattern in settings["tasks"])):
        return None
    verify(spec, invocation, record)
    h = placement.run_hash(spec.task_id, record["run_nonce"])
    key = f"{h}-{number}"
    with contextlib.suppress(OSError):
        for old in root.iterdir():
            if (match := re.match(_KEY + r"\.", old.name)) and not (peer / "runs" / match[1]).exists():
                old.unlink(missing_ok=True)  # the run was released
    if _words_allowed(peer / "runs" / h, spec, settings):
        with contextlib.suppress(OSError):  # without this file the connector shows the state only
            (root / f"{key}.words").touch(mode=0o600)
    try:
        thread = _thread_of(settings["token"].read_text(), key)
        # The connector finds its worker by this file alone, never by what somebody typed.
        placement._write_json(root / f"{key}.thread", {"thread": thread}, root=root)
    except (OSError, ValueError, LookupError, TypeError, RecursionError):
        print("t3: unreadable access, no conversation", file=sys.stderr)
        return None
    return Conversation(root, key, thread, spec, settings)


# --- The connector, started by T3 Code ---


def _messages(event: object) -> Iterator[tuple[bool, str]]:
    """What one line of the provider's output says, and whether these are its words. Unknown shapes say nothing."""
    if not isinstance(event, dict):
        return
    message, item = event.get("message"), event.get("item")
    if event.get("type") == "assistant" and isinstance(message, dict) and isinstance(message.get("content"), list):
        for block in message["content"]:
            if isinstance(block, dict) and block.get("type") == "text":
                yield True, str(block.get("text"))
            elif isinstance(block, dict) and block.get("type") == "tool_use":
                yield False, f"`{block.get('name')}`"
    elif event.get("type") == "item.completed" and isinstance(item, dict):
        if item.get("type") == "agent_message":
            yield True, str(item.get("text"))
        elif item.get("type") in ("command_execution", "mcp_tool_call", "file_change"):
            yield False, f"`{item['type']}`"


class Worker:
    """One launch as its files show it. Everything here may be read by any number of connectors."""

    def __init__(self, root: Path, key: str, cgroups: Path = Path("/sys/fs/cgroup")) -> None:
        match = re.fullmatch(_KEY, key)
        if match is None:
            raise ValueError("not a launch")
        self.run = root / "runs" / match[1]
        self.launch = self.run / "launches" / match[2]
        self.state = root / "t3" / f"{key}.json"
        self.stop_file = self.state.with_suffix(".stop")
        self.said: list[str] = []  # the last words that the conversation shows
        self.message = -1  # where the newest message stands whose turn was proved
        self.words = self.state.with_suffix(".words").exists()  # the supervisor decided it before the start
        self.cgroups = cgroups

    def claim(self) -> int:
        """How much of the output the conversation has shown, by any connector."""
        if not self.launch.is_dir():
            raise FileNotFoundError(self.launch)
        with contextlib.suppress(FileExistsError):
            placement._write_json(self.state, {"shown": 0, "said": [], "message": -1}, root=self.state.parent,
                                  exclusive=True)
        state = placement._read_json(self.state)
        self.said, self.message = list(state["said"]), int(state["message"])
        return int(state["shown"])

    def save(self, shown: int) -> None:
        """Not synced: after a power loss a message is shown twice."""
        part = self.state.with_suffix(".part")
        part.write_text(json.dumps({"shown": shown, "said": self.said, "message": self.message}))
        part.replace(self.state)

    def _clean(self, spoken: bool, text: str) -> str:
        """The text without secrets. A provider can also cut one into pieces, so look at it after the words before.

        The first pieces are shown by then. Without the last one they are no secret.
        """
        clean = redact_text(text) or ""
        if spoken and (words := clean.strip()):
            start = words[:_SAID]
            alone = redact_text(start)
            for first in range(len(self.said)):  # joined to an ordinary word, the start of a secret is not found
                before = "".join(self.said[first:])
                if redact_text(before + start) != f"{redact_text(before)}{alone}":
                    self.said = []
                    return _WITHHELD
            self.said = [*self.said[-_PIECES:], words[-_SAID:]]
            while sum(map(len, self.said)) > _SAID:
                del self.said[0]
        return clean + "\n\n"

    def read(self, shown: int) -> Iterator[tuple[int, str]]:
        """Each new message with the position after it. An unfinished last line waits."""
        if not self.words:
            return
        try:
            stream = (self.launch / "out" / "stdout").open("rb")
        except FileNotFoundError:
            return
        with stream:
            stream.seek(shown)
            while line := stream.readline(_LINE_BYTES):
                text = ""
                if line.endswith(b"\n"):
                    with contextlib.suppress(ValueError, RecursionError):  # the dispatcher judges the stream, not this
                        text = "".join(self._clean(*part) for part in _messages(json_depth.loads(line, max_depth=_DEPTH)))
                elif len(line) < _LINE_BYTES:
                    return
                else:
                    while not line.endswith(b"\n"):
                        if not (line := stream.readline(_LINE_BYTES)):
                            return
                yield stream.tell(), text

    def end(self) -> dict[str, Any] | None:
        """How the run ended, once its unit is proved gone. The seal is written after the main process exits."""
        try:
            cgroup = placement._read_json(self.launch / "gate.json")["cgroup"]
            if (self.cgroups / str(cgroup).lstrip("/")).exists():
                return None
            status = placement._read_json(self.launch / "seal")["exit_status"]
        except FileNotFoundError:
            status = None  # released, or the server restarted under it
        if self.stop_file.exists() or (self.run / "fence").exists():
            return {"result": {"stopReason": "cancelled"}}
        if status == 0:
            return {"result": {"stopReason": "end_turn"}}
        if status is None:
            return _said(_ENDED)
        return {"error": {"code": -32000, "message": f"The worker ended with exit status {status}."}}


def _said(text: str) -> dict[str, Any]:
    return {"say": text, "result": {"stopReason": "end_turn"}}


def _find(root: Path, thread: str) -> str | None:
    """The launch whose conversation this is, as its supervisor noted it before T3 Code was asked."""
    for note in (root / "t3").glob("*.thread"):
        with contextlib.suppress(FileNotFoundError):  # the next start removes the files of released runs
            if re.fullmatch(_KEY, note.stem) and placement._read_json(note).get("thread") == thread:
                return note.stem
    return None


def _read_thread(root: Path, thread: str, **more: Any) -> dict[str, Any]:
    """One page of this conversation, as T3 Code records it."""
    from lu_machinery.fleet_comms.t3_worker_feed import _UNAVAILABLE, Local

    settings = _settings(root / "t3")
    if settings is None:
        raise RuntimeError("no settings")
    client = Local(settings["port"], settings["token"], settings["project"], 2)  # not-a-parameter: part of those 10 seconds
    try:
        page = client.call("read", threadId=thread, view="activity", limit=_ITEMS, maxCharsPerItem=_PROMPT, **more)
    except _UNAVAILABLE as exc:
        raise RuntimeError("no answer from T3 Code") from exc
    if page["thread"]["threadId"] != thread:
        raise RuntimeError("an answer about another conversation")
    return page


def _turn(root: Path, thread: str, prompt: str, worker: Worker) -> str | None:
    """The turn that this prompt belongs to, or None if T3 Code's answer does not prove one.

    A prompt does not name its turn. So the newest message of the turn that T3 Code calls active has to stand in the
    prompt, and to come after the last one that did. An answer that is late, or about another turn, fails one of both.
    """
    with contextlib.suppress(RuntimeError, LookupError, TypeError, AttributeError):
        page = _read_thread(root, thread)
        run = page["thread"]["activeRunId"]
        message = [item for item in page["items"] if item["type"] in ("user_message", "notification")
                   and item["runId"] == run and item["sourceThreadId"] == thread][-1]
        # T3 Code puts a line of its own before what it says to a provider after a restart.
        text = (message["text"].partition("\n")[2] if message["type"] == "notification" else message["text"]).strip()
        if isinstance(run, str) and text and text in prompt and message["position"] > worker.message:
            worker.message = int(message["position"])
            return run
    return None


def _stop_recorded(root: Path, thread: str, run: str | None) -> bool:
    """Whether T3 Code recorded a Stop of this turn. It also cancels a turn to restart it with a typed message.

    It records only a Stop, before it cancels. The record can be older than the newest page, so read back to the start
    of the conversation. The turn is known before the cancel, so an answer about another one proves nothing.
    """
    if run is None:
        raise RuntimeError("the turn is not proved")
    before: dict[str, int] = {}
    for _ in range(_PAGES):
        page = _read_thread(root, thread, **before)
        for item in page["items"]:
            # A retry of the turn cancels the record of an earlier Stop.
            if (item["type"] == "run_interrupt_request" and item["runId"] == run
                    and item["sourceThreadId"] == thread and item["status"] != "cancelled"):
                return True
        if page.get("earlierPosition") is None:
            return False
        before = {"beforePosition": page["earlierPosition"]}
    raise RuntimeError("the conversation has no beginning")


class Connector:
    """ACP on stdin and stdout: any number of prompts, each of which follows this conversation's worker."""

    def __init__(self, root: Path, thread: str, source: int = 0) -> None:
        self.root, self.thread, self.source = root, thread, source
        self.rest = b""
        self.requests: deque[dict[str, Any]] = deque()  # one read can bring a prompt and its Stop together

    def receive(self, timeout: float | None) -> dict[str, Any] | None:
        """The next whole request, if one comes in time. T3 Code closing the pipe ends this program and nothing else."""
        if not self.requests and select.select([self.source], [], [], timeout)[0]:
            data = os.read(self.source, 1 << 16)
            if not data:
                raise EOFError
            *lines, self.rest = (self.rest + data).split(b"\n")
            self.requests.extend(json_depth.loads(line, max_depth=_DEPTH) for line in lines if line.strip())
        return self.requests.popleft() if self.requests else None

    @staticmethod
    def send(**fields: Any) -> None:
        sys.stdout.buffer.write(json.dumps({"jsonrpc": "2.0", **fields}).encode() + b"\n")
        sys.stdout.buffer.flush()

    def say(self, session: str, text: str) -> None:
        update = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}
        self.send(method="session/update", params={"sessionId": session, "update": update})

    def follow(self, session: str, text: str) -> dict[str, Any]:
        key = _find(self.root, self.thread)
        if key is None:
            return _said(_NOBODY)
        worker = Worker(self.root, key)
        try:
            shown = worker.claim()
        except FileNotFoundError:
            return _said(_ENDED)
        run = None
        if worker.end() is None:
            self.say(session, _NOTE if worker.words else _SILENT)
        stopping: float | None = None
        while True:
            # Never after its cancel, which a turn found then could fit by chance.
            if run is None and (run := _turn(self.root, self.thread, text, worker)):
                worker.save(shown)
            outcome = worker.end()  # read before the output, so nothing written before the end is missed
            for position, message in worker.read(shown):
                if message:
                    self.say(session, message)
                shown = position
                worker.save(shown)
            if outcome is not None:
                return outcome
            if stopping is not None and time.monotonic() >= stopping:
                self.say(session, "Stopping. The dispatcher proves the end.")
                return {"result": {"stopReason": "cancelled"}}
            request = self.receive(_POLL_S)
            if request is None:
                continue
            if request.get("method") != "session/cancel":
                if "id" in request:
                    self.send(id=request["id"], error=_UNSUPPORTED)
                continue
            if stopping is not None or (request.get("params") or {}).get("sessionId") != session:
                continue
            if not _stop_recorded(self.root, self.thread, run):
                return {"result": {"stopReason": "cancelled"}}  # a typed message: its own prompt comes next
            worker.stop_file.touch(mode=0o600)
            stopping = time.monotonic() + _STOP_ANSWER_S

    def serve(self) -> None:
        while True:
            request = self.receive(None)
            if request is None or "id" not in request:
                continue
            method, params = request.get("method"), request.get("params") or {}
            answer: dict[str, Any] = {"result": {}}
            if method == "initialize":
                # T3 Code continues a conversation after its own restart only if the agent can load it.
                answer["result"] = {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}
            elif method == "session/new":
                answer["result"] = {"sessionId": uuid.uuid4().hex}
            elif method == "session/prompt":
                session = params["sessionId"]
                text = "\n".join(str(part.get("text", "")) for part in params["prompt"])
                try:
                    answer = self.follow(session, text)
                except (OSError, ValueError, LookupError, TypeError, AttributeError, RuntimeError) as exc:
                    # The worker runs on, so say how to reach it.
                    print(f"t3: {type(exc).__name__}", file=sys.stderr)
                    answer = {"error": {"code": -32603, "message": "This worker cannot be shown or stopped here. "
                                                                   "Use the dispatcher."}}
                if said := answer.pop("say", None):
                    self.say(session, said)
            elif method != "session/load":
                answer = {"error": _UNSUPPORTED}
            self.send(id=request["id"], **answer)


def main() -> None:
    os.umask(0o077)  # T3 Code starts this with its own, and no file here is for others
    try:
        Connector(Path(sys.argv[1]), os.environ["T3CODE_THREAD_ID"]).serve()
    except (EOFError, BrokenPipeError):
        os._exit(0)  # T3 Code is gone. Nothing is left to flush to it.


if __name__ == "__main__":
    main()

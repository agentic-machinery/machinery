"""A placed run shown in T3 Code: the conversation may be lost, late or wrong, the worker may not notice."""

import json
import os
import subprocess
import sys
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from lu_machinery.agent_runtime import codex_accounts
from lu_machinery.dispatcher import hands_ssh, placement, t3_backend, worker
from lu_machinery.dispatcher.types import Invocation, TaskSpec
from lu_machinery.fleet_comms import t3_worker_feed
from lu_machinery.orchestration import dispatch_isolation
from tests.dispatcher.test_hands_ssh import H
from tests.dispatcher.test_hands_ssh import peer as peer
from tests.dispatcher.test_placement_dispatch import MODEL, PEER, TASK
from tests.dispatcher.test_placement_dispatch import world as world
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.wait_helpers import wait_until

THREAD = "mcp:launch:" + "a" * 64
KEY = "b" * 24 + "-1"


def settings(root, port=1, tasks=("*",)):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    (root / "token").write_text("token")
    (root / "settings.json").write_text(json.dumps(
        {"port": port, "token": str(root / "token"), "project": "project", "tasks": list(tasks)}))


# --- The supervisor's side, through dispatch, the peer's entry point and settlement ---


@pytest.mark.usefixtures("configured_roots")
@pytest.mark.parametrize("case", ["off", "other-order", "damaged", "down", "stopped", "lookalike"])
def test_only_a_stop_changes_what_a_run_does_and_how_it_settles(world, tmp_path, monkeypatch, case):
    """Defect class: T3 Code off, down or wrongly set up changes, delays or fails an order; or a provider's own exit
    status and last line pass for a Stop."""
    calls, started = [], []

    def call(self, operation, **args):
        calls.append(operation)
        raise ConnectionRefusedError

    monkeypatch.setattr(t3_worker_feed.Local, "call", call)

    def launch(h, n):
        run, peer_state = world.hands.runs[h], tmp_path / "peer"
        out = peer_state / "out"
        out.mkdir(parents=True)
        shown = peer_state / "t3"
        if case != "off":
            settings(shown, tasks=["another-*"] if case == "other-order" else ["*"])
        if case == "damaged":
            (shown / "settings.json").write_text("{")
        child = SimpleNamespace(pid=None, returncode=None, terminate=lambda: setattr(child, "returncode", -15))
        sandbox = SimpleNamespace(kill=lambda: setattr(child, "returncode", child.returncode or -9))

        def wait(timeout):
            if case == "stopped":
                (shown / f"{h}-{n}.stop").touch()
            child.wait = lambda timeout: setattr(child, "returncode", child.returncode or (126 if case == "lookalike" else 0))
            raise subprocess.TimeoutExpired("stand-in", timeout)

        def popen(argv, *, stderr, env, **kwargs):
            started.append((argv, env))
            if case == "lookalike":
                stderr.write(worker._PLACED_STOP_LINE)
            return child

        child.wait = wait
        with monkeypatch.context() as unit:
            unit.setenv("LU_RUNTIME_TMP_BASE_ROOT", str(peer_state))
            unit.setenv(worker.ownership.TASK_ID_ENV, TASK)
            unit.setattr(worker.os, "umask", lambda _: 0o077)
            unit.setattr(worker, "_build_invocation", lambda *a, **kw: Invocation(["codex", "-m", MODEL], None, {}, None))
            unit.setattr(codex_accounts, "codex_account_of_environment", lambda env: codex_accounts.DEFAULT_CODEX_ACCOUNT)
            unit.setattr(worker.providers, "read_only_refusal", lambda *a: None)
            unit.setattr(worker, "_boundary_invocation", lambda spec, inv, *a, **kw: inv)
            unit.setattr(worker, "psutil", SimpleNamespace(
                Process=lambda pid: SimpleNamespace(children=lambda: [sandbox]), Error=OSError))
            unit.setattr(worker, "subprocess", SimpleNamespace(Popen=popen, TimeoutExpired=subprocess.TimeoutExpired))
            unit.setattr(dispatch_isolation, "own_cgroup_path", lambda: None)
            code = worker.run_placed_provider(
                task_id=TASK, run_nonce=run.nonce, launch_number=n, worktree=world.repo, run_dir=out,
                peer_state=peer_state, blobs={name: bytes(item[2]) for name, item in run.puts.items()})
        assert code == {"stopped": 126, "lookalike": 126}.get(case, 0)
        assert child.returncode == {"stopped": -9, "lookalike": 126}.get(case, 0)
        receipt = {"schema": 1, "task_id": TASK, "mode": "read-only", "launch_id": f"{TASK}:{run.nonce}:{n}",
                   "status": "ran", "canary": {"passed": True},  # its launcher outlives the stopped sandbox
                   "import": {"status": "unchanged"}}
        return placement.FakeProvider(
            {"stdout": b'{"type":"turn.completed"}\n', "final": b'Finished\nchanges: "none"',
             "stderr": (out / "stderr").read_bytes(), "receipt": json.dumps(receipt).encode()}, exit_status=code)

    world.hands.provider = launch
    world.enable()
    code, output = world.dispatch("--server", PEER)
    assert code == 0, output.err
    result = world.supervise()

    argv, env = started[0]
    assert len(started) == 1 and argv == ["codex", "-m", MODEL] and not any("T3" in name for name in env)
    assert result["status"] == {"stopped": "cancelled", "lookalike": "failed"}.get(case, "done"), result["error"]
    assert case != "stopped" or result["error"] == "stopped_in_app"
    if case in ("off", "other-order", "damaged"):
        assert not calls
    else:
        assert set(calls) == {"launch"}


def test_a_lost_answer_repeats_the_same_request_and_no_other(tmp_path, monkeypatch):
    """Defect class: a retry after a lost answer names a new request, so T3 Code opens a second conversation."""
    asked, done = [], threading.Event()

    def call(self, operation, **args):
        asked.append((operation, args))
        if len(asked) < 3:
            raise ConnectionResetError
        done.set()
        return {}

    monkeypatch.setattr(t3_worker_feed.Local, "call", call)
    monkeypatch.setattr(t3_backend, "_RETRY_S", 0.01)
    settings(tmp_path / "t3")
    spec = order(tmp_path)
    monkeypatch.setattr(codex_accounts, "codex_account_of_environment", lambda env: "sub")
    conversation = t3_backend.open_run(tmp_path, spec, {"run_nonce": "c" * 32}, 1,
                                       Invocation(["codex", "-m", spec.model], None, {}, None))
    assert done.wait(5)
    conversation.close()
    assert len(asked) == 3 and all(item == asked[0] for item in asked)
    assert asked[0][1]["clientRequestId"] == placement.run_hash("check", "c" * 32) + "-1"


def order(tmp_path, **changes):
    return replace(TaskSpec("check", "codex", "model", "high", "read-only", tmp_path, tmp_path / "prompt",
                            tmp_path / "final", codex_account="sub"), **changes)


def test_a_start_with_another_model_or_sign_in_is_refused(tmp_path, monkeypatch):
    """Defect class: the conversation names one model or account while the worker runs on another."""
    settings(tmp_path / "t3")
    codex = Invocation(["codex", "-m", "model"], None, {}, None)
    claude = Invocation(["claude", "--model", "model"], None, {}, None)
    login = {"claude_account_auth": {"label": "b", "verified": True}}

    def refused(spec, invocation, record=None):
        with pytest.raises(placement.PlacementError) as error:
            t3_backend.verify(spec, invocation, record or {})
        return error.value.code

    monkeypatch.setattr(codex_accounts, "codex_account_of_environment", lambda env: "sub")
    t3_backend.verify(order(tmp_path), codex, {})
    assert refused(order(tmp_path, model="other"), codex) == "t3_model_mismatch"
    assert refused(order(tmp_path, codex_account="b-sub"), codex) == "t3_account_mismatch"
    second = order(tmp_path, agent="claude", claude_account="b")
    t3_backend.verify(second, claude, login)
    t3_backend.verify(replace(second, claude_account=None), claude, {})
    assert refused(second, claude) == "t3_account_mismatch"
    assert refused(replace(second, claude_account="kk"), claude, login) == "t3_account_mismatch"


def test_files_of_released_runs_go_and_others_stay(tmp_path, monkeypatch):
    """Defect class: the folder grows with every order, or a sweep removes the state of a run that still works."""
    settings(tmp_path / "t3")
    (tmp_path / "runs" / ("b" * 24)).mkdir(parents=True)
    for name in (KEY + ".json", "c" * 24 + "-1.json", "c" * 24 + "-1.stop"):
        (tmp_path / "t3" / name).write_text("{}")
    monkeypatch.setattr(t3_backend, "Conversation", lambda *args: None)
    monkeypatch.setattr(codex_accounts, "codex_account_of_environment", lambda env: "sub")
    t3_backend.open_run(tmp_path, order(tmp_path), {"run_nonce": "c" * 32}, 1,
                        Invocation(["codex", "-m", "model"], None, {}, None))
    assert {path.name for path in (tmp_path / "t3").iterdir()} == {KEY + ".json", "settings.json", "token"}


# --- The connector, as T3 Code starts it ---


class App:
    """T3 Code's side: the ACP program on pipes, and the one MCP question that the program asks."""

    def __init__(self, root):
        self.root, self.programs, self.stop_recorded = root, [], False
        self.launch = root / "runs" / KEY[:24] / "launches" / "1"
        (self.launch / "out").mkdir(parents=True)
        (self.launch / "gate.json").write_text('{"cgroup": "/not/there"}')
        app = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if app.stop_recorded is None:
                    self.wfile.write(b"not HTTP\r\n\r\n")
                    return
                assert request["params"]["name"] == "t3_thread_read"
                kinds = ["user_message", *(["run_interrupt_request"] if app.stop_recorded else [])]
                page = {"thread": {"activeRunId": "run", "latestRunId": "run"},
                        "items": [{"type": kind, "runId": "run"} for kind in kinds]}
                body = json.dumps({"id": 1, "result": {"structuredContent": page}}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        settings(root / "t3", self.server.server_port)

    def output(self, *texts, end="\n"):
        with (self.launch / "out" / "stdout").open("a") as stream:
            for text in texts:
                item = {"type": "agent_message", "text": text}
                stream.write(json.dumps({"type": "item.completed", "item": item}) + end)

    def seal(self, status):
        (self.launch / "seal").write_text(json.dumps({"exit_status": status}))

    def open(self, text, thread=THREAD):
        program = subprocess.Popen([sys.executable, "-m", "lu_machinery.dispatcher.t3_backend", str(self.root)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                   env={**os.environ, "T3CODE_THREAD_ID": thread})
        self.programs.append(program)
        self.send(program, "initialize", {}, 0)
        assert json.loads(program.stdout.readline())["result"]["agentCapabilities"]["loadSession"] is True
        self.prompt(program, text)
        return program

    def prompt(self, program, text):
        self.send(program, "session/prompt", {"sessionId": "s", "prompt": [{"type": "text", "text": text}]}, 1)

    @staticmethod
    def send(program, method, params, number=None):
        request = {"jsonrpc": "2.0", "method": method, "params": params, **({} if number is None else {"id": number})}
        program.stdin.write(json.dumps(request) + "\n")
        program.stdin.flush()

    @staticmethod
    def until(program, text=None):
        """What the program said up to ``text``, or up to the answer of its prompt."""
        said = []
        for line in program.stdout:
            message = json.loads(line)
            if "id" in message:
                return said, message.get("result", message.get("error"))
            said.append(message["params"]["update"]["content"]["text"])
            if text is not None and text in said[-1]:
                return said, None
        raise AssertionError("the program ended")


@pytest.fixture
def app(tmp_path):
    app = App(tmp_path)
    yield app
    app.server.shutdown()
    app.server.server_close()
    for program in app.programs:
        program.kill()
        program.wait()
        program.stdin.close()
        program.stdout.close()


def test_a_killed_program_is_followed_by_one_that_goes_on_where_it_stopped(app):
    """Defect class: after a crash of T3 Code the conversation is empty, repeats itself or belongs to another run."""
    app.launch.joinpath("gate.json").write_text('{"cgroup": "/"}')  # exists: the worker runs
    app.output("one", "two")
    first = app.open(f"Dispatch {KEY}")
    assert "two\n\n" in app.until(first, "two")[0]
    size = (app.launch / "out" / "stdout").stat().st_size
    wait_until(lambda: json.loads((app.root / "t3" / f"{KEY}.json").read_text())["shown"] == size, timeout=5,
               message="the saved position")
    first.kill()
    app.output("three")
    # T3 Code's own words after its restart. They do not name the run.
    second = app.open("Continue where you left off.")
    said, _ = app.until(second, "three")
    assert not {"one\n\n", "two\n\n"} & set(said)
    app.launch.joinpath("gate.json").write_text('{"cgroup": "/not/there"}')
    app.seal(0)
    assert app.until(second)[1] == {"stopReason": "end_turn"}
    # Somebody types the same order into another conversation.
    stranger = app.open(f"Dispatch {KEY}", thread="mcp:launch:" + "f" * 64)
    said, answer = app.until(stranger)
    assert said == [] and "Use the dispatcher" in answer.get("message", "")
    assert not list((app.root / "t3").glob("*.stop"))


def test_only_a_recorded_stop_reaches_the_worker(app):
    """Defect class: a typed message, for which T3 Code also cancels the turn, ends the worker; or a Stop does not;
    or an unreadable answer from T3 Code passes for a Stop or closes the display for good."""
    app.launch.joinpath("gate.json").write_text('{"cgroup": "/"}')
    app.output("works")
    program = app.open(f"Dispatch {KEY}")
    app.until(program, "works")
    app.send(program, "session/cancel", {"sessionId": "s"})
    assert app.until(program)[1] == {"stopReason": "cancelled"}
    stop = app.root / "t3" / f"{KEY}.stop"
    assert not stop.exists()

    app.prompt(program, "please do something else")
    app.until(program, "Messages do not reach it")
    app.stop_recorded = None
    app.send(program, "session/cancel", {"sessionId": "s"})
    assert "Use the dispatcher" in app.until(program)[1]["message"]
    assert not stop.exists()

    app.prompt(program, "go on")
    app.until(program, "Messages do not reach it")
    app.stop_recorded = True
    app.send(program, "session/cancel", {"sessionId": "s"})
    wait_until(stop.exists, timeout=5, message="the Stop")
    app.launch.joinpath("gate.json").write_text('{"cgroup": "/not/there"}')
    app.seal(126)
    assert app.until(program)[1] == {"stopReason": "cancelled"}


def test_the_end_is_shown_only_when_the_unit_is_gone(app):
    """Defect class: the conversation reports an end while commands of the worker still run."""
    app.output("half", end="")
    app.seal(1)
    shown = t3_backend.Worker(app.root, KEY)
    app.launch.joinpath("gate.json").write_text('{"cgroup": "/"}')
    assert shown.end() is None
    app.launch.joinpath("gate.json").write_text('{"cgroup": "/not/there"}')
    assert "exit status 1" in shown.end()["error"]["message"]
    # A line without its end is not read, so it can still be shown whole.
    assert list(shown.read(0)) == []
    app.output("", end="\n")
    assert [text for _, text in shown.read(0)] == [""]


def test_a_large_event_is_left_out_and_a_secret_is_not_shown(app, monkeypatch):
    """Defect class: a large event stops the display for good, or a key in the output leaves in the clear."""
    monkeypatch.setattr(t3_backend, "_LINE_BYTES", 300)
    secret = "ghp_" + "A1b2" * 9
    app.output("x" * 1000, f"token {secret}", "after")
    texts = [text for _, text in t3_backend.Worker(app.root, KEY).read(0)]
    assert len(texts) == 3 and texts[0] == "" and texts[2] == "after\n\n"
    assert secret not in texts[1] and texts[1].startswith("token ")


# --- Main learns of the conversation, so the worker view leaves the run out ---


def test_check_names_the_launches_that_a_conversation_shows(peer, monkeypatch):
    """Defect class: main cannot tell such a run from another and shows it a second time."""
    assert peer.launch(1, inputs={"prompt": b"p"})["ok"]
    hands = object.__new__(hands_ssh.SshHands)
    monkeypatch.setattr(hands, "_call", lambda verb, fields: peer.call(verb, **fields))
    assert "conversations" not in peer.call("check", h=H)[0] and not hands.check(H).conversations
    folder = peer.host.root / "t3"
    folder.mkdir()
    (folder / f"{H}-1.json").write_text("{}")
    assert hands.check(H).conversations == {1}

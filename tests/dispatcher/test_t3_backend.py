"""A placed run shown in T3 Code: the conversation may be lost, late or wrong, the worker may not notice."""

import base64
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from lu_machinery.agent_runtime import codex_accounts
from lu_machinery.dispatcher import checks, hands_ssh, placement, t3_backend, worker
from lu_machinery.dispatcher.types import Invocation, TaskSpec
from lu_machinery.fleet_comms import t3_worker_feed
from lu_machinery.orchestration import dispatch_isolation
from tests.dispatcher.test_core_admission import api_key_budget_binding as api_key_budget_binding
from tests.dispatcher.test_hands_ssh import H
from tests.dispatcher.test_hands_ssh import peer as peer
from tests.dispatcher.test_placement_dispatch import MODEL, PEER, TASK
from tests.dispatcher.test_placement_dispatch import world as world
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.wait_helpers import wait_until

THREAD = "mcp:launch:" + "a" * 64
KEY = "b" * 24 + "-1"


def own_thread(key):
    """The conversation that T3 Code v0.1.18 opened for a client and key in the trials, written out by hand."""
    return "mcp:launch:" + hashlib.sha256(f'["client:session","{key}"]'.encode()).hexdigest()


def settings(root, port=1, tasks=("*",), **more):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    claims = base64.urlsafe_b64encode(b'{"sid":"session","scopes":[]}').decode().rstrip("=")
    (root / "token").write_text(f"{claims}.signature\n")
    (root / "settings.json").write_text(json.dumps(
        {"port": port, "token": str(root / "token"), "project": "project", "tasks": list(tasks), **more}))


# --- The supervisor's side, through dispatch, the peer's entry point and settlement ---


@pytest.mark.usefixtures("configured_roots")
@pytest.mark.parametrize("case", ["off", "other-order", "damaged", "down", "stopped", "stopped-early", "stopped-large",
                                  "stopped-full-disk", "lookalike"])
def test_only_a_stop_changes_what_a_run_does_and_how_it_settles(world, tmp_path, monkeypatch, case):
    """Defect class: T3 Code off, down or wrongly set up changes, delays or fails an order; or a provider's own exit
    status and last line pass for a Stop; or a stopped run without a receipt, with a large output or on a full disk has failed."""
    calls, started, stopped = [], [], case.startswith("stopped")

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
            if stopped:
                (shown / f"{h}-{n}.stop").touch()
            child.wait = lambda timeout: setattr(child, "returncode", child.returncode or (126 if case == "lookalike" else 0))
            raise subprocess.TimeoutExpired("stand-in", timeout)

        def popen(argv, *, stderr, env, **kwargs):
            started.append((argv, env))
            if case == "lookalike":
                stderr.write(b"\nt3_stopped\n")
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
        assert code == (126 if stopped or case == "lookalike" else 0)
        assert child.returncode == (-9 if stopped else code)
        assert (peer_state / "t3").exists() is (case != "off")
        receipt = {"schema": 1, "task_id": TASK, "mode": "read-only", "launch_id": f"{TASK}:{run.nonce}:{n}",
                   "status": "ran", "canary": {"passed": True},  # its launcher outlives the stopped sandbox
                   "import": {"status": "unchanged"}}
        files = {"stdout": b'{"type":"turn.completed"}\n', "final": b'Finished\nchanges: "none"',
                 "stderr": (out / "stderr").read_bytes(), "receipt": json.dumps(receipt).encode()}
        if case == "stopped-early":
            files = {"stdout": b"", "stderr": files["stderr"]}
        elif case == "stopped-large":
            files["stdout"] = b"x" * 1001
        # What a command of the worker leaves in the output after a Stop changes nothing.
        elif stopped:
            files["stderr"] += b"\nlate words\n"
        return placement.FakeProvider(files, exit_status=code, stopped_in_app=stopped)

    world.hands.provider = launch
    config = world.enable()
    if case == "stopped-large":
        limits = json.loads(config.read_text())
        limits["settings"]["parser_input_bytes"] = 1000
        config.write_text(json.dumps(limits))
    code, output = world.dispatch("--server", PEER)
    assert code == 0, output.err
    if case == "stopped-full-disk":  # after the start, which needs the space
        full = SimpleNamespace(disk_usage=lambda _: SimpleNamespace(free=0), **{
            name: getattr(shutil, name) for name in shutil.__all__ if name != "disk_usage"})
        monkeypatch.setattr(placement, "shutil", full)
    result = world.supervise()

    argv, env = started[0]
    assert len(started) == 1 and argv == ["codex", "-m", MODEL] and not any("T3" in name for name in env)
    assert result["status"] == ("cancelled" if stopped else "failed" if case == "lookalike" else "done"), result["error"]
    assert not stopped or result["error"] == "stopped_in_app"
    assert "t3_conversation" not in result
    if case in ("off", "other-order", "damaged"):
        assert not calls
    else:
        assert set(calls) == {"launch"}


def test_a_stopped_write_worker_does_not_go_on_editing(tmp_path, monkeypatch):
    """Defect class: a Stop ends only the worker's commands. The worker itself edits on for the time that a read-only
    launcher needs for its receipt."""
    tree, peer_state, ended, saved = tmp_path / "checkout", tmp_path / "peer", [], []
    out = peer_state / "out"
    for folder in (tree, out):
        folder.mkdir(parents=True)
    settings(peer_state / "t3")
    request = dict(
        version=1, task_id="check", run_nonce="c" * 32, agent="codex", model=MODEL, mode="workspace-write", recipient=None,
        claude_account=None, codex_account=None, effort=None, provider=None, hard_timeout=600, silence_timeout=300,
        initial_response_timeout=300, options={"placement_github_networks": "192.0.2.0/24"})
    writer = ("import sys, time\n"
              "while True:\n"
              "    print('edit', file=open('edits', 'a'), flush=True)\n"
              "    time.sleep(0.05)\n")

    def call(self, operation, **args):
        wait_until((tree / "edits").exists, timeout=20, message="the first edit")
        (peer_state / "t3" / f"{args['clientRequestId']}.stop").touch()
        raise ConnectionResetError

    end = worker._end_lingering
    monkeypatch.setattr(worker, "_end_lingering", lambda child, spec: (end(child, spec), ended.append(child.returncode)))
    monkeypatch.setattr(worker, "TERMINAL_EXIT_GRACE_S", 5)
    monkeypatch.setattr(t3_worker_feed.Local, "call", call)
    monkeypatch.setattr(codex_accounts, "codex_account_of_environment", lambda env: codex_accounts.DEFAULT_CODEX_ACCOUNT)
    monkeypatch.setattr(checks, "check_model_admission", lambda *a: None)
    monkeypatch.setattr(worker, "_placed_write_start", lambda *a, **k: "a" * 40)
    monkeypatch.setattr(worker, "_push_gate_refusal", lambda spec: None)
    monkeypatch.setattr(worker, "_finish_placed_write", lambda *a: saved.append((tree / "edits").exists()))
    monkeypatch.setattr(worker, "_placed_write_invocation", lambda invocation, tree: invocation)
    monkeypatch.setattr(worker.scratch, "start", lambda *a: None)
    monkeypatch.setattr(worker, "_build_invocation", lambda *a, **k: Invocation(
        [sys.executable, "-c", writer, "-m", MODEL], None, dict(os.environ), None))
    monkeypatch.setenv(worker.ownership.TASK_ID_ENV, "check")
    monkeypatch.setenv("LU_RUNTIME_TMP_BASE_ROOT", str(peer_state))
    monkeypatch.setattr(worker.os, "umask", lambda _: 0o077)
    code = worker.run_placed_provider(
        task_id="check", run_nonce="c" * 32, launch_number=1, worktree=tree, run_dir=out, peer_state=peer_state,
        blobs={"spec": json.dumps(request).encode(), "prompt": b"edit"})
    assert (code, ended, saved) == (126, [-signal.SIGTERM], [True])


def test_the_seal_names_a_stop_only_if_there_was_one(peer):
    """Defect class: main has to believe the worker's own output about a Stop, or a run without T3 Code gets another
    seal than before."""
    seals = []
    for n, stop in ((1, False), (2, True)):
        assert peer.launch(n, inputs={"spec": b"{}"})["ok"]
        if stop:
            (peer.host.root / "t3").mkdir()
            (peer.host.root / "t3" / f"{H}-{n}.stop").touch()
        peer.main_exits(n, 126)
        seals.append(json.loads(peer.call("get", h=H, n=n, name="seal", offset=0, limit=1 << 20)[1]))
    assert "stopped_in_app" not in seals[0] and seals[1].pop("stopped_in_app") is True
    assert set(seals[0]) == set(seals[1])


@pytest.mark.parametrize("second", ["lost", "nowhere", "twice", "another", "foreign"])
def test_a_start_is_repeated_until_one_conversation_is_read_back(tmp_path, monkeypatch, second):
    """Defect class: a retry after a lost answer names a new request, so T3 Code opens a second conversation; or an
    answer passes for a conversation that is not there, is there twice, belongs to another program or is not ours."""
    asked, launches = [], []
    key = placement.run_hash("check", "c" * 32) + "-1"
    row = {"threadId": own_thread(key), "providerInstanceId": t3_backend.INSTANCE, "projectId": "project"}
    wrong = {"nowhere": [], "twice": [row, row], "another": [{**row, "providerInstanceId": "codex"}],
             "foreign": [{**row, "threadId": THREAD}]}

    def call(self, operation, **args):
        asked.append((operation, args))
        # The connector may start before the answer, so it has to find its worker by now.
        assert json.loads((tmp_path / "t3" / f"{key}.thread").read_text()) == {"thread": own_thread(key)}
        if operation == "launch":
            launches.append(args)
            if len(launches) == 1 or (len(launches) == 2 and second == "lost"):
                raise ConnectionResetError
            return {"threadId": THREAD if second == "foreign" and len(launches) < 3 else own_thread(key)}
        if args["archived"]:  # the owner may archive it at once
            return {"threads": [] if len(launches) < 3 else [row]}
        return {"threads": wrong[second] if len(launches) < 3 else []}

    monkeypatch.setattr(t3_worker_feed.Local, "call", call)
    monkeypatch.setattr(t3_backend, "_RETRY_S", 0.01)
    settings(tmp_path / "t3")
    spec = order(tmp_path)
    monkeypatch.setattr(codex_accounts, "codex_account_of_environment", lambda env: "sub")
    conversation = t3_backend.open_run(tmp_path, spec, {"run_nonce": "c" * 32}, 1,
                                       Invocation(["codex", "-m", spec.model], None, {}, None))
    wait_until(lambda: not any(thread.name == "t3-conversation" for thread in threading.enumerate()), timeout=5,
               message="the proof of the conversation")
    conversation.close()
    assert len(launches) == 3 and all(item == launches[0] for item in launches)
    assert {args["clientRequestId"] for _, args in asked} == {key}
    assert json.loads((tmp_path / "t3" / f"{key}.thread").read_text()) == {"thread": own_thread(key)}


@pytest.mark.parametrize("token", [None, "", "no claims", base64.b64encode(b"{}").decode() + ".x",
                                   base64.b64encode(b'{"sid":7}').decode() + ".x", "\udcff"])
def test_without_a_readable_access_there_is_no_conversation(tmp_path, monkeypatch, capsys, token):
    """Defect class: the supervisor cannot know which conversation is its own and opens one all the same, or the order
    does not start."""
    settings(tmp_path / "t3")
    (tmp_path / "t3" / "token").unlink()
    if token is not None:
        (tmp_path / "t3" / "token").write_bytes(token.encode(errors="surrogateescape"))
    monkeypatch.setattr(t3_backend, "Conversation", lambda *args: pytest.fail("a conversation"))
    monkeypatch.setattr(codex_accounts, "codex_account_of_environment", lambda env: "sub")
    assert t3_backend.open_run(tmp_path, order(tmp_path), {"run_nonce": "c" * 32}, 1,
                               Invocation(["codex", "-m", "model"], None, {}, None)) is None
    assert "no conversation" in capsys.readouterr().err
    assert not list((tmp_path / "t3").glob("*.thread"))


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
    assert refused(second, claude) == "t3_account_mismatch"
    assert refused(replace(second, claude_account="kk"), claude, login) == "t3_account_mismatch"


@pytest.mark.usefixtures("configured_roots")
@pytest.mark.parametrize(("agent", "model", "options"), [
    ("claude", "haiku", {"advisor": "opus"}), ("claude", "haiku[1m]", {"advisor": "opus"}), ("claude", "opus", {}),
    ("claude", "claude-opus-5-6", {}), ("codex", MODEL, {}),
])
def test_what_the_dispatcher_really_starts_passes(tmp_path, monkeypatch, api_key_budget_binding, agent, model, options):
    """Defect class: the check compares the model as it is written, so an order with an adviser, which starts with
    the catalog name of its alias, never starts where T3 Code is on."""
    from lu_machinery.dispatcher import providers

    spec = order(tmp_path, agent=agent, model=model, mode="workspace-write", options=options, claude_account="b")
    spec.prompt_file.write_bytes(b"prompt")
    monkeypatch.setattr(codex_accounts, "codex_account_of_environment", lambda env: "sub")
    record = {"claude_account_auth": {"label": "b", "verified": True}}
    invocation = providers.load(agent).build(spec, {})
    assert ("--advisor" in invocation.argv) is bool(options)
    t3_backend.verify(spec, invocation, record)
    for other in ("sonnet", "haiku" if model != "haiku" else "haiku[1m]"):
        with pytest.raises(placement.PlacementError, match="t3_model_mismatch"):
            t3_backend.verify(replace(spec, model=other), invocation, record)


def test_the_default_claude_order_runs_on_the_hosts_own_login(tmp_path, monkeypatch):
    """Defect class: an order without an account name leaves no receipt, so another login or a key passes for it."""
    from lu_machinery.agent_runtime import attempt_boundary

    home, other = tmp_path / "home", tmp_path / "other"
    owner = "01234567-89ab-4def-8123-456789abcdef"
    view = home / ".claude" / codex_accounts._access_name(owner)
    for folder in (view, other):
        folder.mkdir(parents=True)
        (folder / ".credentials.json").write_text("{}")
    (home / ".claude" / ".credentials.json").write_text("{}")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(attempt_boundary, "_claude_config_account_uuid", lambda path: owner)

    def passes(account=None, **env):
        spec = order(tmp_path, agent="claude", claude_account=account)
        code = None
        try:
            t3_backend.verify(spec, Invocation(["claude", "--model", "model"], None, env, None), {})
        except placement.PlacementError as error:
            code = error.code
        assert code in (None, "t3_account_mismatch")
        return code is None

    assert passes() and passes(attempt_boundary.DEFAULT_CLAUDE_ACCOUNT) and passes(HOME=str(home))
    assert passes(CLAUDE_CONFIG_DIR=str(view))
    assert not passes(CLAUDE_CONFIG_DIR=str(other)) and not passes(HOME=str(other))
    assert not any(passes(**{name: "key"}) for name in attempt_boundary._CLAUDE_AMBIENT_AUTH_ENV)


ORIGIN = "https://github.com/example/shown.git"


@pytest.mark.parametrize(("case", "allowed"), [
    ("public class", True), ("no class", False), ("private class", False), ("unknown class", False),
    ("another project", False), ("no list", False), ("staged input", False), ("session of an earlier run", False),
    ("no run record", False), ("damaged run record", False),
])
def test_only_words_that_are_known_to_be_allowed_reach_the_app(app, monkeypatch, case, allowed):
    """Defect class: the text of a run whose project, class or inputs are not cleared for it stands in the app."""
    settings(app.root / "t3", app.server.server_port, **({} if case == "no list" else {"words": [ORIGIN]}))
    monkeypatch.setattr(t3_backend, "Conversation", lambda *args: None)
    monkeypatch.setattr(codex_accounts, "codex_account_of_environment", lambda env: "sub")
    monkeypatch.setattr(t3_backend.placement, "run_hash", lambda *args: KEY[:24])
    run = app.root / "runs" / KEY[:24]
    (run / "inputs" / "data").mkdir(parents=True)
    (run / "run.json").write_text(json.dumps({"origin_url": ORIGIN + "x" * (case == "another project")}))
    (run / "inputs" / "data" / "spec").write_text(json.dumps({"staged_inputs": [{}]} if case == "staged input" else {}))
    if case == "no run record":
        (run / "run.json").unlink()
    if case == "damaged run record":
        (run / "run.json").write_text("{")
    options = {"data_class": {"private class": "private-learner", "unknown class": "other"}.get(case, "public-code")}
    if case == "no class":
        options = {}
    if case == "session of an earlier run":
        options["continuation"] = "{}"
    t3_backend.open_run(app.root, order(app.root, options=options), {"run_nonce": "c" * 32}, 1,
                        Invocation(["codex", "-m", "model"], None, {}, None))
    app.prove(THREAD)  # the start has noted the one that T3 Code would open for it
    app.output("the worker's words")
    app.seal(1)
    app.gate("/")
    program = app.open(f"Dispatch {KEY}")
    said, _ = app.until(program, "Messages do not reach it")
    app.gate("/not/there")
    more, answer = app.until(program)
    text = "".join(said + more)
    assert ("the worker's words" in text) is allowed and ("only the state" in text) is not allowed
    assert "exit status 1" in answer["message"]  # the state is shown for each of them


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
    own = placement.run_hash("check", "c" * 32) + "-1.thread"
    assert {path.name for path in (tmp_path / "t3").iterdir()} == {KEY + ".json", own, "settings.json", "token"}


# --- The connector, as T3 Code starts it ---


class App:
    """T3 Code's side: the ACP program on pipes, and the one MCP question that the program asks."""

    def __init__(self, root):
        self.root, self.programs, self.stop_recorded, self.turn, self.asked = root, [], False, "run", []
        self.items = []
        self.page = lambda args: {"items": [*self.items, *([self.stop(self.turn)] if self.stop_recorded else [])]}
        self.launch = root / "runs" / KEY[:24] / "launches" / "1"
        (self.launch / "out").mkdir(parents=True)
        self.gate("/not/there")
        app = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                app.asked.append(request["params"]["name"])
                if app.stop_recorded is None:
                    self.wfile.write(b"not HTTP\r\n\r\n")
                    return
                assert request["params"]["name"] == "t3_thread_read"
                page = {"thread": {"threadId": THREAD, "activeRunId": app.turn, "latestRunId": app.turn},
                        **app.page(request["params"]["arguments"])}
                body = json.dumps({"id": 1, "result": {"structuredContent": page}}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        (root / "t3").mkdir(mode=0o700)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        settings(root / "t3", self.server.server_port)
        self.prove(THREAD)

    def item(self, kind, run, text=""):
        self.items.append({"type": kind, "runId": run, "sourceThreadId": THREAD, "position": len(self.items),
                           "status": "completed", "text": text})
        return self.items[-1]

    def stop(self, run):
        return {"type": "run_interrupt_request", "runId": run, "sourceThreadId": THREAD, "position": 1000,
                "status": "completed", "text": ""}

    def prove(self, thread):
        """What the supervisor writes before it asks T3 Code for the conversation."""
        placement._write_json(self.root / "t3" / f"{KEY}.thread", {"thread": thread}, root=self.root)

    def output(self, *texts, end="\n"):
        with (self.launch / "out" / "stdout").open("a") as stream:
            for text in texts:
                item = {"type": "agent_message", "text": text}
                stream.write(json.dumps({"type": "item.completed", "item": item}) + end)

    def gate(self, cgroup):
        """The cgroup "/" exists, so the worker runs. Written as the peer writes it, or the connector reads half a file."""
        placement._write_json(self.launch / "gate.json", {"cgroup": cgroup}, root=self.root)

    def seal(self, status):
        placement._write_json(self.launch / "seal", {"exit_status": status}, root=self.root)

    def open(self, text, thread=THREAD):
        program = self.start(thread)
        self.send(program, "initialize", {}, 0)
        assert self.until(program)[1]["agentCapabilities"]["loadSession"] is True
        self.prompt(program, text)
        return program

    def start(self, thread=THREAD, umask=-1):
        program = subprocess.Popen([sys.executable, "-m", "lu_machinery.dispatcher.t3_backend", str(self.root)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, umask=umask,
                                   env={**os.environ, "T3CODE_THREAD_ID": thread})
        limit = threading.Timer(60, program.kill)  # a program that says nothing ends the test, see ``until``
        limit.start()
        self.programs.append((program, limit))
        return program

    def prompt(self, program, text, *, recorded=True):
        """T3 Code records a message first, and puts its own instructions before the text."""
        if recorded:
            self.item("user_message", self.turn, text)
        text = f"<t3_code_instructions>\nTools\n</t3_code_instructions>\n\n{text}"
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
        raise AssertionError(f"the program ended, or said nothing for a minute, before {text or 'its answer'}: {said}")


@pytest.fixture
def app(tmp_path):
    app = App(tmp_path)
    yield app
    app.server.shutdown()
    app.server.server_close()
    for program, limit in app.programs:
        limit.cancel()
        program.kill()
        program.wait(timeout=10)
        program.stdin.close()
        program.stdout.close()


def test_a_killed_program_is_followed_by_one_that_goes_on_where_it_stopped(app):
    """Defect class: after a crash of T3 Code the conversation is empty, repeats itself or belongs to another run."""
    (app.root / "t3" / f"{KEY}.words").touch()
    app.gate("/")  # exists: the worker runs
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
    app.gate("/not/there")
    app.seal(0)
    assert app.until(second)[1] == {"stopReason": "end_turn"}
    # Somebody types the same order into another conversation.
    stranger = app.open(f"Dispatch {KEY}", thread="mcp:launch:" + "f" * 64)
    said, answer = app.until(stranger)
    assert said == [t3_backend._NOBODY] and answer == {"stopReason": "end_turn"}
    assert not list((app.root / "t3").glob("*.stop"))


def test_only_a_recorded_stop_reaches_the_worker(app):
    """Defect class: a typed message, for which T3 Code also cancels the turn, ends the worker; or a Stop does not;
    or an unreadable answer from T3 Code passes for a Stop or closes the display for good."""
    (app.root / "t3" / f"{KEY}.words").touch()
    app.gate("/")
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
    app.send(program, "session/cancel", {"sessionId": "another"})
    app.send(program, "unknown", {}, 7)  # its answer comes after the cancel was read
    assert app.until(program)[1] == t3_backend._UNSUPPORTED
    app.output("goes on")
    app.until(program, "goes on")
    assert not stop.exists()
    app.send(program, "session/cancel", {"sessionId": "s"})
    wait_until(stop.exists, timeout=5, message="the Stop")
    app.gate("/not/there")
    app.seal(126)
    assert app.until(program)[1] == {"stopReason": "cancelled"}


def test_a_stop_is_found_wherever_it_stands_and_only_this_one(app):
    """Defect class: a Stop behind a page of newer items is lost; or a Stop of another conversation, of another run or
    one that a retry took back ends the worker."""
    stop = {"type": "run_interrupt_request", "runId": "run", "status": "completed", "sourceThreadId": THREAD}
    pages = [[{"type": "tool", "runId": "run"}] * 100] * 3

    def recorded(*items, **more):
        history = [*pages, list(items)]

        def page(args):
            number = args.get("beforePosition", 0)
            earlier = number + 1 if number + 1 < len(history) else None
            return {"items": history[number], "earlierPosition": earlier, **more}

        app.page = page
        return t3_backend._stop_recorded(app.root, THREAD, "run")

    assert recorded(stop) is True
    assert recorded() is False
    assert recorded({**stop, "status": "cancelled"}) is False
    assert recorded({**stop, "runId": "an earlier run"}) is False
    assert recorded({**stop, "sourceThreadId": "another"}) is False
    for field in ("sourceThreadId", "status"):  # a shape that this T3 Code does not have proves nothing
        with pytest.raises(LookupError):
            recorded({name: value for name, value in stop.items() if name != field})
    later = {"threadId": THREAD, "activeRunId": "later", "latestRunId": "later"}
    assert recorded({**stop, "runId": "later"}, thread=later) is False
    assert recorded(stop, thread=later) is True  # a message came right after the Stop
    with pytest.raises(RuntimeError, match="not proved"):
        t3_backend._stop_recorded(app.root, THREAD, None)
    with pytest.raises(RuntimeError, match="another conversation"):
        recorded(stop, thread={"threadId": "another", "activeRunId": "run", "latestRunId": "run"})
    with pytest.raises(RuntimeError, match="no beginning"):
        recorded(earlierPosition=0)


def test_files_that_go_while_it_searches_do_not_hide_the_worker(app, monkeypatch):
    """Defect class: the next start removes the files of released runs, and the connector that is just looking for its
    own worker ends with an error."""
    folder, read = app.root / "t3", t3_backend.placement._read_json
    for number in range(20):
        (folder / f"{number:024x}-1.thread").write_text('{"thread": "another"}')

    def late(path):
        if path.name != f"{KEY}.thread":
            path.unlink(missing_ok=True)
        return read(path)

    monkeypatch.setattr(t3_backend.placement, "_read_json", late)
    assert t3_backend._find(app.root, THREAD) == KEY


def test_the_end_is_shown_only_when_the_unit_is_gone(app):
    """Defect class: the conversation reports an end while commands of the worker still run."""
    (app.root / "t3" / f"{KEY}.words").touch()
    app.output("half", end="")
    app.seal(1)
    shown = t3_backend.Worker(app.root, KEY)
    app.gate("/")
    assert shown.end() is None
    app.gate("/not/there")
    assert "exit status 1" in shown.end()["error"]["message"]
    # A line without its end is not read, so it can still be shown whole.
    assert list(shown.read(0)) == []
    app.output("", end="\n")
    assert [text for _, text in shown.read(0)] == [""]


def test_only_the_workers_own_conversation_shows_and_stops_it(app):
    """Defect class: somebody types the launch's key into another conversation, and that one shows and stops the worker;
    or T3 Code restarts before the first prompt was followed, and the running worker passes for ended."""
    (app.root / "t3" / f"{KEY}.words").touch()
    app.gate("/")
    app.output("one")
    app.stop_recorded = True
    stranger = app.open(f"Dispatch {KEY}", thread="mcp:launch:" + "f" * 64)
    app.send(stranger, "session/cancel", {"sessionId": "s"})
    assert app.until(stranger) == ([t3_backend._NOBODY], {"stopReason": "end_turn"})
    assert not list((app.root / "t3").glob("*.stop")) and not (app.root / "t3" / f"{KEY}.json").exists()
    own = app.open("Continue where you left off.")
    assert "one\n\n" in app.until(own, "one")[0]
    app.gate("/not/there")
    app.seal(0)
    assert app.until(own)[1] == {"stopReason": "end_turn"}


def test_a_stop_of_an_earlier_turn_never_ends_the_worker(app):
    """Defect class: T3 Code's first answer to a prompt is late and names an earlier turn, or none. The Stop recorded
    there then passes for one of this turn, and a typed message ends the worker."""
    app.gate("/")
    stop, program = app.root / "t3" / f"{KEY}.stop", app.start()

    def cancel():
        app.send(program, "session/cancel", {"sessionId": "s"})
        return app.until(program)[1]

    def unproved():
        before = len(app.asked)
        wait_until(lambda: len(app.asked) > before + 1, timeout=20, message="the next questions")

    def proved():
        state, newest = app.root / "t3" / f"{KEY}.json", app.items[-1]["position"]
        wait_until(lambda: json.loads(state.read_text())["message"] == newest, timeout=20, message="the proved turn")

    app.prompt(program, "go on")
    wait_until((app.root / "t3" / f"{KEY}.json").exists, timeout=20, message="the first prompt")
    proved()
    assert cancel() == {"stopReason": "cancelled"}  # proved, and nothing recorded: a typed message
    app.items.append(app.stop("run"))
    # The next prompt has other words, the same words, or T3 Code names no turn. The answers still show the first one.
    for words, turn in (("something else", "run"), ("go on", "run"), ("go on", None)):
        app.turn = turn
        app.prompt(program, words, recorded=False)
        unproved()
        assert "Use the dispatcher" in cancel()["message"]
    # A turn that was never proved is newer than the last proved one. Only its words show that it is not this one.
    app.item("user_message", "missed", "first")
    app.items.append(app.stop("missed"))
    app.turn = "missed"
    app.prompt(program, "second", recorded=False)
    unproved()
    assert "Use the dispatcher" in cancel()["message"]
    # First late, then right: the turn is the new one, and the old Stop is not its own.
    app.turn = "run"
    app.prompt(program, "at last", recorded=False)
    unproved()
    app.turn = "later"
    app.item("user_message", "later", "at last")
    proved()
    assert cancel() == {"stopReason": "cancelled"} and not stop.exists()
    # A message that restarts the turn stays in it, and after its own restart T3 Code writes a notice. Both can be stopped.
    app.prompt(program, "more")
    proved()
    assert cancel() == {"stopReason": "cancelled"} and not stop.exists()
    app.turn = "resumed"
    app.item("notification", "resumed", "T3 Code restarted and resumed this turn\nContinue where you left off.")
    app.prompt(program, "Continue where you left off.", recorded=False)
    proved()
    app.stop_recorded = True
    app.send(program, "session/cancel", {"sessionId": "s"})
    wait_until(stop.exists, timeout=5, message="the Stop")


def test_a_stop_that_comes_together_with_its_prompt_is_kept(app):
    """Defect class: one read brings the prompt and the Stop, and the Stop is dropped while the worker edits on."""
    app.gate("/")
    app.stop_recorded = True
    app.item("user_message", "run", f"Dispatch {KEY}")
    program = app.start()
    requests = [{"method": "session/prompt", "id": 1,
                 "params": {"sessionId": "s", "prompt": [{"type": "text", "text": f"Dispatch {KEY}"}]}},
                {"method": "session/cancel", "params": {"sessionId": "s"}}]
    program.stdin.write("".join(json.dumps({"jsonrpc": "2.0", **request}) + "\n" for request in requests))
    program.stdin.flush()
    wait_until((app.root / "t3" / f"{KEY}.stop").exists, timeout=20, message="the Stop")


def test_files_of_the_connector_are_for_nobody_else(app):
    """Defect class: T3 Code runs with a wide umask, and the saved position is readable for others."""
    (app.root / "t3" / f"{KEY}.words").touch()
    app.gate("/")
    app.output("one")
    program = app.start(umask=0o022)
    app.prompt(program, f"Dispatch {KEY}")
    app.until(program, "one")
    state = app.root / "t3" / f"{KEY}.json"
    wait_until(lambda: json.loads(state.read_text())["shown"] > 0, timeout=5, message="the saved position")
    assert state.stat().st_mode & 0o777 == 0o600


def test_a_large_event_is_left_out_and_a_secret_is_not_shown(app, monkeypatch):
    """Defect class: a large event stops the display for good, or a key in the output leaves in the clear."""
    (app.root / "t3" / f"{KEY}.words").touch()
    monkeypatch.setattr(t3_backend, "_LINE_BYTES", 300)
    secret = "ghp_" + "A1b2" * 9
    app.output("x" * 1000, f"token {secret}", "after")
    texts = [text for _, text in t3_backend.Worker(app.root, KEY).read(0)]
    assert len(texts) == 3 and texts[0] == "" and texts[2] == "after\n\n"
    assert secret not in texts[1] and texts[1].startswith("token ")


@pytest.mark.parametrize("pieces", [("ghp_" + "A1b2" * 2, "C3d4" * 7), ("gh", "p_A1b2", "C3d4" * 9)])
def test_a_secret_in_pieces_is_not_shown_whole(app, monkeypatch, pieces):
    """Defect class: a provider cuts a key into pieces, each looks harmless, and all together stand in the app; also
    right after an ordinary word, with a large event between them, or when T3 Code starts another program there. Or
    ordinary words are held back."""
    (app.root / "t3" / f"{KEY}.words").touch()
    monkeypatch.setattr(t3_backend, "_LINE_BYTES", 300)
    *first, last = pieces
    worker_ = t3_backend.Worker(app.root, KEY)
    shown = worker_.claim()
    app.output("I found this", *first, "x" * 1000)
    texts = []
    for position, text in worker_.read(shown):
        texts.append(text)
        shown = position
        worker_.save(shown)
    assert texts == ["I found this\n\n", *(f"{piece}\n\n" for piece in first), ""]
    app.output(last, "Next I run the tests.")
    for reader in (worker_, t3_backend.Worker(app.root, KEY)):
        if reader is not worker_:
            assert reader.claim() == shown
        assert [text for _, text in reader.read(shown)] == [t3_backend._WITHHELD, "Next I run the tests.\n\n"]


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

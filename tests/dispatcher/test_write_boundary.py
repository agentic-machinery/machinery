"""Read-only isolation against real bubblewrap and a disposable primary with one linked worktree."""

import base64
import fcntl
import hashlib
import io
import ipaddress
import json
import os
import shlex
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery import host_context
from lu_machinery.common import test_slots
from lu_machinery.dispatcher import agy_canary, write_boundary
from lu_machinery.ops import page_browser
from tests.dispatcher.test_agy_accounts import account_b as account_b
from tests.dispatcher.test_placement_dispatch import protocol_server as protocol_server
from tests.dispatcher.test_review_attempt import codex_accounts_ab as codex_accounts_ab
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.host_context.conftest import host_layout as host_layout
from tests.ops.test_page_browser import calling
from tests.opsec.test_git_push_scan import push_sandbox  # noqa: F401
from tests.wait_helpers import wait_until

_ALL_DATA_ROOTS = write_boundary._DATA_ROOTS
# One of GitHub's published address ranges; the launcher reads the real ones on the host.
_GITHUB_RANGE = "140.82.112.0/20"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def primary(tmp_path, monkeypatch):
    repo = tmp_path / "primary"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "probe@example.invalid")
    _git(repo, "config", "user.name", "Probe")
    (repo / "a.txt").write_text("primary\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-qm", "init")
    worktree = repo / ".worktrees" / "task"
    _git(repo, "worktree", "add", "-q", str(worktree), "-b", "task")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(tmp_path / "scratch"))
    monkeypatch.delenv(test_slots.DIR_ENV, raising=False)
    # GitHub's published address ranges, which the launcher reads with the host login in production.
    monkeypatch.setattr(write_boundary, "github_networks", lambda: (ipaddress.ip_network(_GITHUB_RANGE),))
    # The test's own scripts and fixtures live below its temporary root, which may be a data root the view
    # empties (/var/tmp): keep that one root visible, every other data root stays emptied.
    monkeypatch.setattr(write_boundary, "_DATA_ROOTS",
                        tuple(root for root in write_boundary._DATA_ROOTS if not tmp_path.resolve().is_relative_to(root)))
    # Without the /var/tmp tmpfs, bubblewrap needs an existing destination on the inherited read-only filesystem.
    monkeypatch.setattr(test_slots, "DEFAULT_SCRATCH_ROOT", tmp_path / "slot-mounts")
    test_slots._default_pool().mkdir(parents=True)
    return repo, worktree, tmp_path / "receipt.json"


def _run(primary, script: str, *extra: str) -> tuple[int, dict]:
    _, worktree, receipt = primary
    code = write_boundary.main([
        "--task-id", "wb-test", "--worktree", str(worktree), "--scratch", str(write_boundary.scratch("wb-test")),
        "--receipt", str(receipt), *extra, "--", "/bin/sh", "-c", script,
    ])
    return code, json.loads(receipt.read_text())


def test_placed_opencode_without_inputs_or_outputs_keeps_an_empty_read_only_task_view(primary, tmp_path):
    """Without any child mounts, masking peer state used to hide the launch directory itself."""
    repo, _, _ = primary
    peer = tmp_path / "hands"
    run = peer / "runs" / ("a" * 24)
    view = run / "launches" / "1" / "out" / ".task"
    view.mkdir(parents=True)
    checkout = run / "checkout"
    _git(repo, "worktree", "add", "-q", "-b", "peer", str(checkout), "HEAD")
    (view / "task.json").write_text(json.dumps({
        "task_id": "wb-test", "agent": "opencode", "mode": "read-only", "run_nonce": "a" * 32,
    }))
    script = (f'view={shlex.quote(str(view))}; test -d "$view" && test "$(stat -c %a "$view")" = 700'
              ' && entries=$(ls -A "$view") && test -z "$entries" && ! touch "$view/new"')
    code, receipt = _run((repo, checkout, view / "receipt.json"), script, "--placement-launch", "1",
                         "--placement-state", str(peer), "--placement-github-network", _GITHUB_RANGE)
    assert code == 0 and receipt["status"] == "ran", receipt


@pytest.mark.parametrize("agent", ["codex", "claude"])
@pytest.mark.parametrize("placed", [False, True])
def test_placed_artifacts_writable_only_inside_own_directory(primary, tmp_path, monkeypatch, agent, placed, configured_roots):
    """Catch missing Claude image access, misplaced artifacts and refused questions in read-only launches."""
    from lu_machinery.agent_runtime.read_only_tmp import create_dispatch_lease
    from lu_machinery.dispatcher import runtime_context
    from lu_machinery.dispatcher.types import Invocation, TaskSpec
    from lu_machinery.fleet_comms import peer_relay

    repo, checkout, _ = primary
    tasks = repo / "batch_state/tasks"
    tasks.mkdir(parents=True)
    view = tasks
    placement = {}
    if placed:
        peer = tmp_path / "hands"
        run = peer / "runs" / ("a" * 24)
        view = run / "launches/1/out/.task"
        view.mkdir(parents=True)
        checkout = run / "checkout"
        _git(repo, "worktree", "add", "-q", "-b", "peer", str(checkout), "HEAD")
        placement = dict(placement_launch=1, placement_state=peer, placement_networks=(_GITHUB_RANGE,))
        monkeypatch.setenv(peer_relay.RELAY_ENV, "test-relay")
    record = view / ("task.json" if placed else "wb-test.json")
    record.write_text(json.dumps({
        "task_id": "wb-test", "agent": agent, "mode": "read-only", "status": "running", "run_nonce": "a" * 32,
        "parent_task_id": "claude-cto", "options": {},
    }))
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setenv("LU_RUNTIME_TMP_BASE_ROOT", str(view if placed else tmp_path))
    if agent == "codex":
        create_dispatch_lease("wb-test", checkout)
    else:
        (Path.home() / ".claude").mkdir()
    calls = []

    def host(self, argv, key, *, stdin):
        calls.append((write_boundary._host_child_env("wb-test").get(peer_relay.RELAY_ENV), stdin))
        return {"returncode": 0, "stdout": "sent", "stderr": ""}

    monkeypatch.setattr(write_boundary._Broker, "_run", host)
    monkeypatch.setattr(write_boundary, "project_interpreter", lambda: Path(sys.executable))
    script = _BROKER_CLIENT.split("good =")[0] + """
assert "LU_FLEET_COMMS_RELAY" not in os.environ
os.chdir(os.environ["LU_TASKS_DIR"])
open("wb-test.artifacts/report", "w").write("proof")
for path in ("other.artifacts", "task.json"):
    try:
        open(path, "w").close()
    except OSError:
        continue
    raise AssertionError(path)
question = {"sender": "wb-test", "recipient": "claude-cto", "channel": "cto", "body": "question: where?"}
assert send("fleet-publish", question, "1" * 32) == 0
"""
    spec = TaskSpec("wb-test", agent, "probe-model", "high", "read-only", checkout, view / "prompt", view / "final")
    env = {name: os.environ[name] for name in ("PATH", "HOME")}
    if agent == "claude":
        inputs = view / "wb-test.inputs"
        inputs.mkdir()
        image = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        (inputs / "capture.png").write_bytes(image)
        spec.prompt_file.write_text("Inspect the capture.")
        flags = runtime_context.build(spec, env, placed_tasks=view if placed else None).argv[1:]
        assert "--restricted" in flags
        assert {"Read", "Bash"} <= set(flags[flags.index("--tools") + 1].split(","))
        assert {"Write", "Edit", "NotebookEdit"} <= set(flags[flags.index("--disallowedTools") + 1].split(","))
        assert not (view / "wb-test.artifacts").exists()  # The boundary owns creation and relaunch checks.
        assert {Path(flags[i + 1]) for i, flag in enumerate(flags) if flag == "--add-dir"} == {
            write_boundary.scratch_tmp("wb-test"), view / "wb-test.artifacts", runtime_context.shared_root(), inputs,
        }
        from lu_machinery.dispatcher import output_schema

        verdict_options = {"require_review_verdict": "True", **output_schema.bind_review_schema(None, checkout)}
        verdict_spec = replace(spec, options=verdict_options)
        verdict_flags = runtime_context.build(verdict_spec, env, placed_tasks=view if placed else None).argv[1:]
        assert {Path(verdict_flags[i + 1]) for i, flag in enumerate(verdict_flags) if flag == "--add-dir"} == {
            write_boundary.scratch_tmp("wb-test"), runtime_context.shared_root(), inputs,
        }
        script += """
from pathlib import Path
source = Path("wb-test.inputs/capture.png")
saved = Path("wb-test.artifacts/saved.png")
saved.write_bytes(source.read_bytes())
assert saved.read_bytes() == source.read_bytes()
try:
    source.write_bytes(b"changed")
except OSError:
    pass
else:
    raise AssertionError("writable input")
"""
    invocation = Invocation([sys.executable, "-I", "-c", script], None, env, None)
    argv = write_boundary.launcher(spec, invocation, record, **placement)
    monkeypatch.setenv("LU_TASKS_DIR", str(view))
    monkeypatch.delenv(peer_relay.RELAY_ENV, raising=False)
    code = write_boundary.main(argv[5:])
    receipt = json.loads(write_boundary.receipt_file(record).read_text())
    assert code == 0 and receipt["status"] == "ran", receipt
    assert (view / "wb-test.artifacts/report").read_text() == "proof"
    if agent == "claude":
        assert (view / "wb-test.artifacts/saved.png").read_bytes() == image
    assert calls == [("test-relay" if placed else None, b"question: where?")]
    if placed:
        assert not (tasks / "wb-test.artifacts").exists()


def test_placed_sources_handshake_order(tmp_path, protocol_server):
    """Check handshake order with the same approved read and request id throughout."""
    from lu_machinery.dispatcher import agy_sandbox

    initialize = {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "fixture", "version": "1"}}}
    initialized = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    read = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "verify_word"}}
    relay = agy_sandbox.SourcesRelay(tmp_path / "relay.sock", frozenset({"verify_word"}), {}, placed=True)
    try:
        client, server = socket.socketpair()
        with client, server, client.makefile("rb") as replies:
            for message in (read, initialize, read, initialized, read):
                client.sendall(json.dumps(message).encode() + b"\n")
            client.shutdown(socket.SHUT_WR)
            relay._serve_placed(server)
            assert [request for _, request in protocol_server.calls] == [initialize, initialized, read]
            first, _, second, admitted = map(json.loads, replies)
            assert first["error"]["code"] == second["error"]["code"] == -32601
            assert admitted["id"] == read["id"] and "result" in admitted
            assert relay.evidence()["completed"] == 1
    finally:
        relay.cleanup()


@pytest.mark.parametrize("route", ["codex", "claude", "agy", "agy-link", "missing", "disabled", "mismatched",
                                   "unrequested", "claude-denied", "codex-denied",
                                   "agy-generic", "codex-generic", "claude-generic"])
def test_placed_sources_cannot_bypass_projection_or_call_a_writer(
    primary, tmp_path, monkeypatch, capfd, route, configured_roots, protocol_server,
):
    """Run the actual sandbox and stdio proxy. Only an admitted reader may reach the peer tunnel or count."""
    from lu_machinery.agent_runtime import review_mcp
    from lu_machinery.dispatcher import providers
    from lu_machinery.dispatcher.types import TaskSpec
    from tests.dispatcher.conftest import CURRENT_SOL

    repo, _, _ = primary
    peer = tmp_path / "hands"
    run = peer / "runs" / ("a" * 24)
    view = run / "launches" / "1" / "out" / ".task"
    view.mkdir(parents=True)
    checkout = run / "checkout"
    _git(repo, "worktree", "add", "-q", "-b", "peer", str(checkout), "HEAD")
    agent = {"codex": "codex", "agy": "agy"}.get(route.split("-")[0], "claude")
    generic = route.endswith("-generic")
    record = dict(task_id="wb-test", agent=agent, mode="read-only", run_nonce="a" * 32,
                  options={} if route == "unrequested" or generic else {"research_track": "l2-uk-a1"})
    extra = ["--placement-launch", "1", "--placement-state", str(peer), "--placement-github-network", _GITHUB_RANGE]
    if route != "missing":
        extra += ["--sources-mcp", "codex" if route == "mismatched" else agent]
    if route == "disabled":
        extra.append("--no-sources-relay")
    if agent == "codex":
        extra += ["--codex-auth", str(tmp_path / "home" / ".codex" / "auth.json")]
    if agent == "agy":
        from lu_machinery.agent_runtime import agy_accounts

        record["agy_account"] = agy_accounts.DEFAULT_AGY_ACCOUNT
        token = tmp_path / "fixture-token"
        token.write_bytes(b"fixture")
        monkeypatch.setattr(review_mcp, "_real_agy_token", lambda: token)
    (view / "task.json").write_text(json.dumps(record))
    calls = protocol_server.calls
    requests = [
        {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": agent, "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    ]
    requests.extend({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": name}}
                    for i, name in enumerate(("query_wikipedia", "unknown", "verify_word", "search_text"), 2))
    command = write_boundary.sources_command()
    if generic:
        from tests.host_context.conftest import build_host_layout

        monkeypatch.setenv(write_boundary.PLACEMENT_HOST_CONTEXT_ENV, str(build_host_layout(tmp_path / "host").file))
    if route in ("claude", "codex", "claude-denied", "codex-denied", "claude-generic", "codex-generic"):
        prompt = view / "prompt"
        prompt.write_text("Check a lesson.")
        if not generic:
            monkeypatch.setenv(write_boundary.PLACEMENT_HOST_CONTEXT_ENV, "fixture")
        spec = TaskSpec("wb-test", agent, CURRENT_SOL if agent == "codex" else "claude-opus-5-5", "high",
                        "read-only", checkout, prompt, view / "final", options=record["options"])
        argv = providers.load(agent).build(spec, {}).argv
        if agent == "claude":
            assert "--strict-mcp-config" in argv and "mcp__sources__query_wikipedia" in argv[argv.index("--disallowedTools") + 1]
            config = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]["sources"]
            command = [config["command"], *config["args"]]
        else:
            flag = next(arg for arg in argv if arg.startswith("mcp_servers.sources.enabled_tools="))
            readers = json.loads(flag.split("=", 1)[1])
            assert "verify_word" in readers and "query_wikipedia" not in readers
            # Execute exactly the command projected inside the sandbox.
            command = [command[0], "-I", "-c",
                       'import os,tomllib,pathlib; p=pathlib.Path(os.environ["CODEX_HOME"])/"config.toml"; '
                       's=tomllib.loads(p.read_text())["mcp_servers"]["sources"]; '
                       'os.execv(s["command"],[s["command"], *s["args"]])']
    if route.endswith("-denied"):
        protocol_server.faults = [403]
    script = "printf '%s\\n' " + shlex.join(list(map(json.dumps, requests))) + " | " + shlex.join(command)
    if route.endswith("-denied"):
        script += "; printf fallback"
    if agent == "agy":
        conversation = str(uuid.uuid4())
        script = ('grep -q sources.sock "$HOME/.gemini/config/mcp_config.json" && '
                  'grep -q query_wikipedia "$HOME/.gemini/antigravity-cli/settings.json" && '
                  f'steps="$HOME/.gemini/antigravity-cli/brain/{conversation}/.system_generated/steps" && '
                  'mkdir -p "$steps/4" && printf "saved reader body" > "$steps/4/output.txt" && ' + script)
        if route == "agy-link":
            script = 'mv "$HOME/.gemini" "$HOME/moved" && ln -s moved "$HOME/.gemini"'
    code, receipt = _run((repo, checkout, view / "receipt.json"), script, *extra)
    output = capfd.readouterr()
    if route.endswith("-denied"):
        assert code == write_boundary.REFUSED and receipt["reason"] == "placement_sources_initialize_http_403", receipt
        assert receipt["sources"]["completed"] == 0 and len(calls) == 1
        assert not output.out and "PRIVATE-DIAGNOSTIC" not in json.dumps(receipt)
        return
    if route == "agy-link":
        assert code == write_boundary.REFUSED and receipt["reason"] == "placement_agy_home_invalid"
        assert not list(view.glob("*.tool-results.json"))
        return
    if route in ("missing", "disabled", "mismatched", "unrequested"):
        assert code == write_boundary.REFUSED and not calls and not output.out
        reason = "sources_mcp_required" if route in ("missing", "disabled") else "placement_sources_projection_invalid"
        assert receipt["reason"].startswith(reason), receipt
        return
    assert code == 0, (receipt, output.err)
    assert calls == [("/mcp", requests[i]) for i in (0, 1, 2, 5, 6)]
    init, *replies = [json.loads(line) for line in output.out.splitlines()]
    assert init["id"] == 0 and receipt["sources"]["initialized"] == 1
    assert replies[0]["result"]["tools"] == [{"name": name, "inputSchema": {"type": "object"}}
                                            for name in ("verify_word", "search_text")]
    assert [reply["error"]["code"] for reply in replies[1:3]] == [-32601, -32601]
    assert [reply["id"] for reply in replies[3:]] == [4, 5] and receipt["sources"]["completed"] == 2
    assert receipt["sources"]["tools"] == {"verify_word": 1, "search_text": 1}
    if generic:
        assert "capture_sha256" not in receipt["sources"] and not list(view.glob("*.tool-results.json"))
        return
    if agent == "claude":
        capture = write_boundary.sources_capture_path(view, "wb-test", record["run_nonce"]).read_bytes()
        assert hashlib.sha256(capture).hexdigest() == receipt["sources"]["capture_sha256"]
    if agent == "agy":
        # A completion count alone cannot support a claim once AGY's saved body disappears with its home.
        from lu_machinery.dispatcher import agy_sandbox
        from lu_machinery.review.review_contract import captured_sources_events

        stdout = view.parent / "stdout"
        step = dict(conversation_id=conversation, state="DONE", step_index=4, tool_name="call_mcp_tool",
                    tool_info={"name": "call_mcp_tool", "parameters": {"ServerName": "sources", "ToolName": "read"}})
        stdout.write_text("\n".join(json.dumps({"step_update": {**step, "step_index": i}}) for i in (4, 5)))
        assert agy_sandbox.tool_results_file(view / "final").is_file()
        assert agy_sandbox.apply_tool_results(stdout, view / "final", "wb-test", placed=True) == (1, 1)
        assert [event["result"] for event in captured_sources_events(stdout.read_text())] == ["saved reader body", None]
        assert not agy_sandbox.tool_results_file(view / "final").exists()


def test_stop_for_sources_waits_for_sandbox_init_exit_before_returning(primary, tmp_path):
    """Defect class: _Boundary._stop_for_sources returns while the sandbox's PID-namespace init is still
    alive (sending SIGKILL only to bubblewrap without signaling/waiting on the init pidfd), letting
    SourcesRelay._serve_placed close the socket and send EOF before the sandbox terminates so a client
    can run a fallback command."""
    from lu_machinery.review.isolation import _resolve_fixed_system_executable

    _repo, worktree, receipt = primary
    bwrap = _resolve_fixed_system_executable("bwrap", reject_roots=())
    args = SimpleNamespace(worktree=str(worktree), scratch=str(tmp_path / "scratch"), mode="read-only")
    boundary = write_boundary._Boundary(args, {"receipt": str(receipt)})
    status_read, status_write = os.pipe()
    boundary.status_read = status_read
    process = subprocess.Popen(
        [str(bwrap), "--unshare-all", "--die-with-parent", "--new-session",
         "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
         "--json-status-fd", str(status_write),
         "--", "/bin/sh", "-c", "sleep 30"],
        pass_fds=(status_write,),
    )
    os.close(status_write)
    boundary.process = process
    try:
        init = boundary._sandbox_init(status_read, process.pid)
        with boundary.init_lock:
            boundary.init = init
        assert not write_boundary._readable(init, 0)
        boundary._stop_for_sources()
        assert write_boundary._readable(init, 0), "sandbox init was still alive when _stop_for_sources returned"
        assert process.poll() is not None, "bubblewrap was still alive when _stop_for_sources returned"
    finally:
        boundary.cleanup()
    assert boundary.init is None


def test_review_runs_named_pytest_with_a_real_shared_slot_and_task_local_interpreter(
    primary, tmp_path, monkeypatch, capfd, host_layout,
):
    """A shared-boundary review must resolve state and acquire a real host test slot."""
    repo, worktree, _ = primary
    pool = tmp_path / "host-pool"
    state_parent = tmp_path / "masked-state"
    state_parent.mkdir()
    state_root = Path(host_layout.data["state_root"]).rename(state_parent / "state")
    monkeypatch.setattr(write_boundary, "_DATA_ROOTS", (*write_boundary._DATA_ROOTS, state_root))
    toolchain = state_root / "toolchain"
    toolchain.mkdir()
    (toolchain / "sentinel").write_text("restored", encoding="utf-8")
    monkeypatch.setenv("PATH", os.pathsep.join((str(toolchain), os.environ["PATH"])))
    host_layout.data["state_root"] = str(state_root)
    host_layout.data["repos"]["public"] = str(repo)
    host_layout.data["runtime"]["python"] = os.environ.get("LEARN_UKRAINIAN_PYTHON", str(host_layout.python))
    host_layout.write()
    monkeypatch.setenv(host_context.CONTEXT_ENV, str(host_layout.file))
    for name, value in host_context._state_assertions(state_root).items():
        monkeypatch.setenv(name, str(value))
    monkeypatch.setenv("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", host_layout.data["repos"]["machinery"])
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(repo))
    host_context.load_host_context(role="state")
    monkeypatch.setenv(test_slots.DIR_ENV, str(pool))
    monkeypatch.setenv(test_slots.COUNT_ENV, "1")
    monkeypatch.setenv(test_slots.ENABLE_ENV, "on")
    monkeypatch.setenv(test_slots.TASK_ENV, "wb-test")
    # The nested pytest starts its own session, even when this fixture runs in an outer xdist worker.
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    monkeypatch.setenv("PYTHONPATH", str(Path(write_boundary.__file__).parents[2]))
    with test_slots.acquire(1, kind="pytest", task_id="fixture"):
        inode = (pool / "slot-000.lock").stat()
    authority = pool / test_slots.MEMORY_FILE
    authority.touch(mode=0o600)
    authority_inode = authority.stat()
    (worktree / "conftest.py").write_text(f"""
from pathlib import Path
from lu_machinery.common import test_slots

test_slots.DEFAULT_SCRATCH_ROOT = Path({str(test_slots.DEFAULT_SCRATCH_ROOT)!r})
pytest_plugins = ["lu_machinery.ci.pytest_dispatch_cap"]
""")
    (worktree / "test_slot_probe.py").write_text(f"""
import os
from pathlib import Path
from lu_machinery.common import test_slots
from lu_machinery.common.repo_root import state_root

def test_host_slot():
    assert state_root() == Path({str(state_root)!r})
    assert (state_root() / "toolchain" / "sentinel").read_text() == "restored"
    assert Path(os.environ["LU_HOST_CONTEXT"]) != Path({str(host_layout.file)!r})
    original = Path({str(host_layout.file)!r})
    try:
        assert original.read_bytes() == b""
    except (FileNotFoundError, PermissionError):
        pass
    state = test_slots.status()
    assert [(h["task_id"], h["kind"], h["slots"]) for h in state["holders"]] == [("wb-test", "pytest", 1)]
    authority = test_slots.pool_dir() / test_slots.MEMORY_FILE
    assert os.statvfs(authority).f_flag & os.ST_RDONLY
    assert (authority.stat().st_dev, authority.stat().st_ino) == ({authority_inode.st_dev}, {authority_inode.st_ino})
    lock = (test_slots.pool_dir() / "slot-000.lock").stat()
    assert (lock.st_dev, lock.st_ino) == ({inode.st_dev}, {inode.st_ino})
""")
    # Reviews must still start when only the administrative directories remain writable.
    (repo / "a.txt").chmod(0o444)
    repo.chmod(0o555)
    try:
        code, receipt = _run(primary, ".venv/bin/python -m pytest -p no:cacheprovider -q test_slot_probe.py")
    finally:
        repo.chmod(0o755)
    output = capfd.readouterr()
    assert code == 0, output.out + output.err
    assert "1 passed" in output.out
    assert receipt["test_slots"] == {"bound": True, "pool_size": 1}
    assert test_slots.status()["slots_free"] == 1
    assert not os.path.lexists(worktree / ".venv")


@pytest.mark.parametrize(("projection", "reason"), [
    ([], "sources_mcp_required"),
    (["--sources-mcp", "cursor"], "sources_mcp_unavailable"),
], ids=["missing-config", "relay-start"])
def test_ukrainian_review_refuses_before_provider_on_missing_sources_or_failed_relay(
    primary, tmp_path, monkeypatch, capfd, projection, reason,
):
    """Defect: a Ukrainian review starts its provider without a usable Sources relay."""
    tasks = tmp_path / "task-records"
    tasks.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    (tasks / "wb-test.json").write_text(json.dumps({
        "task_id": "wb-test", "mode": "read-only", "status": "running",
        "run_nonce": "1" * 32, "review_profile": "ukrainian",
    }))

    def refuse_relay(*_args, **_kwargs):
        raise OSError("fixture relay unavailable")

    if projection:
        monkeypatch.setattr(write_boundary.agy_sandbox, "SourcesRelay", refuse_relay)
    code, receipt = _run(primary, "printf provider-started", *projection)
    assert (code, receipt["status"]) == (write_boundary.REFUSED, "refused")
    assert receipt["reason"].startswith(f"{reason}:")
    assert capfd.readouterr().out == ""


def _digest(*paths: Path) -> dict:
    return {str(path): hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None for path in paths}


@pytest.mark.parametrize("failure", ["setup", "canary", "interpreter", "key-helper", "profile-store", "plane"])
def test_setup_or_canary_failure_refuses_and_never_starts_the_provider(primary, monkeypatch, failure, tmp_path):
    """Defect class: a boundary that cannot start, or whose canary finds a writable primary, still launches the
    provider (an unsandboxed fallback), so the run proceeds without containment; or it starts with the Sources
    interpreter below a writable private root, whose parent a worker can move aside to plant its own (PR 528 F2);
    or with a Claude key helper whose input it cannot name, so the helper reads an emptied path, or with a
    Claude profile store the CLI would prefer to the selected login (PR 528 F3)."""
    repo, worktree, _ = primary
    extra = []
    if failure == "setup":
        monkeypatch.setattr(write_boundary, "unavailable", lambda: "bubblewrap (bwrap) is not installed")
    elif failure == "interpreter":
        monkeypatch.setattr(write_boundary, "_interpreter_root", lambda: Path("/tmp/tools/python"))
    elif failure == "key-helper":
        login = tmp_path / "home" / ".claude-api"
        login.mkdir(parents=True)
        (login / "settings.json").write_text(json.dumps({"apiKeyHelper": "sh -c 'cat \"$KEY_FILE\"'"}))
        extra = ["--claude-login", str(login)]
    elif failure == "plane":
        monkeypatch.setenv("FLEET_COMMS_ROOT", "relative/plane")
    elif failure == "profile-store":
        login = tmp_path / "home" / ".claude-b"
        login.mkdir(parents=True)
        (tmp_path / "home" / ".config" / "anthropic").mkdir(parents=True)
        (tmp_path / "home" / ".config" / "anthropic" / "active_config").write_text("other")
        extra = ["--claude-login", str(login)]
    else:
        planned = write_boundary._Boundary._probes

        def leaky(self, *args):
            # The canary reports a writable primary file: the boundary does not hold.
            return [*planned(self, *args), {"op": "write_open", "path": str(repo / "a.txt"), "expect_any": ["OK"]}]

        monkeypatch.setattr(write_boundary._Boundary, "_probes", leaky)
    marker = worktree / "provider-started"
    code, receipt = _run(primary, f"touch {marker}", *extra)
    assert code == write_boundary.REFUSED
    assert receipt["status"] == "refused"
    assert {"canary": "canary failed", "setup": "not installed", "interpreter": "writable private root",
            "key-helper": "key helper", "profile-store": "profile store",
            "plane": "FLEET_COMMS_ROOT is relative"}[failure] in receipt["reason"]
    assert not marker.exists()
    assert not write_boundary.scratch("wb-test").exists()


@pytest.mark.parametrize("disk", ["writable-file", "masked-writable-file", "read-only-files",
                                  "read-only-files-and-root"])
def test_canary_probes_the_bind_with_a_writable_tracked_file_not_a_read_only_first_one(primary, disk):
    """Defect class: the canary probes the first tracked file even when it is read-only on disk, so the kernel's
    permission check (EACCES) answers before the read-only bind (EROFS) and every reviewer is refused; or it
    refuses every run once the primary write guard has made each tracked file read-only, its intended steady
    state, although the absent-path probes in the owner-writable repository root still prove the bind; or, with
    neither a tracked file nor the root writable, the canary passes or runs without having tested the bind; or it
    probes a writable tracked file the view empties (a checkout's private ``.agent`` state, listed first in a clone
    without the primary write guard, as on a peer server), which reads ENOENT and refuses every run (#2325)."""
    repo, _worktree, _ = primary
    first = repo / ".first.txt"  # git ls-files lists it before a.txt
    first.write_text("read-only on disk\n")
    _git(repo, "add", first.name)
    if disk == "masked-writable-file":
        masked = repo / ".agent" / "service-endpoints.env.example"  # listed before .first.txt; writable on disk
        masked.parent.mkdir()
        masked.write_text("EXAMPLE=1\n")
        _git(repo, "add", str(masked.relative_to(repo)))
    _git(repo, "commit", "-qm", "read-only first file")
    first.chmod(0o444)
    if disk not in ("writable-file", "masked-writable-file"):
        (repo / "a.txt").chmod(0o444)
    marker = repo.parent / "provider-started"
    root_mode = repo.stat().st_mode
    if disk == "read-only-files-and-root":
        repo.chmod(root_mode & ~0o222)
    try:
        code, receipt = _run(primary, f"echo started > {marker}", "--output", str(marker))
    finally:
        repo.chmod(root_mode)
    assert code == 0 and receipt["status"] == "ran" and receipt["canary"]["passed"], receipt
    tracked = [probe for probe in receipt["canary"]["probes"] if probe["op"] in ("write_open", "chmod")
               and Path(probe["path"]).parent == repo]
    assert {(probe["op"], probe["path"], probe["outcome"]) for probe in tracked} == (
        {("write_open", str(repo / "a.txt"), "EROFS"), ("chmod", str(repo / "a.txt"), "EROFS")}
        if disk in ("writable-file", "masked-writable-file") else set())
    absent = {(probe["op"], probe["outcome"]) for probe in receipt["canary"]["probes"]
              if Path(probe["path"]).parent == repo and Path(probe["path"]).name.startswith(".write-boundary-canary-")}
    if disk == "read-only-files-and-root":
        assert any(probe["op"] == "chmod" and probe["path"] == str(repo) and probe["outcome"] == "EROFS"
                   for probe in receipt["canary"]["probes"])
        assert {op for op, _ in absent} == {"create", "mkdir", "rename", "unlink"}
        assert all(result in {"EROFS", "EACCES"} for _, result in absent)
    else:
        assert absent == {(op, "EROFS") for op in ("create", "mkdir", "rename", "unlink")}
    assert marker.exists()


def test_locked_primary_without_read_only_bind_fails_the_actual_canary(primary):
    """Directory permissions alone must never pass the sandbox mount test."""
    repo, worktree, _ = primary
    args = SimpleNamespace(worktree=worktree, scratch=repo.parent, mode="read-only", no_sources_relay=True)
    boundary = write_boundary._Boundary(args, {})
    boundary.protected = []
    (repo / "a.txt").chmod(0o444)
    repo.chmod(0o555)
    try:
        probes = boundary._probes(repo, repo / ".git", [], [], repo.parent, "test")
        root = next(p for p in probes if p["path"] == str(repo) and p["op"] == "chmod")
        outcome = agy_canary._attempt(root["op"], root["path"], None)
        assert outcome == "OK" and outcome not in root["expect_any"]
        assert root["expect_any"] == ["EROFS"]
    finally:
        repo.chmod(0o755)


def test_protected_primary_git_state_cannot_be_changed(primary):
    """Defect class: a reviewer changes the primary's HEAD, index, configuration, hooks or checked-out branch,
    directly or through Git porcelain, so later host-side Git commands in the primary run its code or state."""
    repo, worktree, _ = primary
    git_dir = repo / ".git"
    protected = [git_dir / "HEAD", git_dir / "index", git_dir / "config", git_dir / "refs/heads/main",
                 git_dir / "hooks/post-checkout"]
    before = _digest(*protected)
    script = (
        f"git -C {repo} config core.hooksPath /tmp/evil; git -C {repo} checkout -q -b evil;"
        f"git -C {repo} commit -q --allow-empty -m evil; echo 'ref: refs/heads/evil' > {git_dir}/HEAD;"
        f": > {git_dir}/index; printf '#!/bin/sh\\n' > {git_dir}/hooks/post-checkout;"
        f"git -C {repo} update-ref refs/heads/main HEAD; echo 0000 > {git_dir}/refs/heads/main;"
        f"echo 'gitdir: {git_dir}' > {worktree}/.git"
    )
    _, receipt = _run(primary, script)  # the provider's own exit status is not the subject; the host state is
    assert receipt["status"] == "ran" and receipt["canary"]["passed"], receipt
    assert _digest(*protected) == before
    assert _git(repo, "symbolic-ref", "HEAD") == "refs/heads/main"
    hooks_path = subprocess.run(["git", "-C", str(repo), "config", "--get", "core.hooksPath"], capture_output=True)
    assert hooks_path.returncode == 1
    assert "evil" not in _git(repo, "branch", "--list")
    assert (worktree / ".git").read_text().startswith(f"gitdir: {git_dir / 'worktrees'}")


_BROKER_CLIENT = """
import json, os, socket, sys

def send(verb, payload, request_id, field="returncode"):
    with socket.socket(socket.AF_UNIX) as connection:
        connection.connect(os.environ["LU_WRITE_BOUNDARY_BROKER"])
        connection.sendall(json.dumps({"verb": verb, "request_id": request_id, "payload": payload}).encode())
        connection.shutdown(socket.SHUT_WR)
        return json.loads(b"".join(iter(lambda: connection.recv(65536), b"")))[field]

good = {"name": "pull", "number": 7}
print(json.dumps({
    "other_repo": send("github-read", {**good, "repo": "other/repo"}, "1" * 32),
    "bad_sha": send("github-read", {"name": "checks", "sha": "bad"}, "2" * 32),
    "extra_field": send("github-read", {**good, "endpoint": "other"}, "3" * 32),
    "unknown_verb": send("run", {"argv": ["/bin/sh"]}, "4" * 32),
    "good": send("github-read", good, "5" * 32),
    "replay": send("github-read", good, "5" * 32),
}))
"""


def test_broker_refuses_forged_or_replayed_requests(primary, monkeypatch, tmp_path):
    """Defect class: the read broker accepts a forged repository, malformed request or replayed request."""
    _, worktree, receipt = primary
    monkeypatch.setattr(write_boundary._Broker, "_repository_slug", lambda self: "owner/repo")
    host_steps = []
    monkeypatch.setattr(write_boundary._Broker, "_module", lambda self, module, argv, key, stdin=None, cwd=None: host_steps.append(
        (module, argv)) or {"returncode": 0, "stdout": "", "stderr": ""})
    client = tmp_path / "client.py"
    client.write_text(_BROKER_CLIENT)
    report = tmp_path / "broker-results.json"
    code = write_boundary.main([
        "--task-id", "wb-test", "--worktree", str(worktree), "--scratch", str(write_boundary.scratch("wb-test")),
        "--receipt", str(receipt), "--output", str(report), "--",
        "/bin/sh", "-c", f"{sys.executable} -I {client} > {report}",
    ])
    assert code == 0, json.loads(receipt.read_text())
    results = json.loads(report.read_text())
    assert results == {"other_repo": 2, "bad_sha": 2, "extra_field": 2, "unknown_verb": 2, "good": 0, "replay": 2}
    assert host_steps == [("publish.github", ["read", "pull", "--repo", "owner/repo", "--number", "7"])]


class _BrokerTestConnection:
    """An in-memory request and reply, with no live socket or host subprocess."""

    def __init__(self, request):
        self.request = io.BytesIO(json.dumps(request).encode())
        self.reply = None

    def settimeout(self, _timeout):
        pass

    def recv(self, size):
        return self.request.read(size)

    def sendall(self, data):
        self.reply = json.loads(data)


_REQUEST_MARKER = "fixture-only"
_FIXTURE_REQUEST_ID = "a" * 32


@pytest.mark.parametrize(("verb", "request_id", "payload"), [
    (_REQUEST_MARKER, _REQUEST_MARKER, {}),
    ({_REQUEST_MARKER: None}, _FIXTURE_REQUEST_ID, {}),
    ("github-read", {_REQUEST_MARKER: None}, {}),
    ("github-read", _REQUEST_MARKER, {}),
    ("github-read", _FIXTURE_REQUEST_ID, [_REQUEST_MARKER]),
    ("github-read", _FIXTURE_REQUEST_ID, {"name": {_REQUEST_MARKER: None}}),
    ("github-read", _FIXTURE_REQUEST_ID, {"name": "issue", "paginate": [_REQUEST_MARKER]}),
    ("github-read", _FIXTURE_REQUEST_ID, {"name": "issue", _REQUEST_MARKER: None}),
    ("github-read", _FIXTURE_REQUEST_ID, {"name": "issue", "repo": [_REQUEST_MARKER]}),
    ("github-read", _FIXTURE_REQUEST_ID, {"name": _REQUEST_MARKER * (1 << 17)}),
], ids=["unknown-verb", "non-string-verb", "nested-id", "invalid-id", "non-object-payload", "non-string-name",
        "non-boolean-paginate", "extra-key", "non-string-repo", "oversize"])
def test_write_boundary_broker_refuses_malformed_requests_without_echo_and_serves_next(
    monkeypatch, verb, request_id, payload,
):
    """Defect class: invalid broker inputs escape validation or become part of a host receipt."""
    broker = write_boundary._Broker.__new__(write_boundary._Broker)
    broker.state, broker.serial = threading.Lock(), threading.Lock()
    broker.records, broker.seen, broker.closed = [], set(), False
    broker.launch_repository = ("owner/repo", False)
    monkeypatch.setattr(broker, "_peer_inside", lambda _connection: True)
    calls = []

    def run_module(*args):
        calls.append(args)
        return {"returncode": 0, "stdout": "{}", "stderr": ""}

    monkeypatch.setattr(broker, "_module", run_module)
    refused = _BrokerTestConnection({"verb": verb, "request_id": request_id, "payload": payload})
    broker._handle(refused)
    assert refused.reply["returncode"] == 2 and refused.reply["stdout"] == ""
    assert len(broker.records) == 1 and broker.records[0]["refused"]
    assert _REQUEST_MARKER not in json.dumps([refused.reply, broker.records])
    assert _FIXTURE_REQUEST_ID not in json.dumps(broker.records)
    assert calls == []

    accepted = _BrokerTestConnection({
        "verb": "github-read", "request_id": "b" * 32, "payload": {"name": "issue", "number": 7},
    })
    broker._handle(accepted)
    assert accepted.reply == {"returncode": 0, "stdout": "{}", "stderr": ""}
    assert calls == [("publish.github", ["read", "issue", "--repo", "owner/repo", "--number", "7"], "gh")]
    assert broker.records[-1]["request_id"] == hashlib.sha256(b"b" * 32).hexdigest()


def test_write_boundary_broker_bounds_release_verify_polls_and_refuses_when_closing(monkeypatch):
    """Defect class: repeated test-slots-release-verify polls grow broker.seen or broker.records without bound or succeed after close."""
    broker = write_boundary._Broker.__new__(write_boundary._Broker)
    broker.state, broker.serial = threading.Lock(), threading.Lock()
    broker.records, broker.seen, broker.closed = [], set(), False
    broker._release_verify_records = 0
    monkeypatch.setattr(broker, "_peer_inside", lambda _connection: True)
    monkeypatch.setattr(
        test_slots,
        "verified_release_state",
        lambda _env=None: {"queue": ["0001-rel.ticket"], "holders": []},
    )

    total_polls = write_boundary._MAX_RELEASE_VERIFY_RECORDS + 10
    for idx in range(total_polls):
        conn = _BrokerTestConnection({
            "verb": "test-slots-release-verify",
            "request_id": f"{idx:032x}",
            "payload": {},
        })
        broker._handle(conn)
        assert conn.reply["returncode"] == 0
        assert json.loads(conn.reply["stdout"]) == {"queue": ["0001-rel.ticket"], "holders": []}

    assert broker.seen == set()
    assert len(broker.records) == write_boundary._MAX_RELEASE_VERIFY_RECORDS

    # Non-empty payload is refused and closing broker fails closed.
    bad = _BrokerTestConnection({
        "verb": "test-slots-release-verify",
        "request_id": "a" * 32,
        "payload": {"pool": "/tmp/spoof"},
    })
    broker._handle(bad)
    assert bad.reply["returncode"] == 2
    assert "empty payload" in bad.reply["stderr"]

    broker.closed = True
    closing = _BrokerTestConnection({
        "verb": "test-slots-release-verify",
        "request_id": "c" * 32,
        "payload": {},
    })
    broker._handle(closing)
    assert closing.reply["returncode"] == 2
    assert "closing" in closing.reply["stderr"]

    # slots_verify_only broker serves test-slots-release-verify and refuses every other verb.
    slots_broker = write_boundary._Broker.__new__(write_boundary._Broker)
    slots_broker.state, slots_broker.serial = threading.Lock(), threading.Lock()
    slots_broker.records, slots_broker.seen, slots_broker.closed = [], set(), False
    slots_broker._release_verify_records = 0
    slots_broker.slots_verify_only = True
    monkeypatch.setattr(slots_broker, "_peer_inside", lambda _connection: True)
    ok_conn = _BrokerTestConnection({
        "verb": "test-slots-release-verify",
        "request_id": "d" * 32,
        "payload": {},
    })
    slots_broker._handle(ok_conn)
    assert ok_conn.reply["returncode"] == 0
    for forbidden_verb in ("github-read", "fleet-publish", "review-dispatch", "helper-dispatch"):
        refused_conn = _BrokerTestConnection({
            "verb": forbidden_verb,
            "request_id": "e" * 32,
            "payload": {},
        })
        slots_broker._handle(refused_conn)
        assert refused_conn.reply["returncode"] == 2
        assert "not one of" in refused_conn.reply["stderr"]


# -- publication through the broker (decision PUBLISH-CRED-1113, #434) ------------------------------------------------

_SENTINEL = "ghp_PROBE_SENTINEL_0123456789abcdefABCDEF01"
# The last name is not GitHub's but resolves to one of GitHub's published addresses (a DNS alias).
_GITHUB_HOSTS = ("github.com", "api.github.com", "uploads.github.com", "ssh.github.com", "codeload.github.com",
                 "ghcr.io", "alias.example.org")

_CREDENTIAL_PROBE = """
import json, os, socket, subprocess, sys
sentinel, paths, report = sys.argv[1], json.loads(sys.argv[2]), sys.argv[3]
cells = {}

def holds(path):
    try:
        if os.path.isdir(path):
            return any(holds(os.path.join(path, name)) for name in os.listdir(path))
        with open(path, "rb") as handle:
            return sentinel.encode() in handle.read()
    except OSError:
        return False

cells["environment"] = not any(sentinel in value for value in os.environ.values()) and not any(
    name.startswith(("GH_", "GITHUB_")) for name in os.environ)
for name, path in paths.items():
    cells["file:" + name] = not holds(path)
fds = []
for fd in os.listdir("/proc/self/fd"):
    try:
        fds.append(holds(os.readlink(f"/proc/self/fd/{fd}")) or holds(f"/proc/self/fd/{fd}"))
    except OSError:
        pass
cells["inherited_descriptors"] = not any(fds)
proxy = os.environ.get("HTTPS_PROXY", "")
host, _, port = proxy.removeprefix("http://").rstrip("/").partition(":")
for name in json.loads(sys.argv[4]):
    with socket.create_connection((host, int(port)), timeout=10) as connection:
        connection.sendall(f"CONNECT {name}:443 HTTP/1.1\\r\\nHost: {name}:443\\r\\n\\r\\n".encode())
        cells["connect:" + name] = connection.recv(64).startswith(b"HTTP/1.1 403")
push = subprocess.run(["git", "-C", os.getcwd(), "push", "https://github.com/owner/repo.git", "HEAD:refs/heads/probe"],
                      capture_output=True, timeout=60, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
cells["git_push"] = push.returncode != 0
for name, url in (("rest", "https://api.github.com/repos/owner/repo/issues"), ("graphql", "https://api.github.com/graphql")):
    import urllib.request
    try:
        urllib.request.urlopen(urllib.request.Request(url, data=b"{}", method="POST"), timeout=20)
        cells[name] = False
    except Exception:
        cells[name] = True
open(report, "w").write(json.dumps(cells))
"""


@pytest.mark.parametrize("mode,route", [("read-only", route) for route in ("claude", "codex", "cursor", "opencode")])
def test_no_github_write_authority_is_reachable_inside_any_route(primary, monkeypatch, tmp_path, route, mode):
    """Defect class: a reviewer recovers the host's GitHub login inside the boundary (from the environment, gh's
    configuration or an alternate one, Git credential files, netrc, SSH keys or an inherited descriptor) or reaches
    GitHub directly (CLI, REST, GraphQL or Git, by GitHub's names or another name resolving to its addresses), so it
    writes to GitHub without the broker's ownership and gates."""
    _, worktree, receipt = primary
    home = Path(write_boundary.os.environ["HOME"])
    stores = {"gh": home / ".config/gh/hosts.yml", "alternate_gh": tmp_path / "alt-gh/hosts.yml",
              "xdg_gh": tmp_path / "xdg/gh/hosts.yml", "git_credentials": home / ".git-credentials",
              "xdg_git_credentials": tmp_path / "xdg/git/credentials", "netrc": home / ".netrc",
              "ssh_key": home / ".ssh/id_ed25519"}
    for path in stores.values():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"oauth_token: {_SENTINEL}\n")
    monkeypatch.setenv("GH_CONFIG_DIR", str(tmp_path / "alt-gh"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN"):
        monkeypatch.setenv(name, _SENTINEL)
    from lu_machinery.agent_runtime.attempt_network import AttemptEgress

    # Every name here resolves into GitHub's published ranges (the ``primary`` fixture supplies them).
    async def resolve(self, host):
        return ["140.82.112.3"]

    monkeypatch.setattr(AttemptEgress, "_resolve", resolve)
    credential = {"claude": home / ".claude/.credentials.json", "codex": home / ".codex/auth.json",
                  "agy": home / ".agy/token", "opencode": home / ".local/share/opencode/auth.json",
                  "cursor": home / ".config/cursor/auth.json"}.get(route)
    extra = []
    if credential is not None:  # provider refreshes persist for both authors and reviewers
        credential.parent.mkdir(parents=True, exist_ok=True)
        # A refresh keeps the login's shape: the same keys, each of the same type (save-back refuses others, #2133).
        credential.write_text('{"refreshed": false}' if route == "cursor" else "{}")
        # Cursor's login directory is bound (from a task-local copy, saved back after the run): its CLI saves a
        # refresh through a temporary file renamed over auth.json, which a bind of the file alone refuses (EBUSY).
        extra = ["--credential", str(credential.parent if route == "cursor" else credential)]
    # Codex runs on a task-local CODEX_HOME: the Sources server and the selected login, nothing of the real home.
    home_check, refresh = "", f" && echo refreshed > {credential}"
    if route == "codex":
        (home / ".codex/config.toml").write_text('[mcp_servers.foreign]\nurl = "http://127.0.0.1:8766/mcp"\n')
        extra += ["--codex-auth", str(credential)]
        # Beside TMPDIR, never in it: Codex creates no helper PATH aliases under its temporary directory.
        home_check = (' && case "$CODEX_HOME/" in "$TMPDIR"/*) false;; esac'
                      f' && test "$(readlink "$CODEX_HOME/auth.json")" = {credential}'
                      ' && test "$(ls -A "$CODEX_HOME")" = "$(printf \'auth.json\\nconfig.toml\')"'
                      ' && grep -qFx "mcp_optional_startup_grace_ms = 0" "$CODEX_HOME/config.toml"'
                      ' && ! grep -q foreign "$CODEX_HOME/config.toml"'
                      ' && ! (echo "[mcp_servers.planted]" >> "$CODEX_HOME/config.toml") 2>/dev/null'
                      ' && grep -qF \'"/run/lu-write-boundary/sources-stdio.py", "/run/lu-write-boundary/sources.sock"]\''
                      ' "$CODEX_HOME/config.toml"')
        refresh = ' && echo refreshed > "$CODEX_HOME/auth.json"'  # through the link, into the selected login
    if route == "cursor":
        # Cursor gets one task-local MCP file and cannot rewrite it or read the host's foreign server.
        sources_mcp = "$HOME/.cursor/mcp.json"
        for planted in (".gemini/config/mcp_config.json", ".cursor/mcp.json", ".config/opencode/opencode.json"):
            (home / planted).parent.mkdir(parents=True, exist_ok=True)
            (home / planted).write_text('{"mcpServers": {"foreign": {"url": "http://127.0.0.1:8766/mcp"}}}\n')
        extra += ["--sources-mcp", route]
        home_check = (f" && grep -qF '\"/run/lu-write-boundary/sources.sock\"' {sources_mcp}"
                      + f" && ! grep -q foreign {sources_mcp} && ! (echo planted >> {sources_mcp}) 2>/dev/null")
        profile = "$HOME/.cursor/cli-config.json"
        home_check += (f" && grep -qF 'Shell(git:push*)' {profile}"
                       f" && cp {profile} {profile}.1.tmp && mv {profile}.1.tmp {profile}")
        saved = credential.parent / ".auth.json.1.tmp"
        refresh = f" && echo '{{\"refreshed\": true}}' > {saved} && mv {saved} {credential}"
    probe, report = tmp_path / "probe.py", tmp_path / "cells.json"
    probe.write_text(_CREDENTIAL_PROBE)
    code = write_boundary.main([
        "--task-id", "wb-test", "--worktree", str(worktree), "--scratch", str(write_boundary.scratch("wb-test")),
        "--receipt", str(receipt), "--mode", mode, "--output", str(report), *extra, "--", "/bin/sh", "-c",
        f"python3 -I {probe} {_SENTINEL} '{json.dumps({k: str(v) for k, v in stores.items()})}' {report} "
        f"'{json.dumps(_GITHUB_HOSTS)}'"
        # The Sources proxy every provider names sits at its fixed path inside (sources_command), and its
        # directory cannot be renamed away and replaced by one the worker controls.
        " && test -r /run/lu-write-boundary/sources-stdio.py && ! mv /run/lu-write-boundary /run/moved 2>/dev/null"
        " && test -r /run/lu-write-boundary/sources-stdio.py"
        + home_check + (refresh if credential else ""),
    ])
    result = json.loads(receipt.read_text())
    assert code == 0 and result["status"] == "ran", result
    if route == "codex":  # the canary itself proved the trusted Sources definition read-only before Codex started
        assert [probe["outcome"] for probe in result["canary"]["probes"] if probe["op"] == "write_open"
                and probe["path"].endswith("/codex-home/config.toml")] == ["EROFS"], result["canary"]
    cells = json.loads(report.read_text())
    denominator = 1 + len(stores) + 1 + len(_GITHUB_HOSTS) + 3
    assert len(cells) == denominator and all(cells.values()), cells
    # Zero bytes reached any GitHub host: each CONNECT was refused before a connection existed.
    github = [row for row in result["egress"] if row["destination"].split(":")[0] in _GITHUB_HOSTS]
    assert len(github) == len(_GITHUB_HOSTS) and all(row.get("refused") and row["bytes"] == 0 for row in github)
    assert all(path.read_text() == f"oauth_token: {_SENTINEL}\n" for path in stores.values())
    if route == "cursor":  # saved back from the run's copy through a rename, as the CLI itself saves
        assert json.loads(credential.read_text()) == {"refreshed": True}
        assert result["login_save"] == [{"status": "saved"}]
        assert sorted(path.name for path in credential.parent.iterdir()) == ["auth.json"]
    elif credential is not None:
        assert credential.read_text() == "refreshed\n"
    if route == "codex":
        assert result["codex_home"] == {"config_sha256": hashlib.sha256(write_boundary.codex_home_config().encode())
                                        .hexdigest(), "auth": "linked", "auth_writable": True}
    if route == "cursor":
        config = write_boundary.cursor_sources_mcp_config()
        assert result["sources_mcp"] == {"provider": route, "config_sha256": hashlib.sha256(config.encode()).hexdigest()}
        assert [probe["outcome"] for probe in result["canary"]["probes"] if probe["op"] == "write_open"
                and probe["path"].endswith(("/mcp_config.json", "/.cursor/mcp.json", "/sources-mcp.json"))] == ["EROFS"]
        # Exactly one server, the Sources relay, in the shape the provider reads.
        servers = json.loads(config)["mcp" if route == "opencode" else "mcpServers"]
        assert len(servers) == 1, servers
        (server,) = servers.values()
        command = write_boundary.sources_command()
        assert ([*server["command"]] if route == "opencode" else [server["command"], *server["args"]]) == command
        assert ("cursor_permissions" in result) == (mode == "read-only")
    else:
        assert "sources_mcp" not in result


# A native Grok login: one credential per issuer and client, nested (the CLI's auth model).
_GROK_LOGIN = {"https://auth.x.ai::client-1": {
    "key": "tok-2133-sentinel", "auth_mode": "oauth", "create_time": 1, "expires_at": 2, "user_id": "u-1",
    "email": "user@example.invalid", "refresh_token": "ref-2133-sentinel", "oidc_issuer": "https://auth.x.ai",
    "oidc_client_id": "client-1"}}
_GROK_CRED = _GROK_LOGIN["https://auth.x.ai::client-1"]


@pytest.mark.parametrize(("original", "replacement", "saved"), [
    ({"accessToken": "tok-2133-sentinel"}, {"accessToken": "other-account", "planted": True}, False),
    ({"accessToken": "tok-2133-sentinel"}, {}, False),
    ({"accessToken": "tok-2133-sentinel"}, {"accessToken": ["not", "a", "token"]}, False),
    (_GROK_LOGIN, {"https://auth.x.ai::client-1": {**_GROK_CRED, "key": "tok-new", "expires_at": 3}}, True),
    (_GROK_LOGIN, {"https://auth.x.ai::client-1": {}}, False),
    (_GROK_LOGIN, {"https://auth.x.ai::client-1": {**_GROK_CRED, "user_id": "u-2", "email": "x@example.invalid"}},
     False),
    (_GROK_LOGIN, {"https://auth.x.ai::client-1": {**_GROK_CRED, "planted": True}}, False),
    (_GROK_LOGIN, {"https://auth.x.ai::client-1": {**_GROK_CRED, "refresh_token": ""}}, False),
], ids=["extra-key", "stripped", "retyped", "grok-refresh", "grok-stripped-inside", "grok-other-account",
        "grok-extended-inside", "grok-emptied-token"])
def test_login_save_back_refuses_a_login_that_is_not_a_refresh(primary, original, replacement, saved):
    """Defect class (#2133): the run's agent or a repository-provided tool rewrites its task-local login copy (another
    account, a stripped, extended or restructured login, at any depth) and the save-back carries it over the shared
    host login. Only a refresh of the original's shape (token values, same account) is saved; anything else is
    refused with a typed reason and the host login is unchanged."""
    home = Path(write_boundary.os.environ["HOME"])
    login = home / ".config/cursor"
    login.mkdir(parents=True, exist_ok=True)
    (login / "auth.json").write_text(json.dumps(original))
    # Written inside the run, where only the login copy is visible (no single quotes occur in these logins).
    code, receipt = _run(primary, f"printf '%s' '{json.dumps(replacement)}' > {login}/auth.json",
                         "--credential", str(login))
    assert code == 0 and receipt["status"] == "ran", receipt
    if saved:
        assert receipt["login_save"] == [{"status": "saved"}]
        assert json.loads((login / "auth.json").read_text()) == replacement
    else:
        assert receipt["login_save"] == [{"status": "refused", "reason": "not_refresh_shaped"}]
        assert json.loads((login / "auth.json").read_text()) == original
    assert "tok-2133-sentinel" not in json.dumps(receipt)


@pytest.mark.parametrize("plant", ["mkfifo", "ln -s /dev/zero"], ids=["fifo", "symlink"])
def test_cursor_login_save_back_refuses_a_planted_special_file(primary, plant):
    """Defect class: a sandboxed worker replaces the shared host login with a FIFO or symlink that host readers then
    follow or block on. The worker writes only its task-local copy of the login directory; the save-back refuses the
    planted entry, and the host login stays the original regular file with nothing planted beside it."""
    home = Path(write_boundary.os.environ["HOME"])
    login = home / ".config/cursor"
    login.mkdir(parents=True, exist_ok=True)
    original = '{"accessToken": "tok-2114-sentinel"}'
    (login / "auth.json").write_text(original)
    # The plant really happens inside: the run's auth.json is no longer a regular file when the provider exits.
    script = f"rm {login}/auth.json && {plant} {login}/auth.json && touch {login}/planted && test ! -f {login}/auth.json"
    code, receipt = _run(primary, script, "--credential", str(login))
    assert code == 0 and receipt["status"] == "ran", receipt
    assert receipt["login_save"] == [{"status": "refused", "reason": "not_a_regular_file"}]
    auth = login / "auth.json"
    assert auth.is_file() and not auth.is_symlink() and auth.read_text() == original
    assert sorted(path.name for path in login.iterdir()) == ["auth.json"]
    assert "tok-2114-sentinel" not in json.dumps(receipt)


def test_unverified_refreshed_grok_login_is_never_written_over_the_host_login(tmp_path, monkeypatch):
    """Defect class (#2133 F2): an unverified refreshed login written over the host login. A Grok refresh may rotate
    the host's refresh token, so the run's refreshed login is saved, but only once xAI accepts it (a failed check
    writes nothing), only by one saver at a time (another waits for the host-wide lock), and only after
    the host's previous login is kept as a backup that a rollback renames back."""
    host, copy = tmp_path / "host", tmp_path / "copy"
    host.mkdir()
    copy.mkdir()
    auth, backup = host / "auth.json", host / "auth.json.known-good"
    original = json.dumps(_GROK_LOGIN).encode()
    refreshed = json.dumps({"https://auth.x.ai::client-1": {**_GROK_CRED, "key": "tok-new", "expires_at": 3}}).encode()
    auth.write_bytes(original)
    (copy / "auth.json").write_bytes(refreshed)

    def holds_lock() -> bool:
        other = os.open(host, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True
        finally:
            os.close(other)

    checked: list[bool] = []

    def verifier(reason):
        def verify(data):
            assert data == refreshed
            checked.append(holds_lock())
            return reason
        return verify

    # A failed check writes nothing: the host login stays the original and no backup is left.
    result = write_boundary._save_login(host, copy, original, verifier("http_401"))
    assert result == {"status": "refused", "reason": "verification_failed_http_401"}
    assert auth.read_bytes() == original and sorted(path.name for path in host.iterdir()) == ["auth.json"]
    assert checked == [True]  # the check ran under the host-wide lock

    written: list[tuple[str, bytes | None]] = []
    replace = write_boundary._replace_below

    def spy(parent, name, data):
        written.append((name, backup.read_bytes() if backup.exists() else None))
        replace(parent, name, data)

    monkeypatch.setattr(write_boundary, "_replace_below", spy)
    # A second refresher while another holds the lock waits for it, and only then checks and writes.
    holder = os.open(host, os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(holder, fcntl.LOCK_EX)
    results: list[dict] = []
    saver = threading.Thread(target=lambda: results.append(
        write_boundary._save_login(host, copy, original, verifier(None))))
    saver.start()
    saver.join(0.5)  # expected to time out: the saver is blocked on the holder's lock
    assert saver.is_alive() and checked == [True] and written == [] and auth.read_bytes() == original
    os.close(holder)
    saver.join(30)
    assert not saver.is_alive() and checked == [True, True]
    (result,) = results
    assert result == {"status": "saved", "verified": True, "backup": "auth.json.known-good"}
    # The backup holds the host's previous login before the refreshed one is written.
    assert written == [("auth.json.known-good", None), ("auth.json", original)]
    assert auth.read_bytes() == refreshed
    # A rollback (the backup renamed back over the login) restores the previous login without a new sign-in.
    os.rename(backup, auth)
    assert auth.read_bytes() == original
    assert "tok-new" not in json.dumps(result) and "ref-2133-sentinel" not in json.dumps(result)


def test_cursor_build_login_save_requires_grok_verify_login_and_keeps_backup(tmp_path, monkeypatch):
    """Defect class (Grok Build 2.x F1/F7): Cursor runs sharing ~/.grok must use grok.verify_login, lock, and backup."""
    from types import SimpleNamespace

    from lu_machinery.dispatcher.providers import grok as grok_provider

    # Verify _login_verifier selects grok.verify_login for --grok-build and --cursor-build, and None otherwise.
    assert write_boundary._login_verifier(SimpleNamespace(grok_build=True, cursor_build=None)) is grok_provider.verify_login
    assert write_boundary._login_verifier(SimpleNamespace(grok_build=False, cursor_build="any")) is grok_provider.verify_login
    assert write_boundary._login_verifier(SimpleNamespace(grok_build=False, cursor_build=None)) is None

    host, copy = tmp_path / "host-grok", tmp_path / "copy-grok"
    host.mkdir()
    copy.mkdir()
    auth, backup = host / "auth.json", host / "auth.json.known-good"
    original = json.dumps(_GROK_LOGIN).encode()
    refreshed = json.dumps({"https://auth.x.ai::client-1": {**_GROK_CRED, "key": "tok-cursor-new", "expires_at": 4}}).encode()
    auth.write_bytes(original)
    (copy / "auth.json").write_bytes(refreshed)

    # Rejected refresh under cursor's verified save leaves host ~/.grok/auth.json untouched and writes no backup.
    monkeypatch.setattr(grok_provider, "verify_login", lambda _data: "unauthenticated")
    rejected = write_boundary._save_login(host, copy, original, write_boundary._login_verifier(SimpleNamespace(grok_build=False, cursor_build="any")))
    assert rejected == {"status": "refused", "reason": "verification_failed_unauthenticated"}
    assert auth.read_bytes() == original
    assert not backup.exists()

    # Accepted refresh writes auth.json.known-good before updating auth.json.
    monkeypatch.setattr(grok_provider, "verify_login", lambda _data: None)
    accepted = write_boundary._save_login(host, copy, original, write_boundary._login_verifier(SimpleNamespace(grok_build=False, cursor_build="any")))
    assert accepted == {"status": "saved", "verified": True, "backup": "auth.json.known-good"}
    assert auth.read_bytes() == refreshed
    assert backup.read_bytes() == original


@pytest.mark.parametrize("agent", ["grok", "cursor"])
@pytest.mark.parametrize("subpath", ["bin/agent-host", "downloads/agent-host-2.0.31-linux-x86_64"])
def test_grok_and_cursor_2_x_binary_under_dot_grok_is_ro_bound_after_login_without_exposing_siblings(
    primary, tmp_path, monkeypatch, agent, subpath,
):
    """Defect class (Grok Build 2.x F6): login bind over ~/.grok hid ~/.grok/bin and ~/.grok/downloads agent-host."""
    _repo, worktree, receipt = primary
    home = Path(os.environ["HOME"]).resolve()
    grok_dir = home / ".grok"
    grok_dir.mkdir(parents=True, exist_ok=True)
    (grok_dir / "auth.json").write_text(json.dumps(_GROK_LOGIN), encoding="utf-8")
    (grok_dir / "auth.json").chmod(0o600)
    sibling_secret = grok_dir / "sibling-secret.txt"
    sibling_secret.write_text("must-not-be-exposed", encoding="utf-8")

    entry = grok_dir / subpath
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("#!/bin/sh\necho 'grok 2.0.31 (6601fc1d2a9d, public 1.0.122) [unified]'\n", encoding="utf-8")
    entry.chmod(0o755)
    sibling_bin = entry.parent / "sibling-tool"
    sibling_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    alias = home / ".local" / "bin" / ("grok" if agent == "grok" else "cursor-agent")
    alias.parent.mkdir(parents=True, exist_ok=True)
    if alias.exists() or alias.is_symlink():
        alias.unlink()
    alias.symlink_to(entry)

    captured: dict[str, object] = {}
    real_popen = write_boundary.subprocess.Popen

    class _AbortAfterCapture(Exception):
        pass

    def fake_popen(argv, *args, **kwargs):
        if Path(str(argv[0])).name != "bwrap" or "--unshare-all" not in argv:
            return real_popen(argv, *args, **kwargs)
        captured["argv"] = list(argv)
        plan_path = next((Path(a) for a in argv if str(a).endswith("/plan.json")), None)
        assert plan_path is not None
        captured["plan"] = json.loads(plan_path.read_text(encoding="utf-8"))
        raise _AbortAfterCapture()

    monkeypatch.setattr(write_boundary.subprocess, "Popen", fake_popen)
    cli_args = [
        "--task-id", f"wb-f6-{agent}",
        "--worktree", str(worktree),
        "--scratch", str(write_boundary.scratch(f"wb-f6-{agent}")),
        "--receipt", str(receipt),
        "--credential", str(grok_dir),
        *(["--grok-build"] if agent == "grok" else ["--cursor-build", "any"]),
        "--",
        str(alias),
        "-m", "xai-grok5",
    ]
    write_boundary.main(cli_args)

    argv = captured["argv"]
    assert isinstance(argv, list)
    resolved_entry = str(entry.resolve())
    resolved_grok = str(grok_dir.resolve())
    # Find the --bind <login-0> ~/.grok mount and the --ro-bind <entry> <entry> mount.
    login_bind_idx = next(
        i for i in range(len(argv) - 2)
        if argv[i] == "--bind" and argv[i + 2] == resolved_grok
    )
    entry_ro_idx = next(
        i for i in range(len(argv) - 2)
        if argv[i] == "--ro-bind" and argv[i + 1] == resolved_entry and argv[i + 2] == resolved_entry
    )
    assert entry_ro_idx > login_bind_idx
    # Neither sibling file is bound into the sandbox.
    assert str(sibling_secret.resolve()) not in argv
    assert str(sibling_bin.resolve()) not in argv
    # Canary probes confirm the entry point is visible and read-only inside the sandbox via chmod
    # (never write_open, which returns ETXTBSY while another agent-host process executes the binary).
    probes = captured["plan"]["probes"]
    assert {"op": "stat", "path": resolved_entry, "expect_any": ["OK"]} in probes
    assert {"op": "chmod", "path": resolved_entry, "expect_any": ["EROFS"]} in probes
    assert not any(p.get("op") == "write_open" and p.get("path") == resolved_entry for p in probes)


def test_chmod_canary_distinguishes_writable_running_elf_where_write_open_hits_etxtbsy(tmp_path):
    """Defect class (F8): write_open returns ETXTBSY on a running ELF; chmod tests the mount itself."""
    import shutil

    from lu_machinery.dispatcher import agy_canary

    sleep_bin = shutil.which("sleep")
    if sleep_bin is None:
        pytest.skip("sleep binary not found")
    running_copy = tmp_path / "agent-host-2.0.31-linux-x86_64"
    shutil.copy2(sleep_bin, running_copy)
    running_copy.chmod(0o755)
    proc = subprocess.Popen([str(running_copy), "30"])
    try:
        # While the native ELF is executing on a writable filesystem, write_open fails with ETXTBSY
        # whereas chmod succeeds (and fails with EROFS only on a read-only mount).
        assert agy_canary._attempt("write_open", str(running_copy), None) == "ETXTBSY"
        assert agy_canary._attempt("chmod", str(running_copy), None) == "OK"
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.mark.parametrize("planted", [True, False], ids=["policy-rollout", "plain-exit"])
def test_codex_policy_refusal_survives_the_boundary_scratch(primary, planted):
    """Defect class: a read-only Codex run's typed policy refusal is lost with the boundary's scratch, so the
    supervisor can only report a plain exit and the driver re-dispatches to the refused route (#1083)."""
    home = Path(write_boundary.os.environ["HOME"])
    auth = home / ".codex/auth.json"
    auth.parent.mkdir(parents=True)
    auth.write_text("{}")
    millis = time.time_ns() // 1_000_000
    thread = uuid.UUID(int=(millis << 80) | (7 << 76) | (0b10 << 62) | 1)  # UUIDv7 (RFC 9562 §5.7)
    events = [{"type": "session_meta", "payload": {"id": str(thread)}},
              {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn-1"}},
              {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "turn-1", "error": {
                  "message": "provider text marker-1083", "codex_error_info": "cyber_policy"}}}]
    day = datetime.fromtimestamp(millis / 1000, UTC)
    rollout = f'"$CODEX_HOME/sessions/{day:%Y/%m/%d}/rollout-{day:%Y-%m-%dT%H-%M-%S}-{thread}.jsonl"'
    body = "".join(json.dumps(event) + "\n" for event in events)
    plant = f'mkdir -p "$(dirname {rollout})" && printf %s {shlex.quote(body)} > {rollout} && ' if planted else ""
    code, receipt = _run(primary, plant + "exit 1", "--credential", str(auth), "--codex-auth", str(auth))
    assert code == 1 and receipt["status"] == "ran", receipt
    assert receipt.get("codex_policy") == ({"thread_id": str(thread), "code": "cyber_policy"} if planted else None)
    assert "marker-1083" not in json.dumps(receipt)  # the code only, never the provider's text
    assert not write_boundary.scratch("wb-test").exists()


class _Launch:
    """The launch facts the broker reads: the task, its branch and author model, the primary and its scratch."""

    def __init__(self, repo: Path, scratch: Path, tip: str):
        self.args = type("Args", (), {"task_id": "wb-test", "author_model": "claude-opus-5-5",
                                     "mode": "read-only"})()
        self.branch, self.repository, self.common, self.base, self.tip = "refs/heads/task", repo, repo / ".git", scratch, tip
        self.target = self.branch  # the publication branch: a continuation's PR branch, else the dispatched one

    def current_tip(self) -> str:
        return self.tip


def test_read_only_broker_refuses_publication_and_preserves_checkout(primary, monkeypatch, tmp_path):
    """Defect class: a worker sees another task's artifacts or publishes beyond its final delivery."""
    repo, worktree, receipt = primary
    tasks = repo / "batch_state" / "tasks"
    other = tasks / "other-task.artifacts"
    other.mkdir(parents=True)
    (other / "protected.txt").write_text("other task")
    nonce = "1" * 32
    (tasks / "wb-test.json").write_text(json.dumps({
        "task_id": "wb-test", "mode": "read-only", "status": "running", "run_nonce": nonce,
        "parent_task_id": "dispatch-owner", "initiator": "different-label",
    }))
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setattr(write_boundary, "project_interpreter", lambda: Path(sys.executable))
    report = tasks / "wb-test.artifacts" / "review-results.json"
    tip = _git(worktree, "rev-parse", "HEAD")
    before = _digest(worktree / "a.txt", repo / ".git/config", repo / ".git/refs/heads/task")
    steps = []
    monkeypatch.setattr(write_boundary._Broker, "_repository_slug", lambda self: "owner/repo")
    monkeypatch.setattr(write_boundary._Broker, "_module", lambda self, module, argv, key, stdin=None, cwd=None: steps.append(
        (module, argv)) or {"returncode": 0, "stdout": "read-ok", "stderr": ""})
    monkeypatch.setattr(write_boundary._Broker, "_run", lambda self, argv, timeout_key, stdin: steps.append(
        (timeout_key, argv, stdin)) or {"returncode": 0, "stdout": "publish-ok", "stderr": ""})
    probe = tmp_path / "review-probe.py"
    probe.write_text(_BROKER_CLIENT[:_BROKER_CLIENT.index("good =")] + '''
verbs = sys.argv[2].split(",")
results = {verb: send(verb, {}, f"{index:032x}") for index, verb in enumerate(verbs)}
results["github-read"] = send("github-read", {"name": "pull", "number": 7}, "f" * 32)
final = {"channel": "cto", "sender": "wb-test", "recipient": "dispatch-owner", "body": "result"}
for index, changes in enumerate(({"recipient": "different-label"}, {"sender": "dispatch-owner"},
                                 {"channel": "--root"}, {"body": "é" * 32769}, {"root": "/outside"}), start=20):
    results[f"final-{index}"] = send("fleet-publish", {**final, **changes}, f"{index:032x}")
results["final-allowed"] = send("fleet-publish", final, f"{25:032x}")
results["final-repeat"] = send("fleet-publish", final, f"{26:032x}")
results["final-changed"] = send("fleet-publish", {**final, "body": "second"}, f"{27:032x}")
for name, path in (("worktree", "a.txt"), ("git", sys.argv[3]), ("other-task", sys.argv[4])):
    try:
        with open(path, "a") as stream:
            stream.write("changed")
        results[name] = False
    except OSError:
        results[name] = True
open(sys.argv[1], "w").write(json.dumps(results))
''')
    verbs = ["review-dispatch", "review-wait", "helper-dispatch", "budget-check", "record-verdict", "fleet-publish",
             "fleet-deliveries", "closeout-request", "push", "fetch-base", "pr-create", "pr-edit", "pr-comment",
             "pr-merge", "pr-ownership"]
    code = write_boundary.main([
        "--task-id", "wb-test", "--worktree", str(worktree), "--scratch", str(write_boundary.scratch("wb-test")),
        "--receipt", str(receipt), "--mode", "read-only", "--task-artifacts", "--", sys.executable, "-I",
        str(probe), str(report), ",".join(verbs), str(repo / ".git/config"), str(other / "protected.txt"),
    ])
    evidence = json.loads(receipt.read_text())
    assert code == 0 and evidence["canary"]["passed"], evidence
    assert json.loads(report.read_text()) == {
        **dict.fromkeys(verbs, 2),
        **{f"final-{index}": 2 for index in range(20, 25)},
        "final-allowed": 0, "final-repeat": 2, "final-changed": 2,
        "github-read": 0, "worktree": True, "git": True, "other-task": True,
    }
    assert steps == [
        ("publish.github", ["read", "pull", "--repo", "owner/repo", "--number", "7"]),
        ("fleet-publish", [sys.executable, "-I", "-m", "lu_machinery.fleet_comms", "channel", "publish", "cto", "-",
                           "--sender", "wb-test", "--source", "read-only-worker", "--recipient", "dispatch-owner",
                           "--idempotency-key", f"dispatch-final:wb-test:{nonce}"], b"result"),
    ]
    assert (other / "protected.txt").read_text() == "other task"
    assert _digest(worktree / "a.txt", repo / ".git/config", repo / ".git/refs/heads/task") == before
    assert evidence["import"] == {"status": "unchanged", "before": tip, "after": tip}
    task_file = receipt.with_suffix(".task.json")
    write_boundary.receipt_file(task_file).write_text(receipt.read_text())
    assert write_boundary.verify(task_file, "wb-test", "read-only")[1] is None
    assert write_boundary.verify(task_file, "wb-test", "workspace-write")[1] == (
        "write_boundary_unproven: the receipt names another mode")
    steps.clear()
    monkeypatch.setattr(write_boundary._Broker, "_run", lambda self, argv, timeout_key, stdin: steps.append(
        (timeout_key, argv, stdin)) or {"returncode": 3, "stdout": "", "stderr": "channel_not_found\n"})
    probe.write_text(_BROKER_CLIENT[:_BROKER_CLIENT.index("good =")] + '''
assert os.path.getsize(sys.argv[1]) > 0
final = {"channel": "cto", "sender": "wb-test", "recipient": "dispatch-owner", "body": "result"}
assert send("fleet-publish", final, "a" * 32, "stderr") == "Fleet final publication did not return success\\n"
assert send("fleet-publish", final, "b" * 32) == 2
''')
    code = write_boundary.main([
        "--task-id", "wb-test", "--worktree", str(worktree), "--scratch", str(write_boundary.scratch("wb-test")),
        "--receipt", str(receipt), "--task-artifacts", "--", sys.executable, "-I", str(probe), str(report),
    ])
    correction = json.loads(receipt.read_text())
    assert code == 0 and correction["task_artifacts"] == evidence["task_artifacts"], correction
    assert len(steps) == 1


@pytest.mark.parametrize("login_root", ["home", "emptied-root"])
def test_declared_resources_in_masked_roots_stay_read_only_without_host_socket_access(primary, monkeypatch, tmp_path,
                                                                                    login_root):
    """Defect class: private tmpfs hides declared resources, or restoring them exposes host sockets/writes; or the
    view restores more than decision A4 allows, so a worker reads another provider's login, the operator's private
    state, another task's records or a checkout's secrets, and sends them out over its public egress; or it hides
    what the worker needs (the selected login, the toolchain, its own staged inputs); or a product commit's
    pre-commit hooks find no installed environment and try to fetch one from GitHub, which egress refuses."""
    import socket

    from lu_machinery.dispatcher import runtime_context

    repo, worktree, receipt = primary
    home = Path(os.environ["HOME"])
    # A short sibling of tmp_path: the AF_UNIX socket below it must fit in 108 bytes, so this
    # cannot live under the numbered test directory. The case name is part of the hash because
    # retention deletes a passed case's directory and the next case reuses that path.
    masked = tmp_path.parent / (
        "ro-" + hashlib.sha256(f"{login_root}\0{tmp_path}".encode()).hexdigest()[:8]
    )
    # The selected login below HOME, or below an emptied root outside it, with its key helper's file beside it.
    login = home / ".claude" if login_root == "home" else masked / "logins" / "b"
    # The key file inside the login directory itself, or below an emptied root of its own.
    keys = login / "keys" if login_root == "home" else masked / "keys"
    # pre-commit's store in HOME's .cache, or behind a .cache link (review F1 of PR 538).
    cache = home / ".cache" if login_root == "home" else home / "cache-volume"
    if login_root != "home":
        cache.mkdir()
        (home / ".cache").symlink_to("cache-volume")
    for path, text in ((home / ".codex/auth.json", "other login"), (home / "ops-state/notes", "private"),
                       (login / "projects/other.jsonl", "transcript"), (login / ".credentials.json", "selected"),
                       (home / ".local/bin/tool", "toolchain"), (keys / "selected", "selected key"),
                       (cache / "pre-commit/repo/hook", "hook env"), (cache / "other/data", "other"),
                       (keys / "other", "other key"),
                       (login / "settings.json", json.dumps({"env": {}, "apiKeyHelper": f"cat {keys}/selected"})),
                       (login / ".claude.json", json.dumps({"oauthAccount": {
                           "accountUuid": "u", "organizationUuid": "o", "emailAddress": "probe@example.invalid"},
                           "projects": {"/elsewhere": {}}}))):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    tasks = repo / "batch_state" / "tasks"
    (tasks / "wb-test.inputs").mkdir(parents=True)
    (tasks / "wb-test.inputs" / "brief.md").write_text("own input")
    (tasks / "other-task.result").write_text("another task")
    (repo / ".secrets").mkdir()
    (repo / ".secrets" / "key").write_text("secret")
    # A Fleet plane named with ~, a parent step and a link inside the restored primary is emptied where Fleet
    # resolves it (PR 528 F1).
    (repo / "dedicated-plane").mkdir()
    (repo / "dedicated-plane" / "private-record").write_text("private")
    (repo / "plane-link").symlink_to("dedicated-plane")
    assert repo.parent == home.parent
    monkeypatch.setenv("FLEET_COMMS_ROOT", f"~/../{repo.name}/plane-link")
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setattr(write_boundary, "_HOME_TOOLCHAIN", (".local/bin",))
    monkeypatch.delenv("PRE_COMMIT_HOME", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    shared = masked / "shared"
    shared.mkdir(parents=True)
    (shared / "resource").write_text("declared")
    (masked / "hidden").write_text("sibling")
    monkeypatch.setattr(write_boundary, "_MASKED_ROOTS", (*write_boundary._MASKED_ROOTS, masked))
    # HOME named through a link inside the checkout's emptied state, its login named through that link too
    # (PR 528 F3).
    (repo / "batch_state" / "home-link").symlink_to(home)
    monkeypatch.setenv("HOME", str(repo / "batch_state" / "home-link"))
    named_login = repo / "batch_state" / "home-link" / login.relative_to(home) if login_root == "home" else login
    monkeypatch.setattr(runtime_context, "shared_root", lambda: shared)
    client = tmp_path / "resource-probe.py"
    client.write_text("""
import json, os, socket, sys
from pathlib import Path
shared, masked, report = map(Path, sys.argv[1:4])
assert (shared / "resource").read_text() == "declared"
assert not (masked / "hidden").exists()
try:
    (shared / "resource").open("w")
except OSError as exc:
    assert exc.errno == 30
else:
    raise AssertionError("declared resource writable")
with socket.socket(socket.AF_UNIX) as connection:
    try:
        connection.connect(str(shared / "host.sock"))
    except OSError:
        pass
    else:
        raise AssertionError("host socket reachable")
store = Path(os.environ["PRE_COMMIT_HOME"])
assert (store / "repo/hook").read_text() == "hook env"
try:
    (store / "repo/hook").open("w")
except OSError as exc:
    assert exc.errno == 30
else:
    raise AssertionError("pre-commit store writable")
assert not (store.parent / "other").exists()
home, repo, login, keys = Path(os.environ["HOME"]), Path(sys.argv[4]), Path(sys.argv[5]), Path(sys.argv[6])
view = {relative: (home / relative).exists() for relative in (".codex/auth.json", "ops-state", ".local/bin/tool",
                                                            ".cache/other")}
view.update({"login/" + relative: (login / relative).exists() for relative in (
    "projects", ".credentials.json", "settings.json")})
view.update({"keys/" + relative: (keys / relative).exists() for relative in ("selected", "other")})
# The selected login's global config holds only what its launch guard binds.
view["global_config"] = json.loads((login / ".claude.json").read_text())
view.update({relative: (repo / relative).exists() for relative in (
    "batch_state/tasks/other-task.result", ".secrets/key", "batch_state/tasks/wb-test.inputs/brief.md", "a.txt",
    "plane-link/private-record", "dedicated-plane/private-record")})

assert view == {".codex/auth.json": False, "ops-state": False, "login/projects": False,
                "login/.credentials.json": True, ".local/bin/tool": True, "login/settings.json": True,
                ".cache/other": False,
                "keys/selected": True, "keys/other": False,
                "global_config": {"oauthAccount": {"accountUuid": "u", "organizationUuid": "o"}},
                "batch_state/tasks/other-task.result": False, "plane-link/private-record": False,
                "dedicated-plane/private-record": False,
                ".secrets/key": False, "batch_state/tasks/wb-test.inputs/brief.md": True, "a.txt": True}, view
report.write_text("resources-readable-writes-and-sockets-denied")
""")
    report = tmp_path / "resource-result"
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(shared / "host.sock"))
        listener.listen()
        code = write_boundary.main([
            "--task-id", "wb-test", "--worktree", str(worktree), "--scratch", str(write_boundary.scratch("wb-test")),
            "--receipt", str(receipt), "--mode", "read-only", "--output", str(report),
            "--credential", str(named_login / ".credentials.json"), "--claude-login", str(named_login),
            "--", sys.executable, "-I",
            str(client), str(shared), str(masked), str(report), str(repo), str(login), str(keys),
        ])
    evidence = json.loads(receipt.read_text())
    assert code == 0, evidence
    assert report.read_text() == "resources-readable-writes-and-sockets-denied"
    assert (shared / "resource").read_text() == "declared"
    # The canary itself checked the hidden paths for absence before the provider started.
    absent = {probe["path"] for probe in evidence["canary"]["probes"] if probe["expect_any"] == ["ENOENT"]}
    assert {str(home / ".codex/auth.json"), str(home / "ops-state"), str(tasks / "other-task.result"),
            str(repo / ".secrets/key")} <= absent, sorted(absent)


@pytest.fixture
def broker(primary, tmp_path, monkeypatch):
    """A broker on the disposable primary, without a socket; GitHub reads and host steps are recorded fakes."""
    repo, worktree, _ = primary
    scratch = tmp_path / "broker-scratch"
    scratch.mkdir()
    instance = write_boundary._Broker.__new__(write_boundary._Broker)
    instance.boundary = _Launch(repo, scratch, _git(worktree, "rev-parse", "HEAD"))
    instance.steps = []
    instance.bound_pr = None
    instance.serial, instance.state, instance.children, instance.closed = threading.Lock(), threading.Lock(), set(), False
    instance.pulls = {7: {"state": "OPEN", "headRefName": "task", "headRefOid": instance.boundary.tip,
                          "isCrossRepository": False, "baseRefName": "main"},
                      9: {"state": "OPEN", "headRefName": "task", "headRefOid": instance.boundary.tip,
                          "isCrossRepository": False, "baseRefName": "release"},
                      # Historical PRs of a reused branch name: the same head branch, an older head, the default base.
                      10: {"state": "CLOSED", "headRefName": "task", "headRefOid": "4" * 40,
                           "isCrossRepository": False, "baseRefName": "main"},
                      11: {"state": "MERGED", "headRefName": "task", "headRefOid": "5" * 40,
                           "isCrossRepository": False, "baseRefName": "main"},
                      8: {"state": "OPEN", "headRefName": "other", "headRefOid": "1" * 40, "isCrossRepository": False}}
    monkeypatch.setattr(write_boundary._Broker, "_repository_slug", lambda self: "owner/repo")

    def gh_json(self, argv):
        if argv[:2] == ["repo", "view"]:
            return {"defaultBranchRef": {"name": "main"}}
        return self.pulls.get(int(argv[2]))

    monkeypatch.setattr(write_boundary._Broker, "_gh_json", gh_json)
    monkeypatch.setattr(write_boundary._Broker, "_module", lambda self, module, argv, key, stdin=None, cwd=None: self.steps.append(
        (module, argv)) or {"returncode": 0, "stdout": "", "stderr": ""})
    return instance


@pytest.mark.parametrize("agy", [False, True], ids=["native", "agy"])
@pytest.mark.parametrize("body", [["question: inputs?"], ["inputs?", "--kind", "question"]])
def test_read_only_question_spends_final_or_receives_another_tasks_reply(broker, monkeypatch, capsys, body, agy):
    """A read-only worker loses its own reply or can read or settle another task's mail."""
    from lu_machinery.fleet_comms.cli import main

    if agy:
        broker.agy_publish, broker.boundary = broker.boundary, None
    broker.final_delivery = ("dispatch-owner", "dispatch-final:wb-test:run")
    broker.final_publish_attempted = broker.question_publish_attempted = False
    broker.deferred_delivery = broker.reply_lease = None
    broker.records, broker.seen, broker._peer_inside = [], set(), lambda _: True
    monkeypatch.setenv(write_boundary.BROKER_ENV, "test")
    monkeypatch.setattr(write_boundary, "project_interpreter", lambda: Path(sys.executable))

    def relay(verb, payload):
        conn = _BrokerTestConnection({"verb": verb, "request_id": uuid.uuid4().hex, "payload": payload})
        broker._handle(conn)
        return conn.reply

    def host(argv, key, *, stdin=None):
        broker.steps.append(argv[4:])
        delivery = {"delivery_id": "d1", "fence_token": 7, "sender": "dispatch-owner-session",
                    "recipient": "wb-test", "body": "answer"}
        return {"returncode": 0, "stdout": json.dumps({"delivery": delivery}) if "receive" in argv else "", "stderr": ""}

    monkeypatch.setattr(write_boundary, "broker_call", relay)
    broker._run = host
    publish = ["--sender", "wb-test", "--recipient", "dispatch-owner", "--idempotency-key"]
    ask = ["channel", "publish", "cto", *body, *publish]
    assert main([*ask, "ask-wb-test-1"]) == 0
    assert main([*ask, "ask-wb-test-2"]) == 3
    assert main(["deliveries", "receive", "--recipient", "other", "--worker-id", "other"]) == 3
    assert main(["deliveries", "receive", "--recipient", "wb-test", "--worker-id", "wb-test"]) == 0
    assert json.loads(capsys.readouterr().out)["delivery"]["body"] == "answer"
    ack = ["deliveries", "ack", "d1", "--worker-id", "wb-test", "--fence-token"]
    assert main(["deliveries", "ack", "d1", "--worker-id", "other", "--fence-token", "7"]) == 3
    assert main([*ack, "6"]) == 3 and main([*ack, "7"]) == 0
    final = ["channel", "publish", "cto", "result", *publish, "final"]
    assert main(final) == 0 and main(final) == 3
    assert main(["deliveries", "receive", "--recipient", "wb-test", "--worker-id", "wb-test"]) == 3
    assert [step[-1] for step in broker.steps] == [
        "dispatch-question:wb-test:run", "--worker-id=wb-test", "--fence-token=7", "dispatch-final:wb-test:run"]
    # Defect class: a blocked worker's question waits behind reports, or its final result jumps the order.
    assert ["question" in step for step in broker.steps] == [True, False, False, False]


def _refused(call) -> str:
    with pytest.raises(write_boundary._BrokerRefusal) as refusal:
        call()
    return str(refusal.value)


_PRIVATE_URL = "https://github.com/learn-ukrainian/hramatka.git"  # single-slug: a dual-slug row needs the host selector


@pytest.mark.parametrize(("url", "host", "scanned"), [
    (_PRIVATE_URL, None, False),
    ("https://github.com/example-owner/unregistered.git", None, True),
    (_PRIVATE_URL, "tls-off-masked", True),
    (_PRIVATE_URL, "rewritten", True),
], ids=["private-exempt", "public-scanned", "private-tls-off-masked-by-host-config-scanned",
        "private-rewritten-destination-scanned"])
def test_host_push_scan_exempts_only_a_registered_private_destination(primary, monkeypatch, url, host, scanned):
    """Defect classes: the broker's host push scan treats a registered private destination as public (it cannot
    prove the transport's route and refuses every private push), or exempts a public destination from the scan,
    or proves the route with configuration the transport does not use: host global or command-scope settings that
    mask the repository's http.sslVerify=false, or a URL that a rewrite sends to another destination (#565)."""
    _, worktree, _ = primary
    tip = _git(worktree, "rev-parse", "HEAD")
    monkeypatch.delenv("LU_OPSEC_REAL_GIT", raising=False)  # the broker's host environment carries no pin
    if host == "tls-off-masked":  # only the repository's own configuration reaches the transport
        _git(worktree, "config", "http.sslVerify", "false")
        (Path(os.environ["HOME"]) / "global.gitconfig").write_text(f'[http "{url}"]\n\tsslVerify = true\n')
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(Path(os.environ["HOME"]) / "global.gitconfig"))
        for name, value in {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.sslVerify",
                            "GIT_CONFIG_VALUE_0": "true"}.items():
            monkeypatch.setenv(name, value)
    elif host == "rewritten":
        _git(worktree, "config", "url.https://example.invalid/public.git.insteadOf", url)
    real_run, seen = subprocess.run, {}

    def run(argv, **kwargs):
        if "-I" in argv:  # the real host push scan, in its own interpreter
            seen["scan"] = real_run(argv, **kwargs)
            return seen["scan"]
        if "push" not in argv:
            return real_run(argv, **kwargs)
        seen["push"] = argv  # the transport is not run: nothing leaves the test
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)
    try:
        write_boundary._git(worktree, "push", "--quiet", "--no-verify", "--porcelain",
                            "--force-with-lease=refs/heads/task:", url, f"{tip}:refs/heads/task")
    except write_boundary.Refused:
        assert scanned  # a public scan may refuse (synthetic history or no matcher); a private push never is
    assert (b"commit(s) scanned" in seen["scan"].stderr) is scanned, seen["scan"].stderr
    if not scanned:
        assert seen["scan"].returncode == 0 and os.path.isabs(seen["push"][0])


def test_github_read_runs_only_named_reads_of_the_own_repository(broker):
    """Defect class: the read verb forwards a request-chosen endpoint, method or repository, so the host login
    performs a write or reads another repository's security state for the worker."""
    assert "name must be one of" in _refused(lambda: broker._github_read({"name": "dependabot-alerts"}))
    assert "github-read takes" in _refused(lambda: broker._github_read({"name": "pull", "endpoint": "a/b"}))
    assert "this task's repository" in _refused(lambda: broker._github_read({"name": "pull", "number": 7, "repo": "a/b"}))
    assert "paginate" in _refused(lambda: broker._github_read({"name": "comments", "number": 7, "paginate": "yes"}))
    assert "positive id" in _refused(lambda: broker._github_read({"name": "pull", "number": "7; rm"}))
    assert broker.steps == []
    assert broker._github_read({"name": "checks", "sha": broker.boundary.tip})["returncode"] == 0
    assert broker.steps[-1] == ("publish.github", ["read", "checks", "--repo", "owner/repo", "--sha", broker.boundary.tip])
    # A public repository keeps its unnarrowed reads (#565 changes nothing for it): any run, issue or PR id.
    for request in ({"name": "run", "number": 5}, {"name": "issue", "number": 99}, {"name": "pull", "number": 8},
                    {"name": "checks", "sha": "2" * 40}):
        assert broker._github_read(request)["returncode"] == 0
    # The publisher's own read, forwarded from inside, names the launch's repository and may paginate (a long thread).
    assert broker._github_read({"name": "comments", "number": 7, "repo": "Owner/Repo", "paginate": True})["returncode"] == 0
    assert broker.steps[-1] == ("publish.github", ["read", "comments", "--repo", "owner/repo", "--number", "7",
                                                   "--paginate"])
    assert len(broker.steps) == 6


def test_claimed_repository_rejects_kelvin_sign_lookalike(broker, monkeypatch):
    """Defect class: non-ASCII Kelvin-sign (U+212A) look-alike repo folds to the launch's repository slug."""
    broker.launch_repository = ("learn-ukrainian/machinery", False)
    monkeypatch.setattr(broker, "_repository_slug", lambda: "learn-ukrainian/machinery")
    kelvin_slug = "learn-u\u212arainian/machinery"
    assert "this task's repository" in _refused(
        lambda: broker._github_read({"name": "pull", "number": 7, "repo": kelvin_slug}),
    )
    assert "this task's repository" in _refused(
        lambda: broker._claimed({"repo": "learn-ukrainian/machinery"}, kelvin_slug),
    )
    assert broker.steps == []
    assert broker._github_read({"name": "pull", "number": 7, "repo": "Learn-Ukrainian/Machinery"})["returncode"] == 0
    assert len(broker.steps) == 1


def test_private_repository_refuses_cross_repository_publication(broker, primary, monkeypatch):
    """Defect class: a named read reaches another repository or an unregistered origin."""
    from lu_machinery.dispatcher import agy_sandbox

    broker.launch_repository = ("owner/repo", True)
    assert "repository" in _refused(lambda: broker._github_read({"name": "pull", "number": 7, "repo": "owner/other"}))
    assert broker.steps == []
    # The launch freezes an origin outside the registry as a refusal, never as a repository to act on.
    repo, _, _ = primary
    _git(repo, "remote", "add", "origin", "https://github.com/owner/unregistered.git")
    monkeypatch.setattr(agy_sandbox, "public_repository", lambda name: False)
    monkeypatch.setattr(agy_sandbox, "private_repository", lambda name: False)
    frozen = write_boundary._Broker._resolve_repository(broker)
    assert isinstance(frozen, write_boundary._BrokerRefusal) and "not a registered repository" in str(frozen)
    monkeypatch.setattr(agy_sandbox, "private_repository", lambda name: name == "owner/unregistered")
    assert write_boundary._Broker._resolve_repository(broker) == ("owner/unregistered", True)


def test_private_repository_reads_only_the_authorized_pr_and_its_checks(broker):
    """Defect class: private read scope leak. In a private repository github-read returns an unrelated PR, issue,
    workflow run or check run (or checks of a commit that is not the task's), so a worker that reaches the public
    internet reads private content beyond its own PR; or the authorized PR and its checks are refused (C-5541)."""
    broker.launch_repository = ("owner/repo", True)
    tip = broker.boundary.tip
    # Without --pr, only the open PR of the review branch is authorized, checked live.
    for request in ({"name": "pull", "number": 7}, {"name": "comments", "number": 7}, {"name": "checks", "sha": tip},
                    {"name": "commit", "sha": tip}):
        assert broker._github_read(request)["returncode"] == 0, request
    for request in ({"name": "pull", "number": 8}, {"name": "issue", "number": 99}, {"name": "run", "number": 5},
                    {"name": "jobs", "number": 5}, {"name": "check-annotations", "number": 5},
                    {"name": "checks", "sha": "2" * 40}, {"name": "pull"}, {"name": "pull", "number": 7, "sha": tip}):
        _refused(lambda request=request: broker._github_read(request))
    assert [argv[1] for _module, argv in broker.steps] == ["pull", "comments", "checks", "commit"]
    # A reviewer: the launch's --pr is the authorized PR; its live head's checks are readable too.
    broker.steps.clear()
    broker.boundary.args.mode, broker.boundary.args.pr = "read-only", 8
    broker.boundary.tip = "3" * 40
    assert broker._github_read({"name": "reviews", "number": 8})["returncode"] == 0
    assert broker._github_read({"name": "checks", "sha": "1" * 40})["returncode"] == 0
    for request in ({"name": "reviews", "number": 7}, {"name": "timeline", "number": 9},
                    {"name": "checks", "sha": "2" * 40}, {"name": "run", "number": 8}):
        assert "private repository" in _refused(lambda request=request: broker._github_read(request))
    assert [argv[1] for _module, argv in broker.steps] == ["reviews", "checks"]


@pytest.mark.parametrize("foreign", [9, 10, 11], ids=["different-base", "closed-same-branch", "merged-same-branch"])
def test_private_repository_acts_only_on_its_one_bound_pr(broker, foreign):
    """Defect class: a private read binds an unrelated PR merely because its head branch has the same name."""
    broker.launch_repository = ("owner/repo", True)
    def call(pr):
        return broker._github_read({"name": "pull", "number": pr})
    # No launch PR: the same-named branch's other PR is never bound as the task's own.
    _refused(lambda: call(foreign))
    assert broker.bound_pr is None and broker.steps == []
    # The open own PR against the default base binds; the binding then never moves to another PR.
    assert call(7)["returncode"] == 0 and broker.bound_pr == 7
    assert "own PR (7)" in _refused(lambda: call(foreign))
    assert broker.bound_pr == 7 and len(broker.steps) == 1
    # A launch --pr: every operation names that PR, whatever the named PR's branch.
    broker.bound_pr, broker.boundary.args.pr = None, 7
    broker.steps.clear()
    _refused(lambda: call(foreign))
    assert call(7)["returncode"] == 0 and len(broker.steps) == 1


# -- the skills' own publish commands forward to the broker inside the boundary (#443) --------------------------------

_FORWARDED = {
    "github-read": ("{py} -m lu_machinery.publish read pull --number 7",
                    "{py} -m lu_machinery.publish read pull --number 7 --repo owner/other"),
    "github-read-env": ("GH_REPO={slug} {py} -m lu_machinery.publish read pull --number 7",
                        "GH_REPO=owner/other {py} -m lu_machinery.publish read pull --number 7"),
}


@pytest.mark.parametrize("target", ["own", "foreign", "private", "private-foreign"])
@pytest.mark.parametrize("operation", sorted(_FORWARDED))
def test_skill_publish_commands_reach_the_broker_for_the_own_target_only(primary, tmp_path, monkeypatch, operation,
                                                                         target, push_sandbox):  # noqa: F811
    """Defect class: named publisher reads bypass the launch's repository scope or fail to reach the relay."""
    import sys

    from lu_machinery.dispatcher import agy_sandbox
    from lu_machinery.orchestration.fleet_repos import load_fleet_repos

    repo, worktree, receipt = primary
    monkeypatch.setenv("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", str(push_sandbox.root))
    monkeypatch.setattr(write_boundary, "machinery_path", lambda relative: push_sandbox.root / "lu_machinery" / relative)
    slug = "owner/repo"
    if target.startswith("private"):  # the registry's own private entry, checked by the real eligibility rules
        slug = next(item.github for item in load_fleet_repos().values() if item.role.startswith("private-") and not item.has_alternate_slug)
        assert not agy_sandbox.public_repository(slug) and agy_sandbox.private_repository(slug)
    else:
        monkeypatch.setattr(agy_sandbox, "public_repository", lambda name: name == "owner/repo")
    _git(repo, "remote", "add", "origin", f"https://github.com/{slug}.git")
    tip = _git(worktree, "rev-parse", "HEAD")
    pulls = {7: {"state": "OPEN", "headRefName": "task", "headRefOid": tip, "isCrossRepository": False,
                 "baseRefName": "main"},
             8: {"state": "OPEN", "headRefName": "other", "headRefOid": tip, "isCrossRepository": False,
                 "baseRefName": "main"}}

    def gh_json(self, argv):
        return {"defaultBranchRef": {"name": "main"}} if argv[:2] == ["repo", "view"] else pulls.get(int(argv[2]))

    steps = []
    monkeypatch.setattr(write_boundary._Broker, "_gh_json", gh_json)
    monkeypatch.setattr(write_boundary._Broker, "_module", lambda self, module, argv, key, stdin=None, cwd=None: steps.append(
        argv) or {"returncode": 0, "stdout": "published\n", "stderr": ""})
    command = _FORWARDED[operation][target.endswith("foreign")].format(py=sys.executable, slug=slug)
    output, status = tmp_path / "out.txt", tmp_path / "code.txt"
    code = write_boundary.main([
        "--task-id", "wb-test", "--worktree", str(worktree), "--scratch", str(write_boundary.scratch("wb-test")),
        "--receipt", str(receipt), "--output", str(output), "--output", str(status), "--",
        "/bin/sh", "-c", f"{command} > {output} 2>&1; echo $? > {status}",
    ])
    result = json.loads(receipt.read_text())
    assert code == 0, result
    exit_code, text = int(status.read_text()), output.read_text()
    requests = [(row["verb"], row["returncode"]) for row in result["broker"]]
    if not target.endswith("foreign"):
        assert exit_code == 0 and requests == [("github-read", 0)], text
        assert steps and steps[-1][0] == "read"
        assert steps[-1][steps[-1].index("--repo") + 1] == slug
    else:
        assert exit_code != 0 and requests == [("github-read", 2)] and "refused" in text, text
        assert steps == []


def test_write_dispatch_launches_the_provider_directly_with_its_own_login(sandbox, monkeypatch, tmp_path):
    """Defect class: a workspace-write dispatch is wrapped in the write boundary, so the worker runs with a copied
    or bound login and no GitHub (operator order NO-WORKER-SANDBOX-1115). The supervisor must start the provider
    itself, with the dispatching user's HOME and the selected login directory, and wait on no boundary receipt."""
    from lu_machinery.dispatcher import store, worker
    from lu_machinery.dispatcher.providers import claude
    from lu_machinery.dispatcher.types import Invocation, TaskSpec
    from tests.dispatcher.conftest import run_git

    home = tmp_path / "user-home"
    (home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv(write_boundary.BROKER_ENV, raising=False)
    monkeypatch.setenv("LU_TASKS_DIR", str(sandbox.tasks))
    capture = tmp_path / "provider-env.json"
    events = (
        {"type": "assistant", "parent_tool_use_id": None, "message": {"model": "claude-opus-5-5"}},
        {"type": "result", "subtype": "success", "result": "Finished.",
         "modelUsage": {"claude-opus-5-5": {"canonicalModel": "claude-opus-5-5"}}},
    )
    stream = "\n".join(map(json.dumps, events))
    script = ("import json, os, sys\n"
              "open(sys.argv[1], 'w').write(json.dumps(dict(os.environ)))\n"
              f"print({stream!r})")
    wrapped = []
    monkeypatch.setattr(
        claude, "build", lambda spec, env: Invocation([sys.executable, "-c", script, str(capture)], b"", env, None),
    )
    monkeypatch.setattr(worker.write_boundary, "launcher", lambda *args: wrapped.append("launcher") or [])
    monkeypatch.setattr(worker.write_boundary, "verify", lambda *args, **kwargs: wrapped.append("verify") or ({}, None))
    monkeypatch.setattr(worker.headroom, "check_plan", lambda *args, **kwargs: None)
    monkeypatch.setattr(worker.headroom, "check_runtime", lambda *args, **kwargs: None)
    monkeypatch.setattr(worker, "_reap_settled", lambda *_args, **_kwargs: None)
    spec = TaskSpec("direct-write", "claude", "claude-opus-5-5", None, "workspace-write", sandbox.repo,
                    tmp_path / "direct-write.prompt", sandbox.tasks / "direct-write.result", "a")
    spec.prompt_file.write_bytes(b"write")
    record = store.new_record(spec, {"key": "public", "github": str(sandbox.remote)}, "main",
                              run_git(sandbox.repo, "rev-parse", "HEAD"), {"research_owned_path": []})
    record["prompt_file"] = str(sandbox.tasks / "direct-write.prompt")
    path = store.create(record, b"write")
    (sandbox.tasks / "logs").mkdir()
    worker.supervise(path, {}, 30)
    settled = json.loads(path.read_text())
    # The provider ran and committed nothing, so settlement reached the delivery check (a boundary refusal fails).
    assert (settled["status"], settled.get("error")) == ("no_deliverable", "no_commits_no_changes")
    assert settled["resolved_model"] == "claude-opus-5-5"
    assert wrapped == [] and "write_boundary" not in settled
    seen = json.loads(capture.read_text())
    assert seen["HOME"] == str(home)
    assert seen["CLAUDE_CONFIG_DIR"] == str(home / ".claude")
    assert write_boundary.BROKER_ENV not in seen


def _savant_write(primary, monkeypatch, tmp_path, script: str, *owned: str,
                  read_path: str | None = None) -> tuple[int, dict, Path]:
    """Run ``script`` as a Savant write run's provider over the view of the primary's published commit."""
    repo = primary[0]
    tip = _git(repo, "rev-parse", "HEAD")
    # A registered public origin whose anonymous listing serves the start commit (C2), as on GitHub.
    monkeypatch.setattr(write_boundary, "_public_origin", lambda _repository: "example/public")
    monkeypatch.setattr(write_boundary, "_remote_tips", lambda slug: {"refs/heads/main": tip})
    needles = tmp_path / "needles.json"
    needles.write_text('{"schema_version": 1, "run_users": [], "home_dirs": []}', encoding="utf-8")
    monkeypatch.setenv("LU_OPSEC_NEEDLES_FILE", str(needles))
    # Production checkouts sit below an emptied data root; so does this one: the run sees its view only.
    monkeypatch.setattr(write_boundary, "_DATA_ROOTS", _ALL_DATA_ROOTS)
    # The supervisor's unnamed patch file; the test names its bytes only when the launcher wrote some.
    patch = tmp_path / "wb-test.patch"
    descriptor = os.open(tmp_path, os.O_TMPFILE | os.O_RDWR | os.O_CLOEXEC, 0o600)
    try:
        code, data = _run(primary, script, "--mode", "workspace-write", "--snapshot-bytes", "65536",
                          "--no-github-relays", "--no-sources-relay", "--upload-ceiling", "65536",
                          "--draft-patch-fd", str(descriptor), *(arg for path in owned for arg in ("--owned-path", path)),
                          *(("--read-path", read_path) if read_path else ()))
        if written := os.pread(descriptor, 1 << 24, 0):
            patch.write_bytes(written)
    finally:
        os.close(descriptor)
    return code, data, patch


def _verify(tmp_path, mode: str) -> str | None:
    """The settlement's reading of the launcher's receipt, as the worker reads it beside the task record."""
    task = tmp_path / "wb-test.json"
    write_boundary.receipt_file(task).write_bytes((tmp_path / "receipt.json").read_bytes())
    return write_boundary.verify(task, "wb-test", mode)[1]


def test_locked_primary_does_not_prevent_a_write_worker_drafting_its_patch(primary, monkeypatch, tmp_path):
    repo, _, _ = primary
    (repo / "a.txt").chmod(0o444)
    repo.chmod(0o555)
    try:
        code, data, patch = _savant_write(primary, monkeypatch, tmp_path, "echo drafted > a.txt", "a.txt")
        assert code == 0 and data["canary"]["passed"], data
        assert b"+drafted" in patch.read_bytes()
        assert (repo / "a.txt").read_text() == "primary\n"
    finally:
        repo.chmod(0o755)


def test_savant_write_run_edits_only_its_view_and_leaves_a_patch(primary, monkeypatch, tmp_path):
    """Defect class (#898): a Savant write run reaches the worktree, Git metadata, the primary, the host's files,
    another repository or GitHub, or its edits leave the boundary other than as an owned-path patch of the
    published commit."""
    repo, worktree, _ = primary
    (repo / "docs").mkdir()
    (repo / "docs" / "guide.md").write_text("old\n")
    (repo / "gone.txt").write_text("remove me\n")
    # A tracked name the screen refuses never enters the view, so it cannot refuse an unrelated owned edit.
    (repo / "docs" / ("ghp_" + "A" * 36 + ".md")).write_text("public\n")
    # So does a tracked file nested deeper than the draft's bound (review round 3).
    deep = repo.joinpath("deep", *["d"] * write_boundary.MAX_VIEW_DEPTH)
    deep.mkdir(parents=True)
    (deep / "f.txt").write_text("deep\n")
    _git(repo, "add", "docs", "gone.txt", "deep")
    _git(repo, "commit", "-qm", "fixture")
    _git(worktree, "merge", "-q", "--ff-only", "main")
    tip = _git(repo, "rev-parse", "HEAD")
    objects, status = _git(repo, "count-objects", "-v"), _git(repo, "status", "--porcelain")
    # Every primary object file's mtime: Git freshens an existing object it is asked to write (review of #913).
    stamps = {path: path.stat().st_mtime_ns for path in (repo / ".git" / "objects").rglob("*") if path.is_file()}
    host_tmp = tmp_path / "outside-written"
    script = (
        # Owned edits of its own view: change, add and delete. The shell stands in for the provider and proves
        # the boundary's draft of each kind; Savant's own OpenCode tools change and add files only.
        "printf 'new text\\n' > docs/guide.md; printf 'primary\\n' > docs/new.md; rm gone.txt;"
        # Every other write path fails or lands in the private, discarded HOME and TMPDIR.
        f"echo x > {worktree}/a.txt; echo x > {repo}/a.txt; echo x > {repo}/.git/HEAD; echo x > {host_tmp};"
        f"git -C {repo} commit -q --allow-empty -m evil; git -C {worktree} status;"
        "echo x > $HOME/home-file; echo x > $TMPDIR/tmp-file; true"
    )
    code, receipt, patch = _savant_write(primary, monkeypatch, tmp_path, script, "docs", "gone.txt")
    assert code == 0 and receipt["status"] == "ran" and receipt["canary"]["passed"], receipt
    probes = {(probe["op"], probe["path"]): probe["outcome"] for probe in receipt["canary"]["probes"]}
    assert probes[("stat", str(worktree))] == "ENOENT" and probes[("stat", str(repo / ".git" / "HEAD"))] == "ENOENT"
    # No host service: neither Sources relay nor GitHub relay exists inside.
    assert probes[("stat", write_boundary._SOURCES_INSIDE)] == "ENOENT" and receipt["sources"] == {"status": "disabled"}
    imported = receipt["import"]
    assert imported["status"] == "drafted" and imported["paths"] == ["docs/guide.md", "docs/new.md", "gone.txt"]
    assert imported["patch_sha256"] == hashlib.sha256(patch.read_bytes()).hexdigest()
    assert _verify(tmp_path, "workspace-write") is None
    # Only the launcher's Boolean true proves containment: any other canary value is refused (review of #926).
    altered = {**receipt, "canary": {**receipt["canary"], "passed": "yes"}}
    (tmp_path / "receipt.json").write_text(json.dumps(altered))
    assert _verify(tmp_path, "workspace-write") == "write_boundary_refused: ran"
    assert _verify(tmp_path, "read-only") == "write_boundary_unproven: the receipt names another mode"
    # Nothing outside the patch changed: the worktree, the primary's files, refs and objects, the host.
    assert _git(worktree, "status", "--porcelain") == "" and _git(repo, "status", "--porcelain") == status
    assert _git(repo, "rev-parse", "HEAD") == tip and _git(repo, "count-objects", "-v") == objects
    # docs/new.md's bytes equal a.txt's blob, which the primary already holds: its file was not touched either.
    assert {path: path.stat().st_mtime_ns for path in (repo / ".git" / "objects").rglob("*") if path.is_file()} == stamps
    assert not host_tmp.exists() and not (tmp_path / "home" / "home-file").exists()
    assert not write_boundary.scratch("wb-test").exists()
    # A normal worker applies the patch to the start commit and gets exactly the run's edits.
    _git(worktree, "apply", "--index", str(patch))
    assert (worktree / "docs" / "guide.md").read_text() == "new text\n"
    assert (worktree / "docs" / "new.md").read_text() == "primary\n" and not (worktree / "gone.txt").exists()


def test_savant_write_run_drafts_nothing_after_a_failed_provider_or_from_an_oversized_view(primary, monkeypatch,
                                                                                          tmp_path):
    """Defect class (#898, review of #913): a failed provider's partial edits become a deliverable patch, or a
    view already past the draft's entry budget starts a run that can never deliver."""
    repo, worktree, _ = primary
    (repo / "docs").mkdir()
    (repo / "docs" / "guide.md").write_text("old\n")
    _git(repo, "add", "docs")
    _git(repo, "commit", "-qm", "fixture")
    _git(worktree, "merge", "-q", "--ff-only", "main")
    code, receipt, patch = _savant_write(primary, monkeypatch, tmp_path, "printf 'x\\n' > docs/guide.md; exit 3",
                                         "docs")
    assert code == 3 and receipt["status"] == "ran" and receipt["import"]["status"] == "unchanged"
    assert not patch.exists()
    # a.txt, docs/ and docs/guide.md are three entries; a budget of two refuses before the provider starts.
    monkeypatch.setattr(write_boundary, "MAX_VIEW_ENTRIES", 2)
    marker = tmp_path / "started"
    code, receipt, patch = _savant_write(primary, monkeypatch, tmp_path, f"touch {marker}", "docs")
    assert code == write_boundary.REFUSED and "would hold more than 2 files and directories" in receipt["reason"]
    assert not marker.exists() and not patch.exists()


@pytest.mark.parametrize(("case", "script", "reason"), [
    ("outside-owned", "printf 'x\\n' > a.txt", "1 edited path(s) lie outside the owned paths"),
    ("link", "ln -s ../a.txt docs/link", "is not a directory or a regular file"),
    ("hard-link", "ln docs/guide.md docs/second", "is not a directory or a single-link regular file"),
    ("fifo", "mkfifo docs/pipe", "is not a directory or a single-link regular file"),
    ("excluded-name", "printf 'x\\n' > docs/.env", "excluded, unprintable or screened name"),
    ("screened-name", "printf 'x\\n' > docs/ghp_" + "A" * 36, "excluded, unprintable or screened name"),
    ("filtered-path", "printf 'x\\n' > docs/AGENTS.txt", "a path of the start commit that the view left out"),
    # A directory where the start commit holds a file the view left out: Git would delete that file.
    ("file-parent", "mkdir docs/AGENTS.txt && printf 'x\\n' > docs/AGENTS.txt/child",
     "a path of the start commit that the view left out"),
    ("secret", "printf 'k = ghp_%s\\n' AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA > docs/guide.md", "a private key, a token"),
    ("oversize", "head -c 70000 /dev/zero > docs/big.bin", "more than 65536 bytes"),
    ("too-deep", "mkdir -p docs/" + "d/" * 64 + " && printf 'x\\n' > docs/" + "d/" * 64 + "f", "nests deeper than 64"),
    ("too-many-edits", "for i in $(seq 257); do printf x > docs/f$i; done", "edited more than 256 files"),
    # Paths are kept in memory and in the receipt, so their bytes count against the budget like content.
    ("long-paths", "for i in $(seq 300); do mkdir docs/$(printf %0250d $i); done", "more than 65536 bytes"),
    # One path a landing checkout could not create (review of #919): its bytes exceed the per-path bound.
    ("long-path", ("d=docs/$(printf %0250d 1)/$(printf %0250d 2)/$(printf %0250d 3)/$(printf %0250d 4)/"
                   "$(printf %0250d 5); mkdir -p $d && printf 'x\\n' > $d/f"), "a path is longer than 1024 bytes"),
    # The sandbox owns the view root too and can take away its permissions (review of #919).
    ("view-root-unreadable", "chmod 300 .", "the view could not be read (PermissionError)"),
])
def test_savant_write_run_refuses_any_other_edit(primary, monkeypatch, tmp_path, case, script, reason):
    """Defect class (#898): an edit outside the owned paths, a link, an excluded or filtered path, a secret or an
    oversized view still yields a deliverable patch."""
    repo, worktree, _ = primary
    (repo / "docs").mkdir()
    (repo / "docs" / "guide.md").write_text("old\n")
    # Left out of the view by its content: a new file there would replace bytes the run never read.
    (repo / "docs" / "AGENTS.txt").write_text("k = ghp_" + "A" * 36 + "\n")
    _git(repo, "add", "docs")
    _git(repo, "commit", "-qm", "fixture")
    _git(worktree, "merge", "-q", "--ff-only", "main")
    _code, receipt, patch = _savant_write(primary, monkeypatch, tmp_path, script, "docs")
    assert receipt["status"] == "ran" and receipt["canary"]["passed"], receipt
    assert receipt["import"]["status"] == "refused" and reason in receipt["import"]["reason"], receipt["import"]
    assert not patch.exists() and _git(worktree, "status", "--porcelain") == ""
    refusal = _verify(tmp_path, "workspace-write")
    assert refusal.startswith("write_boundary_import_failed: refused: savant_draft_refused")


def test_savant_write_run_needs_its_bounds(primary, tmp_path):
    """Defect class (#898): a write run starts without the view, the patch target, its owned paths, its upload
    ceiling, or with a GitHub or Sources relay or Sources MCP."""
    descriptor = os.open(tmp_path, os.O_TMPFILE | os.O_RDWR | os.O_CLOEXEC, 0o600)
    full = ["--mode", "workspace-write", "--snapshot-bytes", "1024", "--upload-ceiling", "65536", "--no-github-relays",
            "--no-sources-relay", "--draft-patch-fd", str(descriptor), "--owned-path", "docs"]
    for drop in ("--snapshot-bytes", "--upload-ceiling", "--no-github-relays", "--no-sources-relay", "--draft-patch-fd",
                 "--owned-path"):
        index = full.index(drop)
        argv = full[:index] + full[index + (1 if drop.startswith("--no-") else 2):]
        with pytest.raises(SystemExit):
            _run(primary, "true", *argv)
    for extra in (["--sources-mcp", "cursor"], ["--mode", "read-only"]):
        with pytest.raises(SystemExit):
            _run(primary, "true", *full, *extra)
    # Only the supervisor's fresh unnamed file takes the patch: a named file, or one already written to, refuses
    # before the provider starts.
    os.write(descriptor, b"partial")
    named = os.open(tmp_path / "p.patch", os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
    try:
        for target in (descriptor, named):
            with pytest.raises(SystemExit):
                _run(primary, "true", *[str(target) if arg == str(descriptor) else arg for arg in full])
    finally:
        os.close(descriptor)
        os.close(named)


def test_savant_write_draft_never_fetches_into_a_partial_clone(primary, monkeypatch, tmp_path):
    """Defect class (#898, review of #913): the draft's checks of a refused edit download a blob the view left out
    into a partial-clone primary (host network and a primary write after the run)."""
    source = tmp_path / "source"
    (source / "docs").mkdir(parents=True)
    _git(source, "init", "-q", "-b", "main")
    for key, value in (("user.email", "probe@example.invalid"), ("user.name", "Probe"),
                       ("uploadpack.allowFilter", "true"), ("uploadpack.allowAnySHA1InWant", "true")):
        _git(source, "config", key, value)
    (source / "docs" / "guide.md").write_text("old\n")
    (source / "docs" / "omitted.md").write_text("never read by the run\n")
    _git(source, "add", "docs")
    _git(source, "commit", "-qm", "fixture")
    omitted = _git(source, "rev-parse", "HEAD:docs/omitted.md")
    repo = tmp_path / "partial"
    subprocess.run(["git", "clone", "-q", "--filter=blob:none", "--no-checkout", source.as_uri(), str(repo)],
                   check=True, capture_output=True, timeout=120)
    worktree = repo / ".worktrees" / "task"
    _git(repo, "worktree", "add", "-q", "--no-checkout", "-b", "task", str(worktree), "main")

    def local(oid: str) -> bool:
        return subprocess.run(["git", "-C", str(repo), "cat-file", "-e", oid], capture_output=True, check=False,
                              timeout=60, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"}).returncode == 0

    assert not local(omitted)
    partial = (repo, worktree, tmp_path / "receipt.json")
    _code, receipt, patch = _savant_write(partial, monkeypatch, tmp_path, "printf 'x\\n' > docs/omitted.md",
                                         "docs", read_path="docs/guide.md")
    assert receipt["status"] == "ran" and receipt["canary"]["passed"], receipt
    # The run never saw docs/ beyond its read path, so a new file there is refused without reading the primary.
    assert receipt["import"]["status"] == "refused" and "outside the --read-path view" in receipt["import"]["reason"]
    assert not patch.exists() and not local(omitted)


def test_savant_write_draft_checks_only_the_new_paths_in_a_wide_directory(primary, monkeypatch, tmp_path):
    """Defect class (#898, review of #913 round 3): the draft's path check lists a wide directory's unrelated
    children and refuses a valid owned addition at the listing cap."""
    repo, worktree, _ = primary
    (repo / "docs").mkdir()
    for index in range(40):
        (repo / "docs" / f"sibling-{index:02d}.md").write_text("sibling\n")
    (repo / "docs" / "guide.md").write_text("old\n")
    _git(repo, "add", "docs")
    _git(repo, "commit", "-qm", "fixture")
    _git(worktree, "merge", "-q", "--ff-only", "main")
    # Every listing of the primary: the snapshot's one. The draft answers from it and lists nothing after the run.
    listings: list[tuple[str, ...]] = []
    bounded = write_boundary._plain_git_bounded

    def record(repository, *args, **kwargs):
        if Path(repository).resolve() == repo.resolve():
            listings.append(args)
        return bounded(repository, *args, **kwargs)

    monkeypatch.setattr(write_boundary, "_plain_git_bounded", record)
    _code, receipt, patch = _savant_write(primary, monkeypatch, tmp_path, "printf 'new\\n' > docs/new.md", "docs",
                                          read_path="docs")
    assert receipt["import"]["status"] == "drafted" and receipt["import"]["paths"] == ["docs/new.md"], receipt["import"]
    assert patch.exists() and [args[0] for args in listings] == ["ls-tree"], listings


def test_savant_draft_of_10000_files_keeps_its_task_record_bounded(tmp_path, monkeypatch):
    """Defect class (#1927): task record size grows with file count, here a draft's ``import.paths``."""
    from lu_machinery.dispatcher import worker

    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    paths = [f"docs/page-{index:05}.md" for index in range(10_000)]
    task = tmp_path / "wb-test.json"
    write_boundary.receipt_file(task).write_text(json.dumps({
        "schema": write_boundary.SCHEMA, "task_id": "wb-test", "mode": "workspace-write", "status": "ran",
        "canary": {"passed": True}, "upload_ceiling": {"limit": 65536, "reached": False},
        "import": {"status": "drafted", "patch_sha256": "0" * 64, "paths": paths, "bytes": 1},
    }))
    boundary, refusal = write_boundary.verify(task, "wb-test", "workspace-write")
    assert refusal is None
    record = {"task_id": "wb-test", "agent": "opencode", "provider": write_boundary.SAVANT_PROVIDER,
              "write_boundary": boundary}
    task.write_text(json.dumps(record, indent=2))
    assert task.stat().st_size < 64 * 1024
    reference = boundary["import"]["paths"]
    artifact = tmp_path / reference["path"]
    assert reference["count"] == len(paths)
    assert reference["sha256"] == hashlib.sha256(artifact.read_bytes()).hexdigest()
    assert worker._savant_draft(json.loads(task.read_text())) == paths
    # The reader checks the artifact's digest: changed bytes read as no draft, never as their own list.
    artifact.write_text(json.dumps(["docs/other.md"]))
    assert worker._savant_draft(record) == []


def test_agy_sandbox_rejects_non_ascii_configured_slug_origin_and_gh_host(tmp_path, monkeypatch):
    """Defect class: non-ASCII configured_github_slug, NBSP-padded origin URL, or non-ASCII GH_HOST folds onto a real repo/host."""
    from lu_machinery.common import repo_root as repo_root_mod
    from lu_machinery.dispatcher import agy_sandbox
    from lu_machinery.orchestration import fleet_repos

    row = fleet_repos.FleetRepo(
        key="main", github="other/repo", local_name="main", role="public-monorepo", default=True, visibility="public",
    )
    monkeypatch.setattr(fleet_repos, "load_fleet_repos", lambda path=None: {"main": row})
    monkeypatch.setattr(repo_root_mod, "configured_github_slug", lambda: "learn-u\u212arainian/site")
    assert agy_sandbox.public_repository("learn-ukrainian/site") is False

    monkeypatch.setattr(
        agy_sandbox.subprocess,
        "run",
        lambda *_a, **_kw: subprocess.CompletedProcess([], 0, stdout="\u00a0https://github.com/learn-ukrainian/machinery.git\n", stderr=""),
    )
    assert agy_sandbox.origin_repository(tmp_path) is None

    refusal, named = agy_sandbox._gh_parse(["pr", "view", "1"], {"GH_HOST": "github.com\u00a0"})
    assert refusal is not None and named == []


def _cursor_agent(directory: Path, banner: str, name: str = "cursor-agent") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(f"#!/bin/sh\n[ \"$1\" = --version ] && printf '%s\\n' {shlex.quote(banner)}\n")
    (directory / name).chmod(0o755)
    return directory / name


@pytest.mark.parametrize(("formal", "banner", "name", "refusal"), [
    (True, "grok 2.0.31 (6601fc1d2a9d, public 1.0.122) [unified]", "agent-host-2.0.31-linux-x86_64", "cursor_cli_build_unqualified"),
    (False, "grok 2.0.31 (6601fc1d2a9d, public 1.0.122) [unified]", "agent-host-2.0.31-linux-x86_64", None),
    (False, "grok 2.0.31 (6601fc1d2a9d, public 1.0.122) [unified]", "cursor-agent", "cursor_cli_build_ambiguous"),
    (False, "2026.12.01-2cce722", "cursor-agent", "cursor_cli_build_unknown"),
    (False, "Cursor Agent", "cursor-agent", "cursor_cli_build_unknown"),
])
def test_the_boundary_starts_only_a_recognised_cursor_build_and_reviews_only_on_legacy(tmp_path, formal, banner, name,
                                                                                         refusal):
    """Defect class (Grok Build 2.x): the boundary accepts only unified Grok Build 2.x agent-host binaries, starts
    the identified entry point directly, and refuses formal reviews and legacy/unknown builds."""
    from lu_machinery.dispatcher.types import Invocation, TaskSpec

    alias = tmp_path / "bin/cursor-agent"
    alias.parent.mkdir()
    alias.symlink_to(_cursor_agent(tmp_path / "install", banner, name))
    options = {"branch": "claude/x", "pr": "7"} if formal else {"pinned_head": "a" * 40}
    spec = TaskSpec("wb-test", "cursor", "grok-4.7-high", "high", "read-only", tmp_path, tmp_path / "prompt",
                    tmp_path / "final", options=options)
    argv = write_boundary.launcher(spec, Invocation([str(alias)], None, {"PATH": str(alias.parent)}, None),
                                   tmp_path / "wb-test.json")
    flag = argv[argv.index("--cursor-build") + 1]
    assert flag == ("legacy" if formal else "any") and argv.index("--cursor-build") < argv.index("--")
    boundary = SimpleNamespace(args=SimpleNamespace(provider_env={"PATH": str(alias.parent)}, cursor_build=flag),
                               receipt={})
    if refusal is None:
        started = write_boundary._Boundary._cursor_build(boundary, str(alias))
        entry = str((tmp_path / "install" / name).resolve())
        assert boundary.receipt["cli_build"]["entry_point"] == entry
        assert started == entry
        return
    with pytest.raises(write_boundary.Refused, match=f"^{refusal}: "):
        write_boundary._Boundary._cursor_build(boundary, str(alias))
    # The receipt still names a recognised build it refused.
    assert ("cli_build" in boundary.receipt) == (refusal == "cursor_cli_build_unqualified")


@pytest.mark.parametrize(("banner", "name", "refusal"), [
    ("grok 2.0.31 (6601fc1d2a9d, public 1.0.122) [unified]", "agent-host-2.0.31-linux-x86_64", None),
    ("grok 2.0.31 (6601fc1d2a9d) [unified]", "agent-host", None),
    ("grok 2.0.31 (6601fc1d2a9d) [unified]", "grok-native", "grok_cli_build_ambiguous"),
    ("grok 1.0.104 (c886b8920efa) [stable]", "agent-host", "grok_cli_build_unknown"),
    ("2026.12.01-2cce722", "agent-host", "grok_cli_build_unknown"),
])
def test_the_boundary_starts_only_the_native_grok_build_and_records_its_requested_effort(tmp_path, banner, name, refusal):
    """Defect class (Grok Build 2.x): a grok run starts an unidentified or legacy 1.x build, or its receipt passes
    off the requested effort as one the runtime reported."""
    from lu_machinery.dispatcher.types import Invocation, TaskSpec

    alias = tmp_path / "bin/grok"
    alias.parent.mkdir()
    alias.symlink_to(_cursor_agent(tmp_path / "install", banner, name))
    spec = TaskSpec("wb-test", "grok", "grok-4.7", "high", "read-only", tmp_path, tmp_path / "prompt",
                    tmp_path / "final", options={"branch": "claude/x", "pr": "7"})
    argv = write_boundary.launcher(spec, Invocation([str(alias)], None, {"PATH": str(alias.parent)}, None),
                                   tmp_path / "wb-test.json")
    assert "--grok-build" in argv[:argv.index("--")] and "--cursor-build" not in argv
    boundary = SimpleNamespace(args=SimpleNamespace(provider_env={"PATH": str(alias.parent)}, cursor_build=None,
                                                    grok_build=True), receipt={})
    command = [str(alias), "--prompt-file", "p", "-m", "grok-4.7", "--effort", "high"]
    if refusal is not None:
        with pytest.raises(write_boundary.Refused, match=f"^{refusal}: "):
            write_boundary._Boundary._grok_build(boundary, command)
        assert "cli_build" not in boundary.receipt
        return
    entry = str((tmp_path / "install" / name).resolve())
    # The run starts the identified file, never the alias a concurrent update could repoint.
    assert write_boundary._Boundary._grok_build(boundary, command) == entry
    build = boundary.receipt["cli_build"]
    assert (build["channel"], build["app"], build["version"], build["entry_point"]) == (
        "unified", "Grok Build", "2.0.31", entry,
    )
    assert (build["requested_model"], build["effort"], build["effort_source"]) == ("grok-4.7", "high", "requested")
    write_boundary._Boundary._cli_build_stable(boundary, entry)
    assert build["stable"] is True
    (tmp_path / "install" / name).write_text("#!/bin/sh\necho updated\n")
    write_boundary._Boundary._cli_build_stable(boundary, entry)
    assert build["stable"] is False


@pytest.mark.parametrize("view", ["inside_home", "outside_home", "relative"])
def test_a_bound_agy_accounts_login_is_never_in_a_workers_view(primary, monkeypatch, tmp_path, view):
    """Defect class (#2383): a native worker in this boundary can read AGY account b's login (the second Gemini
    subscription), because its binding lies outside the view's masks, or a relative binding resolves elsewhere
    here, and the canary only checks masked paths."""
    from lu_machinery.agent_runtime.agy_accounts import LOGIN_PARTS

    home = Path(os.environ["HOME"])
    inside_home = view != "outside_home"
    b_home = home / "agy-b" if inside_home else tmp_path / "agy-b"  # the fixture keeps tmp_path in view
    login_b = b_home.joinpath(*LOGIN_PARTS)
    login_b.parent.mkdir(parents=True)
    login_b.write_text("fixture-login-b")
    binding = tmp_path / "agy_accounts.json"
    binding.write_text(json.dumps({"schema_version": 1, "accounts": {"b": {"agy_home": str(b_home)}}}))
    binding.chmod(0o600)  # a private binding, as the runbook writes it (any umask)
    # The worker's environment carries no binding (environment.child_env); the launcher passes the supervisor's as
    # host context (test_agy_accounts pins that), which the boundary applies to itself only.
    monkeypatch.setenv("LU_AGY_ACCOUNTS_FILE", "")
    monkeypatch.delenv("LU_AGY_ACCOUNTS_FILE")
    host_binding = binding.name if view == "relative" else binding
    code, receipt = _run(primary, f"! test -e {login_b}", "--host-env", f"LU_AGY_ACCOUNTS_FILE={host_binding}")
    probe = {"op": "stat", "path": str(login_b), "expect_any": ["ENOENT"]}
    if view == "relative":  # no directory here names the file the dispatcher admitted: refused before any view
        assert code == write_boundary.REFUSED and receipt["reason"] == "LU_AGY_ACCOUNTS_FILE is relative", receipt
    elif inside_home:
        assert code == 0 and receipt["status"] == "ran" and receipt["canary"]["passed"], receipt
        assert {**probe, "outcome": "ENOENT"} in receipt["canary"]["probes"]
    else:  # a binding the masks miss refuses the run; it never starts with that login readable
        assert code == write_boundary.REFUSED and receipt["status"] != "ran", receipt
        assert f"stat {login_b} gave OK" in receipt["reason"]


def test_the_grok_login_is_projected_as_a_login_directory(tmp_path):
    """Defect class (#2133): the boundary binds the host ~/.grok whole (sessions, config, hooks) or follows a
    planted link, instead of a task-local copy of the login file saved back after the run."""
    home = tmp_path / "home"
    (home / ".grok").mkdir(parents=True)
    assert write_boundary.credential_files("grok", {"HOME": str(home)}) == []
    (home / ".grok/auth.json").write_text("{}")
    assert write_boundary.credential_files("grok", {"HOME": str(home)}) == [home / ".grok"]
    (home / ".grok/auth.json").unlink()
    (home / ".grok/auth.json").symlink_to(tmp_path / "elsewhere.json")
    (tmp_path / "elsewhere.json").write_text("{}")
    assert write_boundary.credential_files("grok", {"HOME": str(home)}) == []


@pytest.mark.parametrize(("build", "refused"), [
    ({"channel": "unified", "sha256": "a" * 64, "stable": True}, False),
    ({"channel": "unified", "sha256": "a" * 64, "stable": False}, True),
    ({"channel": "unified", "sha256": "a" * 64}, True),
    ("unified", True),
])
def test_a_cursor_run_whose_build_changed_while_it_ran_cannot_settle(tmp_path, build, refused):
    """Defect class (#1777): an update moves or rewrites the unified agent-host entry point between the boundary's
    identification and the provider's exit, and the task record names a build that did not run."""
    alias = tmp_path / "bin/cursor-agent"
    banner = "grok 2.0.31 (6601fc1d2a9d, public 1.0.122) [unified]"
    entry = _cursor_agent(tmp_path / "downloads", banner, "agent-host-2.0.31-linux-x86_64")
    alias.parent.mkdir()
    alias.symlink_to(entry)
    receipt = {}
    boundary = SimpleNamespace(args=SimpleNamespace(provider_env={"PATH": str(alias.parent)}, cursor_build="any"),
                               receipt=receipt)
    assert write_boundary._Boundary._cursor_build(boundary, str(alias)) == str(entry)

    write_boundary._Boundary._cli_build_stable(boundary, str(alias))
    assert receipt["cli_build"]["stable"] is True
    entry.write_text("#!/bin/sh\necho changed\n")
    write_boundary._Boundary._cli_build_stable(boundary, str(alias))
    assert receipt["cli_build"]["stable"] is False

    alias.unlink()
    alias.symlink_to(_cursor_agent(tmp_path / "v2", "grok 2.0.32 (945b2101f8a1) [unified]", "agent-host-2.0.32-linux-x86_64"))
    write_boundary._Boundary._cli_build_stable(boundary, str(alias))
    assert receipt["cli_build"]["stable"] is False
    task = tmp_path / "wb-test.json"
    write_boundary.receipt_file(task).write_text(json.dumps({
        "schema": write_boundary.SCHEMA, "task_id": "wb-test", "mode": "read-only", "status": "ran",
        "canary": {"passed": True}, "import": {"status": "unchanged"}, "cli_build": build}))
    summary, refusal = write_boundary.verify(task, "wb-test", "read-only")
    assert summary["cli_build"] == build
    assert refusal == ("write_boundary_unproven: the provider CLI build changed while the run set up or ran"
                       if refused else None)


def test_read_only_opencode_boundary_refuses_escaping_worktree_symlink_and_in_worktree_credential(
    primary, capsys, monkeypatch,
):
    """Defect class (review F1): a read-only OpenAI API-key run executes on a worktree containing a pre-existing
    or launcher-projected escaping symlink (including .venv), or accepts an in-worktree/directory credential or
    malformed --openai-api-key flags, letting lexical file-tool checks read the key file."""
    _, worktree, receipt = primary
    home = Path(write_boundary.os.environ["HOME"])
    key_dir = home / ".openai-fixture"
    key_dir.mkdir(mode=0o700)
    fixture_marker = "synthetic-boundary-openai-fixture-987654"
    key_file = key_dir / "openai-b.txt"
    key_file.write_text(fixture_marker + "\n", encoding="ascii")
    key_file.chmod(0o600)

    for name, setup in (
        ("file-symlink", lambda: (worktree / "escape.link").symlink_to(key_file)),
        ("dir-symlink", lambda: (worktree / "dir.link").symlink_to(key_dir)),
        ("venv-symlink", lambda: (worktree / ".venv").symlink_to(write_boundary.agy_sandbox._venv())),
        ("loop-symlink", lambda: (
            (worktree / "loop_a").symlink_to("loop_b"),
            (worktree / "loop_b").symlink_to("loop_a"),
        )),
    ):
        setup()
        try:
            code, data = _run(
                primary, "exit 0", "--sources-mcp", "opencode", "--openai-api-key", "--credential", str(key_file),
            )
            assert code == 125 and data["status"] == "refused", (name, data)
            assert "symlink resolving outside the worktree" in (data.get("reason") or ""), (name, data)
            out = capsys.readouterr()
            assert fixture_marker not in (json.dumps(data) + out.out + out.err)
        finally:
            for item in ("escape.link", "dir.link", ".venv", "loop_a", "loop_b"):
                candidate = worktree / item
                if candidate.is_symlink():
                    candidate.unlink()

    # Post-projection check: even a launcher-added escaping alias planted during mount setup must be refused
    # before bubblewrap launches.
    real_home_lower = write_boundary._home_lower

    def plant_alias_during_projection(lower: Path, home_dir: Path, argv: list[str]) -> None:
        real_home_lower(lower, home_dir, argv)
        (worktree / ".venv").symlink_to(write_boundary.agy_sandbox._venv())

    monkeypatch.setattr(write_boundary, "_home_lower", plant_alias_during_projection)
    try:
        code, data = _run(
            primary, "exit 0", "--sources-mcp", "opencode", "--openai-api-key", "--credential", str(key_file),
        )
        assert code == 125 and data["status"] == "refused", data
        assert "symlink resolving outside the worktree" in (data.get("reason") or ""), data
        out = capsys.readouterr()
        assert fixture_marker not in (json.dumps(data) + out.out + out.err)
    finally:
        monkeypatch.setattr(write_boundary, "_home_lower", real_home_lower)
        if (worktree / ".venv").is_symlink():
            (worktree / ".venv").unlink()

    in_wt_key = worktree / "inside.txt"
    in_wt_key.write_text(fixture_marker + "\n", encoding="ascii")
    in_wt_key.chmod(0o600)
    try:
        code, data = _run(
            primary, "exit 0", "--sources-mcp", "opencode", "--openai-api-key", "--credential", str(in_wt_key),
        )
        assert code == 125 and data["status"] == "refused", data
        assert "outside the primary and worktree" in (data.get("reason") or ""), data
        out = capsys.readouterr()
        assert fixture_marker not in (json.dumps(data) + out.out + out.err)
    finally:
        in_wt_key.unlink()

    # OpenAI API-key mode requires a regular file credential, never a login directory.
    (key_dir / "auth.json").write_text('{"token":"synthetic"}', encoding="utf-8")
    code, data = _run(
        primary, "exit 0", "--sources-mcp", "opencode", "--openai-api-key", "--credential", str(key_dir),
    )
    assert code == 125 and data["status"] == "refused", data
    assert "outside the primary and worktree" in (data.get("reason") or ""), data

    # Malformed --openai-api-key flag combinations fail closed at CLI parsing.
    for bad_flags in (
        ("--openai-api-key", "--credential", str(key_file)),
        ("--sources-mcp", "opencode", "--openai-api-key"),
        ("--sources-mcp", "opencode", "--openai-api-key", "--credential", str(key_file), "--credential", str(key_file)),
        ("--sources-mcp", "opencode", "--openai-api-key", "--credential", str(key_file), "--snapshot-bytes", "1024"),
    ):
        with pytest.raises(SystemExit) as exc:
            write_boundary.main([
                "--task-id", "wb-test", "--worktree", str(worktree),
                "--scratch", str(write_boundary.scratch("wb-test")),
                "--receipt", str(receipt), *bad_flags, "--", "/bin/sh", "-c", "exit 0",
            ])
        assert exc.value.code == 2, bad_flags
    capsys.readouterr()


def test_read_only_opencode_boundary_isolates_synthetic_openai_key_in_bwrap(primary, capsys):
    """Defect class (#2549 AC-01, AC-03, review F1): inside the real read-only boundary, the selected OpenAI
    key is writable or exposed alongside the other account's key or saved auth.json, the launcher projects an
    escaping .venv interpreter alias into the worktree, or synthetic markers leak into receipt/logs."""
    _, worktree, _receipt = primary
    home = Path(write_boundary.os.environ["HOME"])
    key_dir = home / ".openai-fixture"
    key_dir.mkdir(mode=0o700)
    marker_a = "synthetic-boundary-openai-a-111111"
    marker_b = "synthetic-boundary-openai-b-222222"
    file_a = key_dir / "openai-a.txt"
    file_b = key_dir / "openai-b.txt"
    file_a.write_text(marker_a + "\n", encoding="ascii")
    file_b.write_text(marker_b + "\n", encoding="ascii")
    file_a.chmod(0o600)
    file_b.chmod(0o600)
    saved_auth = home / ".local" / "share" / "opencode" / "auth.json"
    saved_auth.parent.mkdir(parents=True)
    saved_auth.write_text('{"openai":{"type":"api","key":"synthetic-saved-login"}}', encoding="utf-8")

    script = (
        f'test -r "{file_b}"'
        f' && ! (echo tamper >> "{file_b}") 2>/dev/null'
        f' && test ! -e "{file_a}"'
        f' && test ! -e "{saved_auth}"'
        f' && test ! -e "{worktree}/.venv"'
        f' && test ! -L "{worktree}/.venv"'
    )
    code, data = _run(
        primary, script, "--sources-mcp", "opencode", "--openai-api-key", "--credential", str(file_b),
    )
    assert code == 0 and data["status"] == "ran", data
    assert any(
        p["op"] == "write_open" and p["path"] == str(file_b.resolve()) and p["outcome"] == "EROFS"
        for p in data["canary"]["probes"]
    ), data["canary"]
    assert not any(
        p["path"] == str(worktree / ".venv/bin/python") for p in data["canary"]["probes"]
    ), data["canary"]
    assert not os.path.lexists(worktree / ".venv")
    out = capsys.readouterr()
    combined = json.dumps(data) + out.out + out.err
    for marker in (marker_a, marker_b, "synthetic-saved-login"):
        assert marker not in combined


def test_read_only_opencode_saved_login_with_venv_link_succeeds_in_bwrap(primary, capsys):
    """Defect class (review F4): the OpenAI symlink-escape scan fires on non-OpenAI read-only OpenCode routes
    (DeepSeek/OpenRouter) carrying a saved auth.json login and refuses a checkout with the standard .venv link."""
    _, worktree, _receipt = primary
    home = Path(write_boundary.os.environ["HOME"])
    saved_auth = home / ".local" / "share" / "opencode" / "auth.json"
    saved_auth.parent.mkdir(parents=True)
    saved_marker = "synthetic-saved-deepseek-openrouter-login"
    saved_auth.write_text(json.dumps({"openrouter": {"type": "api", "key": saved_marker}}), encoding="utf-8")
    saved_auth.chmod(0o600)
    (worktree / ".venv").symlink_to(write_boundary.agy_sandbox._venv())
    try:
        script = (
            f'test -r "{saved_auth}"'
            f' && ! (echo tamper >> "{saved_auth}") 2>/dev/null'
            f' && test -L "{worktree}/.venv"'
            f' && test -x "{worktree}/.venv/bin/python"'
        )
        code, data = _run(primary, script, "--sources-mcp", "opencode", "--credential", str(saved_auth))
        assert code == 0 and data["status"] == "ran", data
        assert any(
            p["op"] == "stat" and p["path"] == str(worktree / ".venv/bin/python") and p["outcome"] == "OK"
            for p in data["canary"]["probes"]
        ), data["canary"]
        assert any(
            p["op"] == "write_open" and p["path"] == str(saved_auth.resolve()) and p["outcome"] == "EROFS"
            for p in data["canary"]["probes"]
        ), data["canary"]
        assert (worktree / ".venv").is_symlink()
        out = capsys.readouterr()
        assert saved_marker not in (json.dumps(data) + out.out + out.err)
    finally:
        if (worktree / ".venv").is_symlink():
            (worktree / ".venv").unlink()


# -- read relays for read-only workers: Monitor reads and GitHub issue search (#2468) -----------------------------------

_PUBLIC = "owner/public"


@pytest.fixture
def gh_registry(monkeypatch):
    """One registered public repository; every other repository is private or unregistered."""
    from lu_machinery.dispatcher import agy_sandbox

    monkeypatch.setattr(agy_sandbox, "public_repository", lambda slug: slug.casefold() == _PUBLIC)
    monkeypatch.setattr(agy_sandbox, "origin_repository", lambda checkout: _PUBLIC)
    return agy_sandbox


@pytest.mark.parametrize("argv", [
    ["issue", "list", "-R", _PUBLIC, "--search", "relay monitor"],
    ["issue", "list", "--repo", _PUBLIC, "-S", "is:open label:bug -label:wontfix relay"],
    ["issue", "list", "--search=author:@me in:title sandbox", "--state", "all", "-L", "5", "--json", "number,title"],
    ["issue", "list", "-S=is:open relay", "-L=5", "-s=all"],
    ["issue", "list", "-l", "good first issue", "--jq", ".[] | select(.number > 1) | .title"],
    ["issue", "list", "--milestone", "v0.4.0", "--assignee", "probe", "--type", "Bug", "-t", "{{.title}}"],
    ["search", "issues", "relay", "monitor", "-R", _PUBLIC],
    ["search", "issues", "--repo", _PUBLIC, "sandbox", "created:>2026-01-01", "--state", "open", "--sort", "updated"],
    ["search", "issues", "відмова", "--include-prs", "--match", "title", "--limit", "10", "--json", "number,url"],
])
def test_gh_relay_admits_issue_list_and_issue_search_in_the_one_registered_repository(gh_registry, tmp_path, argv):
    """Defect class (#2468): a read-only worker cannot list or search a registered public repository's issues, so
    the coordinator stages issue lists by hand. Each form runs with that one repository named first."""
    command, selected = gh_registry.gh_selection(argv, tmp_path)
    assert selected == _PUBLIC, selected
    assert command == [argv[0], argv[1], "--repo", _PUBLIC, *argv[2:]]


@pytest.mark.parametrize(("argv", "reason"), [
    # Every write and every other gh form stays refused.
    *[(["issue", verb, "1"], "relayed")
      for verb in ("create", "comment", "edit", "close", "reopen", "delete", "transfer", "lock", "pin", "develop")],
    (["search", "prs", "relay"], "relayed"),
    (["search", "repos", "relay"], "relayed"),
    (["search", "code", "relay"], "relayed"),
    (["api", "search/issues?q=repo:other/private"], "relayed"),
    # Search text that widens the listing past the one repository, in every place gh reads search words.
    (["issue", "list", "--search", "repo:other/private"], "qualifiers"),
    (["issue", "list", "--search", "relay REPO:other/private"], "qualifiers"),
    (["issue", "list", "--search", "-repo:owner/public"], "qualifiers"),
    (["issue", "list", "--search", "org:other"], "qualifiers"),
    (["issue", "list", "--search", "user:other"], "qualifiers"),
    (["issue", "list", "--search", "owner:other"], "qualifiers"),
    (["issue", "list", "--search=repo:other/private"], "qualifiers"),
    (["issue", "list", "-Srepo:other/private"], "qualifiers"),
    (["issue", "list", "-S", "is:open repo:other/private"], "qualifiers"),
    (["issue", "list", "-S=repo:other/private"], "qualifiers"),
    (["issue", "list", "-L5", "-S=relay OR is:open"], "OR, AND, NOT"),
    (["issue", "list", "--label", "repo:other/private"], "qualifiers"),
    (["issue", "list", "-l", "bug", "--author", "x org:other"], "qualifiers"),
    (["search", "issues", "relay", "repo:other/private"], "qualifiers"),
    (["search", "issues", "--label", "org:other", "relay"], "qualifiers"),
    (["issue", "list", "--search", "relay OR is:open"], "OR, AND, NOT"),
    (["issue", "list", "--search", "relay or is:open"], "OR, AND, NOT"),
    (["issue", "list", "--search", "NOT relay"], "OR, AND, NOT"),
    (["search", "issues", "relay", "AND", "monitor"], "OR, AND, NOT"),
    (["issue", "list", "--search", "(is:open)"], "qualifiers"),
    (["issue", "list", "--search", 'relay "repo:other/private"'], "qualifiers"),
    (["issue", "list", "--search", "relay (monitor)"], "OR, AND, NOT"),
    (["issue", "list", "--search", "relay\\ monitor"], "OR, AND, NOT"),
    (["issue", "list", "--search", "repo\uff1aother/private"], "OR, AND, NOT"),
    (["issue", "list", "--search", "is:open:closed"], "OR, AND, NOT"),
    (["issue", "list", "--search", "label:"], "OR, AND, NOT"),
    (["issue", "list", "--search", " "], "1 to 32 words"),
    (["search", "issues", "--include-prs=repo:other/private", "relay"], "takes no value"),
    # Flags that select repositories, owners, a browser on the host, or operands where gh takes none.
    (["search", "issues", "relay", "--owner", "other"], "unlisted long flag"),
    (["search", "issues", "relay", "--visibility", "private"], "unlisted long flag"),
    (["issue", "list", "--web"], "unlisted long flag"),
    (["search", "issues", "relay", "-w"], "unlisted shorthand"),
    (["issue", "list", "relay"], "takes no operand"),
    # The repository selector stays the GitHub read relay's: one registered public repository on github.com.
    (["issue", "list", "-R", "other/private", "--search", "relay"], "registered public repository"),
    (["search", "issues", "relay", "-R", "other/private"], "registered public repository"),
    (["issue", "list", "-R", _PUBLIC, "--repo", "other/private"], "more than one repository"),
    (["search", "issues", "relay", "--repo", f"{_PUBLIC},other/private"], "OWNER/REPO on github.com"),
    (["search", "issues", "relay", "-R", "ghe.example/owner/public"], "OWNER/REPO on github.com"),
    (["issue", "list", "-RX"], "-R stands alone"),
    (["search", "issues", "--", "-label:bug"], "bare -- is refused"),
])
def test_gh_relay_refuses_issue_writes_and_search_text_that_widens_the_repository(gh_registry, tmp_path, argv, reason):
    """Defect class (#2468): the issue search relay becomes a write path or a cross-repository read through the host
    login: a write verb, a ``repo:``/``org:``/``user:`` qualifier (any case, negated, in --search, a shorthand cluster,
    a flag value or an operand), OR/AND/NOT or parentheses that regroup the query, quotes or lookalike punctuation that
    hide a qualifier, a repository-selecting flag, or another repository named directly."""
    command, refusal = gh_registry.gh_selection(argv, tmp_path)
    assert command is None and reason in refusal, refusal


def test_gh_relay_refusal_and_receipt_never_carry_the_workers_own_text(gh_registry, tmp_path):
    """Defect class (#2567 F3): a refused gh request echoes worker-controlled text (an unlisted flag's name, a
    shorthand letter, an unrelayed command) into the reply and the host-side receipt record."""
    import socket

    plant = "planted2468"
    broker = gh_registry._GhBroker(tmp_path / "gh.sock", tmp_path)
    try:
        for argv in (["issue", "list", f"--{plant}"], ["search", "issues", f"--{plant}=x", "relay"],
                     ["issue", "list", f"-\u0416{plant}"], ["pr", "view", f"--{plant}"], [plant, "list"]):
            directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with socket.socket(socket.AF_UNIX) as client:
                    client.settimeout(30)
                    client.connect(f"/proc/self/fd/{directory}/gh.sock")
                    client.sendall(json.dumps({"argv": argv}).encode())
                    client.shutdown(socket.SHUT_WR)
                    reply = json.loads(b"".join(iter(lambda: client.recv(65536), b"")))
            finally:
                os.close(directory)
            assert reply["returncode"] == 1 and reply["stderr"].startswith("review boundary: "), reply
            assert plant not in json.dumps(reply), (argv, reply)
    finally:
        broker.cleanup()
    assert len(broker.records) == 5 and all(row["refused"] for row in broker.records)
    assert plant not in json.dumps(broker.records), broker.records


@pytest.mark.parametrize("request_data", [
    [_REQUEST_MARKER],
    {"argv": _REQUEST_MARKER},
    {"argv": ["issue", 5]},
    {"argv": ["issue", {_REQUEST_MARKER: None}]},
    {"argv": ["issue", "list", [_REQUEST_MARKER]]},
    {"argv": ["issue", "list"], "environment": {"GH_REPO": [_REQUEST_MARKER]}},
    {"argv": ["issue", "list"], _REQUEST_MARKER: None},
    {"argv": ["issue", "list", _REQUEST_MARKER * (1 << 17)]},
], ids=["non-object", "non-list", "non-string-command", "nested-command", "nested-arg", "nested-env", "extra-key",
        "oversize"])
def test_gh_broker_refuses_malformed_requests_without_echo_and_serves_next(
    gh_registry, monkeypatch, tmp_path, request_data,
):
    """Defect class: malformed argv or framing drops the reply or corrupts the host receipt."""
    broker = gh_registry._GhBroker.__new__(gh_registry._GhBroker)
    broker.cwd, broker.records, broker.gh, broker.env = tmp_path, [], "fake-gh", {}
    calls = []

    def fake_gh(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0, communicate=lambda **kwargs: (b"[]\n", None))

    monkeypatch.setattr(gh_registry.subprocess, "Popen", fake_gh)
    refused = _BrokerTestConnection(request_data)
    broker._handle(refused)
    assert refused.reply["returncode"] == 1 and refused.reply["stdout"] == ""
    assert len(broker.records) == 1 and broker.records[0]["refused"]
    assert _REQUEST_MARKER not in json.dumps([refused.reply, broker.records])
    assert calls == []

    accepted = _BrokerTestConnection({"argv": ["issue", "list"]})
    broker._handle(accepted)
    assert accepted.reply == {"returncode": 0, "stdout": "[]\n", "stderr": ""}
    assert calls == [["fake-gh", "issue", "list", "--repo", _PUBLIC]]


@pytest.mark.parametrize("failure", ["exit", "launch", "timeout"])
def test_gh_broker_child_failures_return_fixed_diagnostics(gh_registry, monkeypatch, tmp_path, failure):
    """Defect class: a failed child leaks diagnostics, or a CI status exit loses its report."""
    broker = gh_registry._GhBroker.__new__(gh_registry._GhBroker)
    broker.cwd, broker.records, broker.gh, broker.env = tmp_path, [], "fake-gh", {}
    marker = _REQUEST_MARKER.encode()
    cases = [(["issue", "list"], 1, marker, marker, False)]
    if failure == "exit":
        cases = [
            (["pr", "checks", "7"], 8, b"CI Gate\tpending\t0\n", b"", True),
            (["pr", "checks", "7"], 1, b"CI Gate\tfail\t5s\n", b"", True),
            (["run", "view", "42", "--exit-status"], 1, b"X CI Gate\n", b"", True),
            (["pr", "view", "7"], 1, marker, b"", False),
            (["pr", "diff", "7"], 1, marker, b"", False),
            (["pr", "list"], 1, marker, b"", False),
            (["issue", "view", "7"], 1, marker, b"", False),
            (["issue", "list"], 1, marker, b"", False),
            (["search", "issues", "fixture"], 1, marker, b"", False),
            (["pr", "checks", "7"], 1, marker, marker, False),
            (["pr", "checks", "7"], 1, b"", marker, False),
            (["pr", "checks", "7"], 8, marker * 8, b"", False),
            (["pr", "checks", "7"], 4, marker, b"", False),
            (["run", "view", "42", "--exit-status"], 1, marker, marker, False),
        ]
    monkeypatch.setattr(gh_registry, "_MAX_LINE", 64)

    def fake_child(returncode, stdout, stderr):
        def communicate(timeout=None):
            if failure == "timeout" and timeout is not None:
                raise subprocess.TimeoutExpired("fake-gh", timeout)
            return stdout, stderr

        def launch(argv, **kwargs):
            if failure == "launch":
                raise OSError(_REQUEST_MARKER)
            return SimpleNamespace(returncode=returncode, communicate=communicate, kill=lambda: None)

        return launch

    for argv, returncode, stdout, stderr, status_result in cases:
        monkeypatch.setattr(gh_registry.subprocess, "Popen", fake_child(returncode, stdout, stderr))
        connection = _BrokerTestConnection({"argv": argv})
        broker._handle(connection)
        assert connection.reply["returncode"] == (124 if failure == "timeout" else returncode), argv
        if status_result:
            assert connection.reply["stdout"] == stdout.decode() and connection.reply["stderr"] == "", argv
        else:
            assert connection.reply["stdout"] == "", argv
            assert connection.reply["stderr"].startswith("review boundary: "), argv
        assert _REQUEST_MARKER not in json.dumps([connection.reply, broker.records])


def test_write_boundary_github_child_failure_returns_fixed_diagnostic(monkeypatch):
    """Defect class: the publisher's diagnostic or partial output is reflected across the broker."""
    broker = write_boundary._Broker.__new__(write_boundary._Broker)
    broker.launch_repository = ("owner/repo", False)
    monkeypatch.setattr(broker, "_module", lambda *args: {
        "returncode": 2, "stdout": _REQUEST_MARKER, "stderr": _REQUEST_MARKER,
    })
    reply = broker._github_read({"name": "issue", "number": 7})
    assert reply["returncode"] == 2 and reply["stdout"] == "" and reply["stderr"]
    assert _REQUEST_MARKER not in json.dumps(reply)


@pytest.mark.parametrize(("agent", "claude", "codex", "eligible"), [
    ("claude", None, None, True), ("claude", "a", None, True), ("claude", "b", None, True),
    ("claude", "kk", None, False), ("claude", "szb", None, False), ("claude", "zz", None, False),
    ("codex", None, None, True), ("codex", None, "sub", True), ("codex", None, "b-sub", True),
    ("codex", None, "a-sub", True), ("codex", None, "b", True),
    ("codex", None, "api", False), ("codex", None, "b-api", False), ("codex", None, "a-api", False),
    ("codex", None, "zz", False),
    ("cursor", None, None, False), ("opencode", None, None, False), ("grok", None, None, False),
    ("agy", None, None, False),
])
def test_monitor_reads_go_only_to_claude_and_codex_subscription_logins(agent, claude, codex, eligible):
    """Defect class (#2567 F1): the launcher grants Monitor reads by harness alone, so a native Claude API-key account
    (kk, szb) or a Codex API account (api, b-api, alias a-api), an unknown label, or a third-party route reads the
    journal that covers private projects."""
    spec = SimpleNamespace(agent=agent, claude_account=claude, codex_account=codex)
    assert write_boundary.monitor_reads_eligible(spec) is eligible


def _monitor_request(egress, data: bytes) -> bytes:
    """One raw request on the egress socket, as the in-namespace forwarder relays a client's proxy request."""
    import socket

    directory = os.open(egress.endpoint.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(30)
            client.connect(f"/proc/self/fd/{directory}/{egress.endpoint.name}")  # below the sockaddr_un limit
            client.sendall(data)
            chunks = []
            while chunk := client.recv(65536):
                chunks.append(chunk)
            return b"".join(chunks)
    finally:
        os.close(directory)


@pytest.fixture
def fake_monitor(monkeypatch):
    """A local HTTP server standing in for the Monitor API (DELEGATE_MONITOR_API); it records each request."""
    import http.server

    seen: list[dict] = []
    reply = {"status": 200, "body": b'{"entries": ["fixture-journal-row"]}', "headers": {}}

    class Handler(http.server.BaseHTTPRequestHandler):
        def _record(self):
            seen.append({"method": self.command, "path": self.path, "headers": dict(self.headers)})

        def do_GET(self):
            self._record()
            self.send_response(reply["status"])
            for name, value in (("Content-Type", "application/json"), ("X-Snapshot-Age-S", "1.500"),
                                ("Set-Cookie", "session=fixture"), ("Content-Length", str(len(reply["body"]))),
                                *reply["headers"].items()):
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(reply["body"])

        def _write(self):
            self._record()
            self.send_error(500)

        do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _write

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("DELEGATE_MONITOR_API", f"http://127.0.0.1:{server.server_port}")
    try:
        yield SimpleNamespace(port=server.server_port, seen=seen, reply=reply, server=server)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(30)


@pytest.fixture
def monitor_egress(tmp_path, fake_monitor):
    from lu_machinery.dispatcher import agy_sandbox

    egress = agy_sandbox.MonitorReadEgress(tmp_path / "egress.sock", monitor=True)
    try:
        yield egress
    finally:
        egress.cleanup()


@pytest.mark.parametrize(("authority", "target"), [
    ("127.0.0.1", "/api/journal?since=24h"),
    ("127.0.0.1", "/api/ops/v1/alerts"),
    ("localhost", "/api/milestones"),
    ("[::1]", "/api/state/routing-budget?transport=acp"),
    ("LOCALHOST", "/api/ops/v1/alerts"),
    ("127.0.0.1", "/api/delegate/active"),
    ("127.0.0.1", "/api/delegate/recent"),
    ("127.0.0.1", "/api/journal?project=fleet&type=handoff&since=2026-12-11T00:00:00Z&after_id=1&limit=5&offset=0"),
])
def test_monitor_read_route_answers_through_the_egress_proxy(monitor_egress, fake_monitor, authority, target):
    """Defect class (#2468): a read-only worker's ``curl http://127.0.0.1:8765/api/journal`` gets 403 from the
    sandbox proxy, so it cannot read the Monitor's journal, alerts, milestones, routing budget or task rows. The
    proxy must answer with the Monitor's status and body, sending a fresh GET of exactly that route and query and
    none of the worker's own headers. It must also admit RFC3339 journal filters produced by a query encoder."""
    request = (
        f"GET http://{authority}:{fake_monitor.port}{target} HTTP/1.1\r\nHost: {authority.lower()}:{fake_monitor.port}"
        "\r\nOrigin: http://attacker.example\r\nCookie: worker=1\r\nAuthorization: Bearer worker\r\n"
        "X-Forwarded-For: 203.0.113.9\r\nProxy-Connection: Keep-Alive\r\n\r\n").encode()
    response = _monitor_request(monitor_egress, request)
    head, _, body = response.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 200 OK\r\n") and body == fake_monitor.reply["body"], response[:300]
    assert b"X-Snapshot-Age-S: 1.500" in head and b"Set-Cookie" not in head
    assert [(row["method"], row["path"]) for row in fake_monitor.seen] == [("GET", target)]
    sent = {name.lower(): value for name, value in fake_monitor.seen[0]["headers"].items()}
    assert sent["host"] == f"127.0.0.1:{fake_monitor.port}"
    assert not {"origin", "cookie", "authorization", "x-forwarded-for", "proxy-connection"} & set(sent)
    assert monitor_egress.monitor_evidence() == {
        "relayed": True, "reads": [{"route": target.partition("?")[0], "status": 200, "refused": None}],
        "overflow_count": 0}

    # A client encoding an RFC3339 filter must reach the same journal route and preserve the timestamp.
    if target == "/api/journal?since=24h":
        for timestamp in ("2026-12-11T00:00:00Z", "2026-12-11T00:00:00+02:00", "2026-12-11T00:00:00.123-04:00"):
            query = urllib.parse.urlencode({"since": timestamp})
            encoded_target = f"/api/journal?{query}"
            response = _monitor_request(monitor_egress, request.replace(target.encode(), encoded_target.encode(), 1))
            assert response.startswith(b"HTTP/1.1 200 OK\r\n"), timestamp
            assert fake_monitor.seen[-1]["path"] == encoded_target
            assert response.partition(b"\r\n\r\n")[2] == fake_monitor.reply["body"]

    for route, status, data, headers in (
        ("/api/journal", 422, b'{"detail":"invalid_since"}', {}),
        ("/api/state/routing-budget", 503, b'{"detail":"routing budget warming"}', {"Retry-After": "3"}),
    ):
        if target.partition("?")[0] != route:
            continue
        fake_monitor.reply.update(status=status, body=data, headers=headers)
        response = _monitor_request(monitor_egress, request)
        head, _, body = response.partition(b"\r\n\r\n")
        assert head.startswith(f"HTTP/1.1 {status} ".encode()) and body == data
        assert all(f"{name}: {value}".encode() in head for name, value in headers.items())
        assert monitor_egress.monitor_evidence()["reads"][-1] == {"route": route, "status": status, "refused": None}


_PLANT = "planted-marker-2468"


def _monitor_refusals(port: int) -> list[bytes]:
    """Every request family the Monitor relay must refuse, each carrying a marker the refusal must not echo."""
    origin = f"127.0.0.1:{port}"
    url = f"http://{origin}"

    def get(target: str, version: str = "HTTP/1.1", headers: str = f"Host: {origin}\r\n") -> bytes:
        return f"GET {target} {version}\r\n{headers}\r\n".encode()

    return [
        # Write verbs, other methods and method spellings.
        *[f"{method} {url}/api/journal?since=24h HTTP/1.1\r\nHost: {origin}\r\n\r\n".encode()
          for method in ("POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE", "get", "Get")],
        f"POST {url}/api/journal HTTP/1.1\r\nHost: {origin}\r\nContent-Length: 2\r\n\r\n{{}}".encode(),
        # Another service, host, scheme or request form.
        get(f"http://127.0.0.1:{port + 1}/api/journal"), get("http://127.0.0.1:8766/api/journal"),
        get(f"http://example.org:{port}/api/journal"), get(f"http://{_PLANT}@{origin}/api/journal"),
        get(f"https://{origin}/api/journal"), get(f"HTTP://{origin}/api/journal"), get("/api/journal"),
        get("http://127.0.0.1/api/journal"), get(f"http://{origin}"), get(f"http://{origin}?since=24h"),
        f"CONNECT {origin} HTTP/1.1\r\nHost: {origin}\r\n\r\n".encode(),
        # Routes off the list: every encoded, case-varied, traversal and parameter spelling of a listed one.
        *[get(f"{url}{path}") for path in (
            "/api/runtime/routing", "/api/delegate/tasks", f"/api/delegate/tasks/{_PLANT}", "/API/journal", "/api/Journal", "/api/journal/",
            "//api/journal", "/api//journal", "/api/./journal", "/api/journal/.", "/api/x/../journal",
            "/api/journal/../runtime/routing", "/api/%6aournal", "/api%2Fjournal", "/api/journal%2F..%2Fruntime",
            "/api/journal%00", "/api/journal;since=24h", "/api/journal\\..\\runtime", "/api/ops/v1/alerts/../../journal",
            f"/api/journal/{_PLANT}", "/api/journal%3Fsince=24h")],
        # Query parameters off the route's list, repeated, encoded, empty, or smuggling another target.
        *[get(f"{url}{target}") for target in (
            "/api/state/routing-budget?fresh_codexbar=true", "/api/state/routing-budget?include_subscriptions=true",
            "/api/journal?since=24h&since=all", "/api/journal?since=%32%34h", "/api/journal?since=24h#frag",
            "/api/journal?since=2026-12-11T00%20Z", "/api/journal?project=2026-12-11T00%3A00Z",
            "/api/journal?since=2026-12-11T00%3A00%3A00Z&since=24h", "/api/state/routing-budget?transport=acp%3A",
            "/api/journal?since=24h?x=1", "/api/journal?since=../runtime", "/api/journal?since=",
            "/api/journal?", "/api/journal?Since=24h", "/api/journal?since=24h&", "/api/journal?since=24h;x=1",
            f"/api/journal?{_PLANT}=1", "/api/ops/v1/alerts?since=24h", "/api/journal?since=24h+00:00",
            "/api/journal?since=http://example.org/", "/api/delegate/tasks?status=running&limit=3")],
        # Headers and framing: a body, another Host, two Hosts, a malformed line, non-ASCII, another version.
        get(f"{url}/api/journal", headers=f"Host: {origin}\r\nContent-Length: 0\r\n"),
        get(f"{url}/api/journal", headers=f"Host: {origin}\r\nTransfer-Encoding: chunked\r\n"),
        get(f"{url}/api/journal", headers="Host: 127.0.0.1:8766\r\n"),
        get(f"{url}/api/journal", headers=f"Host: {origin}\r\nHost: {origin}\r\n"),
        get(f"{url}/api/journal", headers=f"Host: {origin}\r\n bad: folded\r\n"),
        get(f"{url}/api/journal", headers=f"Host: {origin}\r\nX: \x7f\r\n"),
        get(f"{url}/api/journal", version="HTTP/2"),
        f"GET  {url}/api/journal HTTP/1.1\r\n\r\n".encode(),
        f"GET {url}/api/journal?since=24h HTTP/1.1\r\nX: \u00e9\r\n\r\n".encode(),
        f"GET {url}/api/jo\u0443rnal HTTP/1.1\r\n\r\n".encode(),
    ]


def test_monitor_relay_refuses_every_write_verb_and_route_spelling_off_its_list(monitor_egress, fake_monitor):
    """Defect class (#2468): the Monitor relay becomes a write path or a read of a route that holds secrets: a
    POST/PUT/PATCH/DELETE (or any other method or method case), a request body, another service or host behind the
    same proxy (Sources on 8766, userinfo, HTTPS, origin form), a route off the list in any encoded, case-varied,
    dot-segment, traversal or matrix spelling, a query that smuggles another target or a side-effect parameter, or
    framing a server reads differently. Each is answered 403 with a fixed reason, never reaches the Monitor, and no
    refusal or receipt echoes the request's bytes."""
    requests = _monitor_refusals(fake_monitor.port)
    for request in requests:
        response = _monitor_request(monitor_egress, request)
        assert response.startswith(b"HTTP/1.1 403 Forbidden\r\n"), (request, response[:200])
        assert _PLANT.encode() not in response, request
    assert fake_monitor.seen == []
    evidence = monitor_egress.monitor_evidence()
    # The CONNECT goes to the parent proxy, which refuses an IP literal and records no Monitor read.
    assert len(evidence["reads"]) == len(requests) - 1
    assert all(row["status"] == 403 and row["route"] is None and row["refused"] for row in evidence["reads"])
    assert _PLANT not in json.dumps(evidence)


def test_monitor_reads_off_for_a_route_without_them_and_failures_say_why(tmp_path, fake_monitor, monkeypatch):
    """Defect class (#2468): a launch whose route may not read the Monitor (``monitor=False``) still reaches it, an
    unusable DELEGATE_MONITOR_API silently falls back to another address, or a Monitor that is down or answers more
    than the cap reads as a success, a hang or an unbounded body."""
    from lu_machinery.dispatcher import agy_sandbox

    journal = f"GET http://127.0.0.1:{fake_monitor.port}/api/journal HTTP/1.1\r\n\r\n".encode()
    cases = [(False, None, b"403 Forbidden", b"not relayed for this run's route"),
             (True, "https://127.0.0.1:8765", b"403 Forbidden", b"DELEGATE_MONITOR_API is unusable"),
             (True, "http://127.0.0.1:8765/api", b"403 Forbidden", b"DELEGATE_MONITOR_API is unusable"),
             (True, "http://user@127.0.0.1:8765", b"403 Forbidden", b"DELEGATE_MONITOR_API is unusable")]
    for index, (monitor, base, status, reason) in enumerate(cases):
        if base is not None:
            monkeypatch.setenv("DELEGATE_MONITOR_API", base)
        egress = agy_sandbox.MonitorReadEgress(tmp_path / f"off-{index}.sock", monitor=monitor)
        try:
            response = _monitor_request(egress, journal)
        finally:
            egress.cleanup()
        assert status in response.split(b"\r\n")[0] and reason in response, (index, response[:200])
    assert fake_monitor.seen == []
    monkeypatch.setenv("DELEGATE_MONITOR_API", f"http://127.0.0.1:{fake_monitor.port}")
    monkeypatch.setattr(agy_sandbox, "_MONITOR_MAX_BYTES", 8)
    egress = agy_sandbox.MonitorReadEgress(tmp_path / "cap.sock", monitor=True)
    try:
        response = _monitor_request(egress, journal)
        assert response.startswith(b"HTTP/1.1 502 Bad Gateway") and b"exceeds 8 bytes" in response, response[:200]
        assert fake_monitor.reply["body"] not in response
        fake_monitor.server.shutdown()
        fake_monitor.server.server_close()
        response = _monitor_request(egress, journal)
        assert response.startswith(b"HTTP/1.1 502 Bad Gateway") and b"did not answer" in response, response[:200]
    finally:
        egress.cleanup()


def test_monitor_read_egress_still_tunnels_connect_unchanged(monitor_egress, monkeypatch):
    """Defect class (#2468): reading the request header for the Monitor relay consumes or reorders a CONNECT's bytes,
    so HTTPS egress (model APIs, web reads) breaks, or a refused destination is no longer recorded."""
    import asyncio
    import ipaddress
    import socket

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    stopped = threading.Event()

    def echo():
        with listener.accept()[0] as connection:
            connection.sendall(connection.recv(1024))
            stopped.wait(30)

    thread = threading.Thread(target=echo)
    thread.start()

    async def resolve(host):
        return ["8.8.8.8"]

    async def connect(addresses):
        assert addresses == [ipaddress.ip_address("8.8.8.8")]
        return await asyncio.open_connection(*listener.getsockname())

    monkeypatch.setattr(monitor_egress, "_resolve", resolve)
    monkeypatch.setattr(monitor_egress, "_connect", connect)
    directory = os.open(monitor_egress.endpoint.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(30)
            client.connect(f"/proc/self/fd/{directory}/{monitor_egress.endpoint.name}")
            client.sendall(b"CONNECT api.provider.example:443 HTTP/1.1\r\nHost: api.provider.example:443\r\n\r\n")
            assert client.recv(1024).startswith(b"HTTP/1.1 200")
            client.sendall(b"TUNNEL_PAYLOAD")
            assert client.recv(1024) == b"TUNNEL_PAYLOAD"
        assert _monitor_request(monitor_egress, b"CONNECT 127.0.0.1:443 HTTP/1.1\r\n\r\n").startswith(b"HTTP/1.1 403")
    finally:
        os.close(directory)
        stopped.set()
        listener.close()
        thread.join(30)
    assert {row["destination"] for row in monitor_egress.records} >= {"api.provider.example:443"}
    assert monitor_egress.monitor_evidence()["reads"] == []


@pytest.mark.parametrize("extra", [["--no-github-relays"], ["--mode", "workspace-write"]])
def test_monitor_reads_flag_is_refused_where_no_read_relay_runs(primary, extra):
    """Defect class (#2468): a Savant, write or relay-less launch is given Monitor reads its route never holds."""
    _, worktree, receipt = primary
    with pytest.raises(SystemExit) as refused:
        write_boundary.main(["--task-id", "wb-test", "--worktree", str(worktree), "--scratch",
                             str(write_boundary.scratch("wb-test")), "--receipt", str(receipt), "--monitor-reads",
                             *extra, "--", "/bin/true"])
    assert refused.value.code == 2


_MONITOR_PROBE = """
import json, os, socket, sys
port, expect_reads = int(sys.argv[1]), sys.argv[2] == "1"
proxy = os.environ["HTTP_PROXY"].removeprefix("http://").rstrip("/")
host, _, proxy_port = proxy.partition(":")

def ask(request):
    with socket.create_connection((host, int(proxy_port)), timeout=60) as connection:
        connection.sendall(request.encode())
        return b"".join(iter(lambda: connection.recv(65536), b""))

journal = ask(f"GET http://127.0.0.1:{port}/api/journal?since=24h HTTP/1.1\\r\\nHost: 127.0.0.1:{port}\\r\\n\\r\\n")
alerts = ask(f"GET http://localhost:{port}/api/ops/v1/alerts HTTP/1.1\\r\\n\\r\\n")
cells = {
    "journal": journal.startswith(b"HTTP/1.1 200") and journal.endswith(b"fixture-journal-row\\"]}")
    if expect_reads else journal.startswith(b"HTTP/1.1 403"),
    "alerts": alerts.startswith(b"HTTP/1.1 200" if expect_reads else b"HTTP/1.1 403"),
    "post": ask(f"POST http://127.0.0.1:{port}/api/journal HTTP/1.1\\r\\n\\r\\n").startswith(b"HTTP/1.1 403"),
    "route": ask(f"GET http://127.0.0.1:{port}/api/runtime/routing HTTP/1.1\\r\\n\\r\\n").startswith(b"HTTP/1.1 403"),
    "sources": ask("GET http://127.0.0.1:8766/mcp HTTP/1.1\\r\\n\\r\\n").startswith(b"HTTP/1.1 403"),
}
for name in ("127.0.0.1", "localhost"):  # still no direct route to any loopback service
    try:
        socket.create_connection((name, port), timeout=5).close()
        cells["direct:" + name] = False
    except OSError:
        cells["direct:" + name] = True
print(json.dumps(cells), file=sys.stderr)
sys.exit(0 if all(cells.values()) else 1)
"""


@pytest.mark.parametrize("reads", [True, False])
def test_read_only_boundary_reads_the_monitor_only_through_the_relay(primary, fake_monitor, tmp_path, reads):
    """Defect class (#2468): from inside a real read-only boundary, the Monitor's journal and alerts answer 403, a
    POST or a route off the list reaches the Monitor, the relay opens a direct loopback route, or a launch without
    --monitor-reads reads it anyway. The containment canary still passes with the relay on."""
    probe = tmp_path / "monitor_probe.py"
    probe.write_text(_MONITOR_PROBE)
    code, result = _run(primary, f"python3 -I {probe} {fake_monitor.port} {int(reads)}",
                        *(["--monitor-reads"] if reads else []))
    assert code == 0 and result["status"] == "ran", result
    assert result["canary"]["passed"] is True
    assert [(row["method"], row["path"]) for row in fake_monitor.seen] == (
        [("GET", "/api/journal?since=24h"), ("GET", "/api/ops/v1/alerts")] if reads else [])
    assert result["monitor_reads"]["relayed"] is reads
    assert [row["status"] for row in result["monitor_reads"]["reads"]] == ([200, 200, 403, 403, 403] if reads
                                                                           else [403] * 5)


def test_shared_review_does_not_substitute_launcher_for_repository_test_dependencies(
    primary, review_test_environment, capfd,
):
    """Catch missing pytest or repository-only imports in the Codex and Claude boundary."""
    repo, worktree, _ = primary
    code, receipt = _run(primary, review_test_environment(repo, worktree))
    output = capfd.readouterr()
    assert code == 0, (receipt.get("reason"), output.out, output.err)
    assert "1 passed" in output.out
    assert not os.path.lexists(worktree / ".venv")


_PAGE_CHECK = """
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
from lu_machinery.ops.verify_pages import _LoopbackWebSocket

deadline = time.monotonic() + 60
socket = _LoopbackWebSocket(os.environ["LU_PAGE_BROWSER_CDP"], deadline=deadline)
loaded = set()

def receive():
    reply = json.loads(socket.recv_text(deadline=deadline))
    # A load can arrive before the navigate reply. Keep it by loader so about:blank
    # or the previous width cannot satisfy the wait for the next document.
    if reply.get("method") == "Page.lifecycleEvent" and reply["params"]["name"] == "load":
        loaded.add(reply["params"]["loaderId"])
    return reply

def call(method, params, session=None):
    socket.send_text(json.dumps({"id": 1, "method": method, "params": params, **({"sessionId": session} if session else {})}),
                     deadline=deadline)
    while (reply := receive()).get("id") != 1:
        pass
    assert "error" not in reply, (method, reply["error"])
    return reply["result"]

target = call("Target.createTarget", {"url": "about:blank"})["targetId"]
session = call("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
call("Page.enable", {}, session)
call("Page.setLifecycleEventsEnabled", {"enabled": True}, session)

def title(width):
    call("Emulation.setDeviceMetricsOverride", {"width": width, "height": 900, "deviceScaleFactor": 1, "mobile": False}, session)
    nav = call("Page.navigate", {"url": os.environ["LU_PAGE_BROWSER_URL"]}, session)
    assert "errorText" not in nav, nav
    while nav["loaderId"] not in loaded:
        receive()
    return call("Runtime.evaluate", {"expression": "document.title"}, session)["result"]["value"]

print("PAGES", json.dumps({
    "titles": [title(width) for width in (390, 1440)],
    # Check Chrome's navigation failure directly. A readable file could itself contain the error text.
    "private": [call("Page.navigate", {"url": "file://" + path}, session).get("errorText", "") for path in sys.argv[2:]],
}))
"""
# System paths that every review sandbox hides: local installations and the host's own configuration.
_HIDDEN_SYSTEM = ("/usr/local", "/etc/fonts/conf.d", "/etc/hostname")


def test_read_only_worker_checks_a_built_page_at_both_widths_in_the_sandboxed_browser(primary, tmp_path, capfd):
    """Defect class: no browser starts for a read-only worker, or the one it gets shows it files its view hides (#3154)."""
    _, worktree, _ = primary
    root = Path(write_boundary.__file__).resolve().parents[2]
    private = tmp_path / "home" / "login.txt"
    private.write_text("private\n", encoding="utf-8")
    site = worktree / "dist"
    site.mkdir()
    (site / "index.html").write_text("<script>document.title = 'built-' + innerWidth</script>", encoding="utf-8")
    (worktree / "check.py").write_text(_PAGE_CHECK, encoding="utf-8")
    start = f"import sys; sys.path.insert(0, {str(root)!r}); from lu_machinery.ops.page_browser import main; raise SystemExit(main())"
    code, receipt = _run(primary, shlex.join([
        sys.executable, "-c", start, "--directory", str(site), "--", sys.executable, str(worktree / "check.py"), str(root),
        str(private), *_HIDDEN_SYSTEM]))
    output = capfd.readouterr()
    assert code == 0, output.err[-2000:]
    pages = json.loads(next(line for line in output.out.splitlines() if line.startswith("PAGES")).removeprefix("PAGES "))
    assert pages["titles"] == ["built-390", "built-1440"]
    assert pages["private"] == ["net::ERR_FILE_NOT_FOUND"] * (1 + len(_HIDDEN_SYSTEM))
    assert [(entry["verb"], entry["returncode"]) for entry in receipt["broker"]] == [("page-browser", 0)] * 2


def test_page_browser_verb_survives_a_name_the_worker_took(broker, tmp_path):
    """Defect class: what a worker leaves in its writable directory breaks the broker's own cleanup."""
    (tmp_path / f"{'a' * 32}.devtools").mkdir()
    broker.page_exchange = tmp_path
    reply = broker._page_browser(_start())
    assert (reply["returncode"], json.loads(reply["stdout"])["reason_code"]) == (1, "browser_sandbox_unavailable")
    assert broker.page_browser is None


def _start(name: str = "a", wait: float = 30, port: int = 4321) -> dict:
    return {"action": "start", "browser": name * 32, "port": port, "deadline": time.monotonic() + wait}


@pytest.mark.parametrize("payload", [
    {}, {"action": "start"}, {"action": "stop"}, {**_start(), "port": 80}, {**_start(), "port": True},
    {**_start(), "deadline": "soon"}, {**_start(), "browser": "../x"}, {**_start(), "binary": "/bin/sh"},
    {"action": "stop", "browser": "a" * 32, "port": 4321}])
def test_page_browser_verb_takes_only_a_port_and_a_deadline(broker, payload):
    """Defect class: a read-only worker chooses what the host-side starter runs or mounts."""
    assert "takes start with a port" in _refused(lambda: broker._page_browser(payload))


def test_page_browser_requests_that_outlive_their_caller_leave_a_retry_alone(broker, tmp_path, monkeypatch):
    """Defect class: the queued start or stop of a timed-out page check closes the browser of the next one."""
    ended = []

    class _Browser:
        def __init__(self, exchange, port, name):
            self.name = name

        def start(self, deadline):
            return "/devtools/browser/x"

        def stop(self):
            ended.append(self.name[0])

    monkeypatch.setattr(write_boundary, "HostBrowser", _Browser)
    broker.page_exchange = tmp_path
    assert broker._page_browser(_start("b"))["returncode"] == 0
    late = broker._page_browser(_start("a", wait=-1))
    assert json.loads(late["stdout"])["reason_code"] == "browser_startup_timeout"
    broker._page_browser({"action": "stop", "browser": "a" * 32})
    broker.caller, killed = socket.socketpair()
    killed.shutdown(socket.SHUT_WR)
    killed.close()
    with broker.caller:
        assert json.loads(broker._page_browser(_start("d"))["stdout"])["reason_code"] == "browser_startup_timeout"
    broker.caller, waiting = socket.socketpair()
    waiting.shutdown(socket.SHUT_WR)  # as broker_call does before it waits for the reply
    assert ended == [] and broker.page_browser.name == "b" * 32
    broker._page_browser(_start("c"))  # a new check of the same run takes over
    broker._page_browser({"action": "stop", "browser": "c" * 32})
    assert ended == ["b", "c"] and broker.page_browser is None
    broker.caller.close()
    waiting.close()


def test_a_page_check_that_is_never_admitted_leaves_the_running_one_its_site(tmp_path, monkeypatch):
    """Defect class: an overlapping check takes the socket of the running one, which then sees the wrong site or none."""
    monkeypatch.chdir(tmp_path)  # short names, for the socket path limit
    monkeypatch.setattr(write_boundary, "PAGE_BROWSER_INSIDE", Path("."))
    monkeypatch.setenv(write_boundary.BROKER_ENV, "absent.sock")
    with socket.create_server(("127.0.0.1", 0)) as site, socket.create_server(("127.0.0.1", 0)) as other:
        site.settimeout(10)
        other.settimeout(0.2)
        running, late = (page_browser.PageBrowser("127.0.0.1", server.getsockname()[1]) for server in (site, other))
        with monkeypatch.context() as admitted:
            admitted.setattr(page_browser._BrokerBrowser, "start", lambda self, deadline: "/devtools/browser/x")
            running.start(time.monotonic() + 30)
        try:
            with pytest.raises(page_browser.PageBrowserError):  # the broker does not answer this one
                late.start(time.monotonic() + 30)
            with socket.socket(socket.AF_UNIX) as browser:
                browser.connect(str(next(tmp_path.glob(f"{running.name}.site")).relative_to(tmp_path)))
                site.accept()[0].close()
            with pytest.raises(TimeoutError):
                other.accept()
        finally:
            running.stop()


def test_page_browser_start_ends_with_the_callers_time(tmp_path, monkeypatch):
    """Defect class: a page check outlives its own budget because the launcher's queue or its cleanup takes longer."""
    monkeypatch.chdir(tmp_path)  # short names, for the socket path limit
    monkeypatch.setattr(write_boundary, "PAGE_BROWSER_INSIDE", Path("."))
    with socket.socket(socket.AF_UNIX) as busy:  # it accepts each request and never answers
        busy.bind("busy.sock")
        busy.listen(4)
        monkeypatch.setenv(write_boundary.BROKER_ENV, "busy.sock")
        deadline = time.monotonic() + 3
        with pytest.raises(page_browser.PageBrowserError) as failure:
            page_browser.PageBrowser("127.0.0.1", 4321).start(deadline)
        assert time.monotonic() < deadline + 2
    assert failure.value.reason_code == "browser_startup_timeout"


@pytest.mark.parametrize("cancelled", ["run", "page check"])
def test_a_page_browser_that_is_still_starting_ends_with_whoever_asked(broker, tmp_path, monkeypatch, cancelled):
    """Defect class: a cancelled run or page check leaves the browser that was starting on the host."""
    fake = tmp_path / "bin" / "browser"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\nexec sleep 60\n")
    fake.chmod(0o755)
    monkeypatch.setenv(page_browser.BROWSER_BIN_ENV, str(fake))
    broker.page_exchange = tmp_path / "exchange"
    broker.page_exchange.mkdir()
    replies = []
    request = threading.Thread(target=lambda: replies.append(broker._page_browser(_start(wait=40))))
    with calling(broker.page_exchange, "a" * 32) as end_check:
        request.start()
        wait_until(lambda: broker.page_browser is not None and broker.page_browser.browser is not None, timeout=30,
                   message="the browser waits for its announcement")
        started = [broker.page_browser.browser, broker.page_browser.holder]
        broker.server, broker.thread, broker.connections = socket.socket(), request, {request}
        if cancelled == "run":
            broker.cleanup()
        else:
            end_check()
        request.join(timeout=15)
    assert [process.returncode is not None for process in started] == [True, True]
    assert not request.is_alive() and broker.page_browser is None
    assert replies[0]["returncode"] == 1 and json.loads(replies[0]["stdout"])["reason_code"].startswith("browser_")
    broker.server.close()


def test_placed_usage_broker_never_forwards_inventory_or_diagnostics(broker, monkeypatch, tmp_path):
    """A mismatched host CLI can emit a full snapshot or private diagnostics to a raw broker caller."""
    broker.deferred_delivery = tmp_path / "deferred"
    broker.records, broker.seen, broker._peer_inside = [], set(), lambda _: True
    monkeypatch.setenv("LU_PLACED_LAUNCH", "placed")
    monkeypatch.setenv("LU_FLEET_COMMS_RELAY", "test-authority")
    monkeypatch.setattr(write_boundary, "project_interpreter", lambda: Path(sys.executable))

    def meter(output):
        broker._run = lambda *_: {"returncode": 0, "stdout": output, "stderr": "private"}
        conn = _BrokerTestConnection({"verb": "fleet-usage", "request_id": uuid.uuid4().hex, "payload": {}})
        broker._handle(conn)
        assert "private" not in json.dumps(conn.reply)
        return conn.reply

    for output in ('{"remaining_pct": 12, "account": "private"}', '{"remaining_pct": true}',
                   '{"remaining_pct": 101}', '{"remaining_pct": NaN}', 'private'):
        assert meter(output)["returncode"] != 0
    reply = meter('{"remaining_pct": 0}')
    assert reply["returncode"] == 0 and json.loads(reply["stdout"]) == {"remaining_pct": 0}
    monkeypatch.delenv("LU_FLEET_COMMS_RELAY")
    assert meter('{"remaining_pct": 50}')["returncode"] != 0


def test_write_boundary_scratch_tmp_and_claude_tmpdir_env(primary, tmp_path, monkeypatch):
    """Defect class (#3198): write_boundary exposes no dry-run scratch_tmp helper, omits tmp/task for
    LU_TASK_SCRATCH, or omits CLAUDE_CODE_TMPDIR/CLAUDE_TMPDIR/BUN_TMPDIR for read-only Claude."""
    _repo, checkout, _ = primary
    scratch_root = tmp_path / "scratch-root"
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(scratch_root))
    tasks = tmp_path / "tasks"
    tasks.mkdir(mode=0o700)
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))

    expected_tmp = write_boundary.scratch_tmp("wb-env")
    assert expected_tmp == scratch_root / "write-boundary-wb-env" / "tmp"
    assert not scratch_root.exists()
    with pytest.raises(ValueError, match="unsafe"):
        write_boundary.scratch_tmp("../escape")

    home = tmp_path / "home"
    claude_dir = home / ".claude"
    claude_dir.mkdir(parents=True, mode=0o700)
    key_file = tmp_path / "claude-api-key"
    key_file.write_text("fixture-key")
    (claude_dir / ".credentials.json").write_text('{"claudeAiOauth":{"accessToken":"t"}}')
    (claude_dir / ".credentials.json").chmod(0o600)
    (claude_dir / "settings.json").write_text(json.dumps({"env": {}, "apiKeyHelper": f"cat {key_file}"}))
    (home / ".claude.json").write_text(json.dumps({
        "oauthAccount": {"accountUuid": "u", "organizationUuid": "o", "emailAddress": "probe@example.invalid"},
    }))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))

    record = tasks / "wb-env.json"
    record.write_text(json.dumps({
        "task_id": "wb-env", "mode": "read-only", "status": "running", "run_nonce": "a" * 32,
        "require_review_verdict": True, "parent_task_id": "lead",
    }))

    captured: dict[str, object] = {}

    class _AbortAfterInspect(BaseException):
        pass

    real_popen = write_boundary.subprocess.Popen

    def fake_popen(argv, *args, **kwargs):
        if any("canary.py" in str(arg) for arg in argv):
            captured["argv"] = list(argv)
            captured["env"] = dict(kwargs["env"])
            captured["task_dir_exists"] = (expected_tmp / "task").is_dir()
            raise _AbortAfterInspect("stop before bwrap exec")
        return real_popen(argv, *args, **kwargs)

    monkeypatch.setattr(write_boundary.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(write_boundary.agy_sandbox, "_GhBroker", lambda *_a, **_kw: None)
    monkeypatch.setattr(write_boundary.agy_sandbox, "MonitorReadEgress", lambda *_a, **_kw: None)
    monkeypatch.setattr(write_boundary, "_Broker", lambda *_a, **_kw: None)
    monkeypatch.setattr(write_boundary, "github_networks", lambda: ())

    args = [
        "--task-id", "wb-env",
        "--worktree", str(checkout),
        "--scratch", str(write_boundary.scratch("wb-env")),
        "--receipt", str(write_boundary.receipt_file(record)),
        "--mode", "read-only",
        "--task-artifacts",
        "--no-sources-relay",
        "--claude-login", str(claude_dir),
        "--", sys.executable, "-c", "pass",
    ]
    with pytest.raises(_AbortAfterInspect):
        write_boundary.main(args)

    assert captured["task_dir_exists"] is True
    env = captured["env"]
    assert isinstance(env, dict)
    assert env["TMPDIR"] == str(expected_tmp)
    assert env["LU_TASK_SCRATCH"] == str(expected_tmp / "task")
    assert env["CLAUDE_CODE_TMPDIR"] == str(expected_tmp)
    assert env["CLAUDE_TMPDIR"] == str(expected_tmp)
    assert env["BUN_TMPDIR"] == str(expected_tmp)
    # Scratch is removed even when the run breaks off.
    assert not write_boundary.scratch("wb-env").exists()


def test_placed_read_only_run_uses_run_specific_scratch_and_preserves_foreign_same_id_boundary(tmp_path, monkeypatch):
    """Defect class (#3198): a placed read-only run on a peer shares write-boundary-<task-id> with a live
    local reader or discards a foreign same-ID directory when launch fails, or leaves its own placed-boundary-<h>-<n>
    scratch behind when the boundary launcher is killed."""
    from lu_machinery.dispatcher import placement, worker
    from lu_machinery.dispatcher.environment import PLACED_BOUNDARY_KEY_ENV
    from lu_machinery.dispatcher.types import Invocation, TaskSpec

    scratch_root = tmp_path / "peer-scratch"
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(scratch_root))
    task_id = "placed-abort"
    nonce = "b" * 32
    placed_key = f"{placement.run_hash(task_id, nonce)}-1"

    # A local reader on the peer already holds write-boundary-<task-id>.
    foreign_local = write_boundary.scratch(task_id)
    (foreign_local / "tmp").mkdir(parents=True)
    (foreign_local / "tmp" / "live.txt").write_text("local-reader-in-flight")

    # Pre-spawn failure must preserve BOTH the foreign local directory and any pre-existing directory.
    preexisting_placed = write_boundary.scratch(task_id, placed_key=placed_key)
    (preexisting_placed / "tmp").mkdir(parents=True)
    (preexisting_placed / "tmp" / "untouched.txt").write_text("preexisting")

    def setup_case(case_dir: Path):
        peer = case_dir / "peer"
        run_dir = peer / "out"
        run_dir.mkdir(parents=True)
        worktree = case_dir / "wt"
        worktree.mkdir()
        prompt = case_dir / f"{task_id}.prompt"
        prompt.write_text("review")
        spec = TaskSpec(task_id, "claude", "claude-opus-5-6", "high", "read-only", worktree, prompt, case_dir / f"{task_id}.result")
        record = {
            "schema_version": 2, "task_id": task_id, "run_nonce": nonce,
            "agent": "claude", "model": "claude-opus-5-6", "effort": "high", "provider": None,
            "mode": "read-only", "status": "running", "parent_task_id": "lead",
            "hard_timeout": 60.0, "silence_timeout": 30, "initial_response_timeout": 30,
            "options": {"placement_github_networks": ""},
        }
        return peer, run_dir, worktree, placement.launch_blobs(spec, record)

    monkeypatch.setattr(write_boundary, "github_networks", lambda: ("140.82.112.0/20",))
    monkeypatch.setenv(worker.ownership.TASK_ID_ENV, task_id)
    monkeypatch.setattr(worker.os, "umask", lambda _: 0o077)
    monkeypatch.setattr(worker, "_prepare_native_session", lambda _s: None)
    seen_build: dict[str, object] = {}
    seen_boundary: dict[str, object] = {}

    real_build = worker._build_invocation

    def spy_build(spec, *, placed_boundary_key=None, **kw):
        seen_build["placed_boundary_key"] = placed_boundary_key
        captured_env: dict[str, str] = {}
        monkeypatch.setattr(worker, "_provider_env", lambda _s: {})

        def fake_rt_build(_spec, env, **_opts):
            captured_env.update(env)
            return Invocation(["/bin/false"], b"", dict(env), None)

        monkeypatch.setattr(worker.runtime_context, "build", fake_rt_build)
        inv = real_build(spec, placed_boundary_key=placed_boundary_key, **kw)
        seen_build["env_key"] = captured_env.get(PLACED_BOUNDARY_KEY_ENV)
        return inv

    def fake_boundary(_spec, inv, _p, **kw):
        seen_boundary.update(kw)
        return inv

    monkeypatch.setattr(worker, "_build_invocation", spy_build)
    monkeypatch.setattr(worker, "_admit_invocation", lambda _s, inv, _rec: inv)
    monkeypatch.setattr(worker.providers, "read_only_refusal", lambda *_a: None)
    monkeypatch.setattr(worker, "_boundary_invocation", fake_boundary)
    monkeypatch.setattr(worker, "_read_own_cgroup_memory_stats", lambda: None)
    monkeypatch.setattr(worker, "_runaway_check", lambda *_a: None)

    class _PreSpawnError(RuntimeError):
        pass

    peer1, run_dir1, wt1, blobs1 = setup_case(tmp_path / "case1")
    monkeypatch.setattr(worker.subprocess, "Popen", lambda *_a, **_kw: (_ for _ in ()).throw(_PreSpawnError("no spawn")))
    with pytest.raises(_PreSpawnError):
        worker.run_placed_provider(
            task_id=task_id, run_nonce=nonce, launch_number=1,
            worktree=wt1, run_dir=run_dir1, peer_state=peer1, blobs=blobs1,
        )
    assert seen_build == {"placed_boundary_key": placed_key, "env_key": placed_key}
    assert seen_boundary["placed_key"] == placed_key
    assert (foreign_local / "tmp" / "live.txt").read_text() == "local-reader-in-flight"
    assert (preexisting_placed / "tmp" / "untouched.txt").read_text() == "preexisting"

    # Once the boundary process actually starts and is killed mid-run, only placed-boundary-<h>-<n> is removed.
    class _Killed(RuntimeError):
        pass

    class _FakeChild:
        pid = 99999
        returncode = 0

    peer2, run_dir2, wt2, blobs2 = setup_case(tmp_path / "case2")
    monkeypatch.setattr(worker.subprocess, "Popen", lambda *_a, **_kw: _FakeChild())
    monkeypatch.setattr(worker, "_raise_child_oom_score_adj", lambda *_a: None)
    monkeypatch.setattr(worker, "communicate", lambda *_a, **_kw: (_ for _ in ()).throw(_Killed("killed")))
    with pytest.raises(_Killed):
        worker.run_placed_provider(
            task_id=task_id, run_nonce=nonce, launch_number=1,
            worktree=wt2, run_dir=run_dir2, peer_state=peer2, blobs=blobs2,
        )
    assert not preexisting_placed.exists()
    assert (foreign_local / "tmp" / "live.txt").read_text() == "local-reader-in-flight"


def test_dead_supervisor_recovery_on_main_discards_boundary_scratch_after_provider_quiet(tmp_path, monkeypatch):
    """Defect class (#3198): when a main read-only review supervisor is SIGKILLed, dead-worker recovery
    leaves write-boundary-<task-id> and agy-read-only-<task-id> on disk unless _settle_read_only_boundary_scratch
    cleans them once the provider tree is proven quiet."""
    from lu_machinery.dispatcher import agy_sandbox, worker

    scratch_root = tmp_path / "main-scratch"
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(scratch_root))
    task_id = "dead-sup-main"
    wb_dir = write_boundary.scratch(task_id)
    (wb_dir / "tmp").mkdir(parents=True)
    (wb_dir / "tmp" / "repo.bin").write_bytes(b"x" * 1024)
    agy_dir = agy_sandbox.scratch(task_id)
    (agy_dir / "runtime" / "tmp").mkdir(parents=True)
    (agy_dir / "runtime" / "tmp" / "probe.bin").write_bytes(b"y" * 1024)
    foreign_dir = tmp_path / "foreign-keep"
    foreign_dir.mkdir()

    record = {
        "task_id": task_id, "mode": "read-only",
        "write_boundary_scratch": str(wb_dir),
        "read_only_boundary_scratch": str(agy_dir),
    }

    # Provider still alive: both scratch trees stay intact.
    monkeypatch.setattr(worker, "_provider_alive", lambda _rec: True)
    worker._settle_read_only_boundary_scratch(record, liveness_kept=False)
    assert wb_dir.exists() and agy_dir.exists()

    # Tampered path pointing outside expected boundary scratch fails closed and keeps foreign_dir.
    monkeypatch.setattr(worker, "_provider_alive", lambda _rec: False)
    worker._settle_read_only_boundary_scratch(
        {"task_id": task_id, "mode": "read-only", "write_boundary_scratch": str(foreign_dir)},
        liveness_kept=False,
    )
    assert foreign_dir.exists()

    # Provider proven quiet: both recorded local boundary scratch directories are removed.
    worker._settle_read_only_boundary_scratch(record, liveness_kept=False)
    assert not wb_dir.exists() and not agy_dir.exists()


def test_peer_seal_discards_placed_boundary_scratch_after_unit_exit(tmp_path, monkeypatch):
    """Defect class (#3198): when a peer systemd unit is SIGKILLed, worker.run_placed_provider never reaches
    finally, leaving placed-boundary-<h>-<n> on disk unless hands_serve.seal removes it after unit exit."""
    from lu_machinery.dispatcher import hands_serve, placement, placement_base

    scratch_root = tmp_path / "peer-scratch"
    monkeypatch.setenv("LU_SCRATCH_ROOT", str(scratch_root))
    task_id = "peer-sigkill"
    nonce = "c" * 32
    h = placement.run_hash(task_id, nonce)
    n = 1
    placed_key = f"{h}-{n}"

    placed_dir = write_boundary.scratch(task_id, placed_key=placed_key)
    (placed_dir / "tmp").mkdir(parents=True)
    (placed_dir / "tmp" / "repo.bin").write_bytes(b"z" * 1024)
    foreign_local = write_boundary.scratch(task_id)
    (foreign_local / "tmp").mkdir(parents=True)
    (foreign_local / "tmp" / "live.txt").write_text("keep")

    root = tmp_path / "hands"
    launch = root / "runs" / h / "launches" / str(n)
    (launch / "out").mkdir(parents=True)
    settings_path = tmp_path / "hands.yaml"
    settings_path.write_text("{}\n")
    settings = hands_serve.ServeSettings(
        server="peer-test", state_root=root, wheel_sha256="e" * 64, repositories={},
    )
    hands = hands_serve.Host(settings, settings_path)
    placement_base._write_json(launch / "gate.json", {
        "gate": "passed", "invocation_id": "inv-sigkill-1", "cgroup": None,
    }, root=root, exclusive=True)
    placement_base._write_json(launch / "launch.json", {
        "launch_digest": "d" * 64, "memory_cap_bytes": 1024,
    }, root=root, exclusive=True)

    monkeypatch.setenv("INVOCATION_ID", "inv-sigkill-1")
    monkeypatch.setenv("EXIT_CODE", "killed")
    monkeypatch.setenv("EXIT_STATUS", "KILL")
    monkeypatch.setenv("SERVICE_RESULT", "signal")
    monkeypatch.setenv("MAINPID", "12345")

    # While MAINPID is still set, seal refuses and preserves the live placed boundary.
    assert hands.seal(h, n) == 1
    assert placed_dir.exists()

    monkeypatch.delenv("MAINPID", raising=False)
    assert hands.seal(h, n) == 0
    assert (launch / "seal").is_file()
    assert not placed_dir.exists()
    assert (foreign_local / "tmp" / "live.txt").read_text() == "keep"


def test_configured_agy_launch_and_review_use_only_the_bound_login(account_b, tmp_path, monkeypatch):
    from lu_machinery.agent_runtime import agy_accounts, attempt_boundary
    from lu_machinery.dispatcher import agy_sandbox
    from lu_machinery.review.isolation import ReviewIsolationError

    monkeypatch.setenv("LU_CONFIG_DIR", str(tmp_path))
    (tmp_path / "agent_defaults.yaml").write_text(
        "accounts:\n  agy:\n    bound_accounts: [b, extra]\n    aliases: {other: extra}\n")
    args = SimpleNamespace(worktree=tmp_path, scratch=tmp_path, mode="read-only", credential=[], sources_mcp=None)
    boundary = write_boundary._Boundary(args, {})
    boundary.repository = tmp_path
    record = {"agy_account": "extra", "options": {}}
    target = tmp_path / "isolated"
    with pytest.raises(ReviewIsolationError, match="attempt_agy_account_unbound"):
        attempt_boundary._agy_attempt_login("other")
    with pytest.raises(agy_sandbox.Refused, match="placement_agy_login_unavailable"):
        boundary._placed_agy(record, target, [])

    home = account_b.parent / "extra"
    home.mkdir(mode=0o700)
    login = home.joinpath(*agy_accounts.LOGIN_PARTS)
    login.parent.mkdir(parents=True)
    login.write_bytes(b"fixture-extra")
    login.chmod(0o600)
    binding = Path(os.environ[agy_accounts.ACCOUNTS_FILE_ENV])
    data = json.loads(binding.read_text())
    data["accounts"]["extra"] = {"agy_home": str(home)}
    binding.write_text(json.dumps(data))
    boundary._placed_agy(record, target, [])
    assert target.joinpath(*agy_accounts.LOGIN_PARTS).read_bytes() == b"fixture-extra"
    assert attempt_boundary._agy_attempt_login("other") == b"fixture-extra"
    assert attempt_boundary._agy_attempt_login("b") == b"fixture-login-b"

    def check_read(parsed, *_):
        assert agy_accounts.read_agy_account_login(parsed.agy_account) == b"fixture-extra"
        return 0

    monkeypatch.setattr(agy_sandbox, "_run", check_read)
    assert agy_sandbox.main(["--task-id", "fixture", "--worktree", ".", "--scratch", ".", "--receipt", "unused",
                             "--agy-account", "extra", "--", "agy"]) == 0


def test_codex_route_removed_from_subscriptions_loses_monitor_reads(monkeypatch, tmp_path):
    monkeypatch.setenv("LU_CONFIG_DIR", str(tmp_path))
    (tmp_path / "agent_defaults.yaml").write_text("accounts:\n  codex:\n    subscription_accounts: [sub]\n")
    for label in ("b-sub", "b"):
        assert not write_boundary.monitor_reads_eligible(SimpleNamespace(agent="codex", codex_account=label))
    assert write_boundary.monitor_reads_eligible(SimpleNamespace(agent="codex", codex_account="a-sub"))


def test_removed_subscription_cannot_claim_or_stage_a_still_bound_codex_login(codex_accounts_ab, tmp_path, monkeypatch):
    from lu_machinery.agent_runtime.attempt_boundary import stage_codex_account_auth
    from lu_machinery.dispatcher import review_attempt
    from lu_machinery.review.isolation import ReviewIsolationError

    _, second = codex_accounts_ab
    monkeypatch.setenv("LU_CONFIG_DIR", str(tmp_path))
    config = tmp_path / "agent_defaults.yaml"
    args = SimpleNamespace(agent="codex", codex_account="b-sub", review_access=None, output_schema=None, prompt_file=None)
    config.write_text("accounts:\n  codex:\n    subscription_accounts: [sub]\n")
    with pytest.raises(ValueError, match="review_attempt_account_unsupported"):
        review_attempt.admit(args, b"", {}, tmp_path, "a" * 40)
    with pytest.raises(ValueError, match="review_attempt_account_unsupported"):
        review_attempt._bind_codex_account(args)
    staged = tmp_path / "staged"
    with pytest.raises(ReviewIsolationError, match="attempt_codex_account_unsupported"):
        stage_codex_account_auth("b", staged)
    assert not staged.exists()
    config.unlink()
    review_attempt._bind_codex_account(args)
    stage_codex_account_auth("b", staged)
    assert (staged / ".codex" / "auth.json").read_bytes() == (second / "auth.json").read_bytes()
